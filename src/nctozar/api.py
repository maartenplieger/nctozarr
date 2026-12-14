"""Python API: convert NetCDF files to Zarr stores from code, such as a notebook."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import fsspec

from nctozar.convert import (
    GROUP_BY_PERIOD,
    GROUP_BY_RUN,
    append_file,
    check_options,
    convert_file,
    read_placement,
)

log = logging.getLogger("nctozar")


@dataclass
class Summary:
    """What `convert` did. `failed` holds the files that could not be converted."""

    converted: int = 0
    skipped: int = 0
    failed: list[Path] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed

    def __str__(self) -> str:
        return f"{self.converted} converted, {self.skipped} skipped, {len(self.failed)} failed"


def collect_files(inputs: list[Path], pattern: str = "*.nc") -> list[Path]:
    """The files in `inputs`: files as given, and the files matching `pattern` in directories."""
    files: list[Path] = []
    for item in inputs:
        if item.is_dir():
            found = sorted(p for p in item.glob(pattern) if p.is_file())
            if not found:
                log.warning("no files matching %s in %s", pattern, item)
            files.extend(found)
        elif item.is_file():
            files.append(item)
        else:
            raise FileNotFoundError(item)
    return files


def convert(
    inputs: str | os.PathLike | list[str | os.PathLike],
    dest: str | os.PathLike,
    *,
    pattern: str = "*.nc",
    compression: str = "source",
    zarr_format: int = 2,
    run_store: str | None = None,
    period_store: str | None = None,
    run_prefix: str | None = None,
    period_prefix: str | None = None,
    append_dim: str = "time",
    unpack: bool = False,
    overwrite: bool = False,
    endpoint_url: str | None = None,
    create_bucket: bool = False,
) -> Summary:
    """Convert NetCDF files to Zarr stores. The arguments are the options of the `nctozar` command.

    `inputs` is a file, a directory or a list of them; `dest` a local directory or
    ``s3://bucket[/prefix]``. At most one of `run_store`, `period_store`, `run_prefix` and
    `period_prefix` may be given. One bad file does not stop the rest: it is logged and listed in
    `Summary.failed`. Raises ValueError for bad options, FileNotFoundError for a missing input.
    """
    dest = str(dest)
    if isinstance(inputs, (str, os.PathLike)):
        inputs = [inputs]
    paths = [Path(item) for item in inputs]
    check_options(compression, zarr_format)
    if sum(option is not None for option in (run_store, period_store, run_prefix, period_prefix)) > 1:
        raise ValueError("use at most one of run_store, period_store, run_prefix and period_prefix")

    is_s3 = dest.startswith("s3://")
    endpoint_url = endpoint_url or os.environ.get("AWS_ENDPOINT_URL")
    storage_options: dict[str, Any] = {}
    if is_s3 and endpoint_url:
        storage_options["endpoint_url"] = endpoint_url

    files = collect_files(paths, pattern)
    if not files:
        raise FileNotFoundError(f"no files to convert in {', '.join(map(str, paths))}")

    if create_bucket:
        if not is_s3:
            raise ValueError("create_bucket only applies to s3:// destinations")
        fs, path = fsspec.core.url_to_fs(dest, **storage_options)
        bucket = path.split("/", 1)[0]
        if not fs.exists(bucket):
            fs.mkdir(bucket)
            log.info("created bucket %s", bucket)

    summary = Summary()
    # When grouping stores below a prefix: the destination prefix of each file.
    prefix_pattern = run_prefix or period_prefix
    prefixed_dests: dict[Path, str] = {}
    if prefix_pattern:
        prefix_group_by = GROUP_BY_RUN if run_prefix else GROUP_BY_PERIOD
        for source in list(files):
            try:
                placement = read_placement(source, prefix_group_by, append_dim)
            except Exception:
                log.exception("failed to read %s", source)
                summary.failed.append(source)
                files.remove(source)
                continue
            prefix = placement.store_time.strftime(prefix_pattern).strip("/")
            prefixed_dests[source] = f"{dest.rstrip('/')}/{prefix}" if prefix else dest

    # When grouping files into stores: the store each file goes to, with files ordered in time.
    store_pattern = run_store or period_store
    group_by = GROUP_BY_RUN if run_store else GROUP_BY_PERIOD
    grouped_stores: dict[Path, str] = {}
    if store_pattern:
        placements = {}
        for source in files:
            try:
                placements[source] = read_placement(source, group_by, append_dim)
            except Exception:
                log.exception("failed to read %s", source)
                summary.failed.append(source)
        files = sorted(placements, key=lambda f: (placements[f].store_time, placements[f].first_step))
        for source in files:
            name = placements[source].store_time.strftime(store_pattern)
            grouped_stores[source] = f"{dest.rstrip('/')}/{name}"
        if overwrite:
            for url in sorted(set(grouped_stores.values())):
                fs, path = fsspec.core.url_to_fs(url, **storage_options)
                if fs.exists(path):
                    fs.rm(path, recursive=True)

    for source in files:
        try:
            if store_pattern:
                result = append_file(
                    source,
                    grouped_stores[source],
                    append_dim=append_dim,
                    storage_options=storage_options,
                    compression=compression,
                    unpack=unpack,
                    zarr_format=zarr_format,
                )
            else:
                result = convert_file(
                    source,
                    prefixed_dests.get(source, dest),
                    storage_options=storage_options,
                    compression=compression,
                    overwrite=overwrite,
                    unpack=unpack,
                    zarr_format=zarr_format,
                )
        except Exception:
            # One bad file must not stop the rest of the batch; report it at the end.
            log.exception("failed to convert %s", source)
            summary.failed.append(source)
            continue
        if result.skipped:
            summary.skipped += 1
        else:
            summary.converted += 1

    log.info("done: %s", summary)
    return summary

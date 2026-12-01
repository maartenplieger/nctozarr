"""Command line interface: convert NetCDF files to Zarr stores on S3 or local disk."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Any

import fsspec

from nctozar.convert import (
    COMPRESSION_MODES,
    ZARR_FORMATS,
    GROUP_BY_PERIOD,
    GROUP_BY_RUN,
    append_file,
    convert_file,
    read_placement,
)

log = logging.getLogger("nctozar")


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="nctozar",
        description="Convert NetCDF files to Zarr stores: v2, readable by netcdf-c / adaguc-server, or v3.",
        epilog=(
            "S3 credentials come from the usual AWS sources "
            "(AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY, AWS_PROFILE, ~/.aws)."
        ),
    )
    parser.add_argument("inputs", nargs="+", type=Path, metavar="INPUT", help="NetCDF file, or directory of them")
    parser.add_argument("dest", metavar="DEST", help="destination prefix: s3://bucket[/prefix] or a local directory")
    parser.add_argument(
        "--endpoint-url",
        default=os.environ.get("AWS_ENDPOINT_URL"),
        help="S3 endpoint for non-AWS object stores (default: $AWS_ENDPOINT_URL)",
    )
    parser.add_argument("--pattern", default="*.nc", help="glob used inside input directories (default: %(default)s)")
    parser.add_argument(
        "--compression",
        choices=COMPRESSION_MODES,
        default="source",
        help="'source' keeps compressed variables compressed (deflate + shuffle); "
        "'zstd' compresses those variables with zstd instead of deflate; "
        "'none' stores everything uncompressed (default: %(default)s)",
    )
    parser.add_argument(
        "--zarr-format",
        type=int,
        choices=ZARR_FORMATS,
        default=2,
        help="Zarr format of the stores: 2 is what netcdf-c and adaguc-server read, 3 is for readers "
        "such as xarray (default: %(default)s)",
    )
    grouping = parser.add_mutually_exclusive_group()
    grouping.add_argument(
        "--run-store",
        metavar="PATTERN",
        help="for model data: one store per model run instead of one per file. Files are grouped by "
        "their forecast_reference_time and appended to a store named by this strftime pattern, "
        "e.g. 'soundings_%%Y%%m%%dT%%H.zarr'",
    )
    grouping.add_argument(
        "--period-store",
        metavar="PATTERN",
        help="for observations: one store per period instead of one per file. Files are grouped by "
        "their own time and appended to a store named by this strftime pattern, "
        "e.g. 'radar_%%Y%%m%%d.zarr' for one store per day",
    )
    grouping.add_argument(
        "--run-prefix",
        metavar="PATTERN",
        help="for model data: one store per file, below a prefix per model run named by this strftime "
        "pattern of the file's forecast_reference_time, e.g. '%%Y%%m%%dT%%H'. Removing a run is "
        "then deleting one prefix",
    )
    grouping.add_argument(
        "--period-prefix",
        metavar="PATTERN",
        help="for observations: one store per file, below a prefix named by this strftime pattern of "
        "the file's own time, e.g. '%%Y/%%m/%%d' for a prefix per day",
    )
    parser.add_argument(
        "--append-dim", default="time", help="dimension along which a grouped store grows (default: %(default)s)"
    )
    parser.add_argument(
        "--unpack",
        action="store_true",
        help="store packed variables (scale_factor / add_offset) as physical floating point values; "
        "needed with --run-store or --period-store when every file has its own scale_factor "
        "(not with the prefix options, where every store keeps the packing of its own file)",
    )
    parser.add_argument("--overwrite", action="store_true", help="replace stores that already exist")
    parser.add_argument("--create-bucket", action="store_true", help="create the S3 bucket if it does not exist")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every variable")
    return parser.parse_args(argv)


def _collect(inputs: list[Path], pattern: str) -> list[Path]:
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


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    for noisy in ("botocore", "aiobotocore", "s3fs", "fsspec", "asyncio", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    is_s3 = args.dest.startswith("s3://")
    storage_options: dict[str, Any] = {}
    if is_s3 and args.endpoint_url:
        storage_options["endpoint_url"] = args.endpoint_url

    try:
        files = _collect(args.inputs, args.pattern)
    except FileNotFoundError as exc:
        log.error("input not found: %s", exc)
        return 2
    if not files:
        log.error("nothing to convert")
        return 2

    if args.create_bucket:
        if not is_s3:
            log.error("--create-bucket only applies to s3:// destinations")
            return 2
        fs, path = fsspec.core.url_to_fs(args.dest, **storage_options)
        bucket = path.split("/", 1)[0]
        if not fs.exists(bucket):
            fs.mkdir(bucket)
            log.info("created bucket %s", bucket)

    converted = skipped = 0
    failed: list[Path] = []
    # When grouping stores below a prefix: the destination prefix of each file.
    prefix_pattern = args.run_prefix or args.period_prefix
    prefixed_dests: dict[Path, str] = {}
    if prefix_pattern:
        group_by = GROUP_BY_RUN if args.run_prefix else GROUP_BY_PERIOD
        for source in list(files):
            try:
                placement = read_placement(source, group_by, args.append_dim)
            except Exception:
                log.exception("failed to read %s", source)
                failed.append(source)
                files.remove(source)
                continue
            prefix = placement.store_time.strftime(prefix_pattern).strip("/")
            prefixed_dests[source] = f"{args.dest.rstrip('/')}/{prefix}" if prefix else args.dest

    # When grouping files into stores: the store each file goes to, with files ordered in time.
    pattern = args.run_store or args.period_store
    group_by = GROUP_BY_RUN if args.run_store else GROUP_BY_PERIOD
    grouped_stores: dict[Path, str] = {}
    if pattern:
        placements = {}
        for source in files:
            try:
                placements[source] = read_placement(source, group_by, args.append_dim)
            except Exception:
                log.exception("failed to read %s", source)
                failed.append(source)
        files = sorted(placements, key=lambda f: (placements[f].store_time, placements[f].first_step))
        for source in files:
            name = placements[source].store_time.strftime(pattern)
            grouped_stores[source] = f"{args.dest.rstrip('/')}/{name}"
        if args.overwrite:
            for url in sorted(set(grouped_stores.values())):
                fs, path = fsspec.core.url_to_fs(url, **storage_options)
                if fs.exists(path):
                    fs.rm(path, recursive=True)

    for source in files:
        try:
            if pattern:
                result = append_file(
                    source,
                    grouped_stores[source],
                    append_dim=args.append_dim,
                    storage_options=storage_options,
                    compression=args.compression,
                    unpack=args.unpack,
                    zarr_format=args.zarr_format,
                )
            else:
                result = convert_file(
                    source,
                    prefixed_dests.get(source, args.dest),
                    storage_options=storage_options,
                    compression=args.compression,
                    overwrite=args.overwrite,
                    unpack=args.unpack,
                    zarr_format=args.zarr_format,
                )
        except Exception:
            # One bad file must not stop the rest of the batch; report it at the end.
            log.exception("failed to convert %s", source)
            failed.append(source)
            continue
        if result.skipped:
            skipped += 1
        else:
            converted += 1

    log.info("done: %d converted, %d skipped, %d failed", converted, skipped, len(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

"""Download one model run from an OGC EDR cube endpoint into a single Zarr store.

The EDR service only says what the data means, not how adaguc-server expects it on
disk, so the store is modelled on a template NetCDF file: variable names, dimension
names, data types, packing, chunking and attributes are taken from the template, and
the values, grid coordinates, times and levels come from EDR. A store written this
way can be served with the same adaguc dataset configuration as the template.

Two layouts:

* `download`: the whole run in one store with a time dimension. Downloading is
  resumable: progress is recorded next to the store after every (parameter, timestep).
* `download_per_timestep`: one store per timestep, at a location built from the
  run and the valid time, like the stores nctozar makes from NetCDF files. A store
  is complete once it has its consolidated metadata; an incomplete one is written again.

Both write Zarr v2 or v3 stores, laid out as described in `nctozar.convert`.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

import fsspec
import netCDF4
import numpy as np
import zarr

from nctozar.convert import (
    COMPRESSION_MODES,
    ZARR_FORMATS,
    ArraySpec,
    ConversionError,
    _attributes,
    check_options,
    consolidate,
    create_array,
    is_complete,
    spec_from_variable,
)

log = logging.getLogger("nctozar.edr")

USER_AGENT = "nctozar"
RETRIES = 4


def get_json(url: str) -> Any:
    """GET a JSON document, retrying on server and network errors."""
    request = urllib.request.Request(url, headers={"Accept-Encoding": "gzip", "User-Agent": USER_AGENT})
    for attempt in range(1, RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=600) as response:
                body = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
            return json.loads(body)
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or attempt == RETRIES:
                detail = exc.read()[:300].decode("utf-8", errors="replace")
                raise ConversionError(f"HTTP {exc.code} for {url}: {detail}") from exc
            error: Exception = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt == RETRIES:
                raise
            error = exc
        delay = 5 * attempt
        log.warning("request failed (%s), retry %d/%d in %ds", error, attempt, RETRIES - 1, delay)
        time.sleep(delay)
    raise AssertionError("unreachable")


def _parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def _parse_duration(text: str) -> timedelta:
    match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", text)
    if not match or not any(match.groups()):
        raise ConversionError(f"unsupported time interval '{text}'")
    days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def expand_times(values: list[str]) -> list[datetime]:
    """Expand EDR temporal extent values: instants and `R<count>/<start>/<step>` series."""
    times: list[datetime] = []
    for value in values:
        if value.startswith("R"):
            count, start, step = value.split("/")
            first, delta = _parse_time(start), _parse_duration(step)
            times.extend(first + i * delta for i in range(int(count[1:])))
        else:
            times.append(_parse_time(value))
    return times


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Instance:
    """What an EDR instance offers, as far as this downloader needs it."""

    url: str
    reference_time: datetime
    parameters: list[str]
    times: list[datetime]
    levels: list[float]
    bbox: tuple[float, float, float, float]
    grid_size: tuple[int, int]


def read_instance(url: str) -> Instance:
    url = url.rstrip("/")
    meta = get_json(url)
    try:
        reference_time = datetime.strptime(meta["id"], "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ConversionError(f"instance id '{meta['id']}' is not a YYYYmmddHHMM reference time") from exc

    crs_details = meta["data_queries"]["cube"]["link"]["variables"]["crs_details"]
    native = next((c for c in crs_details if c["crs"] == "native"), None)
    if native is None:
        raise ConversionError(f"{url} does not offer the cube query in its native grid")
    # One cell of margin, so that rounding at the edges cannot drop a row or column.
    x0, y0, x1, y1 = native["bbox"]
    dx, dy = native["cellsize"]
    return Instance(
        url=url,
        reference_time=reference_time,
        parameters=list(meta["parameter_names"]),
        times=expand_times(meta["extent"]["temporal"]["values"]),
        levels=[float(v) for v in meta["extent"]["vertical"]["values"]],
        bbox=(x0 - dx, y0 - dy, x1 + dx, y1 + dy),
        grid_size=(native["size"][0], native["size"][1]),
    )


def _format_level(level: float) -> str:
    return str(int(level)) if float(level).is_integer() else str(level)


def cube_url(instance: Instance, parameter: str, moment: datetime, levels: list[float]) -> str:
    query = {
        "bbox": ",".join(repr(v) for v in instance.bbox),
        "z": ",".join(_format_level(v) for v in levels),
        "datetime": _iso(moment),
        "parameter-name": parameter,
        "crs": "native",
    }
    return f"{instance.url}/cube?{urllib.parse.urlencode(query, safe=',:')}"


@dataclass
class Block:
    """Values of one parameter from one cube response, ordered (level, y, x) with y ascending."""

    x: np.ndarray
    y: np.ndarray
    values: np.ndarray


def read_block(document: dict, parameter: str, moment: datetime, levels: list[float]) -> Block:
    coverages = document["coverages"] if document.get("type") == "CoverageCollection" else [document]
    coverage = next((c for c in coverages if parameter in c.get("ranges", {})), None)
    if coverage is None:
        raise ConversionError(f"response holds no data for '{parameter}'")
    axes = {name: axis["values"] for name, axis in coverage["domain"]["axes"].items()}
    data = coverage["ranges"][parameter]
    if sorted(data["axisNames"]) != ["t", "x", "y", "z"]:
        raise ConversionError(f"expected a t/z/y/x cube, got axes {data['axisNames']}")
    if [_parse_time(t) for t in axes["t"]] != [moment] or [float(z) for z in axes["z"]] != list(levels):
        raise ConversionError(
            f"asked for {_iso(moment)} levels {levels}, but the response holds {axes['t']} levels {axes['z']}"
        )

    # Missing values are JSON nulls, which become NaN.
    values = np.array(data["values"], dtype="f8").reshape(data["shape"])
    values = values.transpose([data["axisNames"].index(axis) for axis in ("t", "z", "y", "x")])[0]
    x, y = np.asarray(axes["x"], dtype="f8"), np.asarray(axes["y"], dtype="f8")
    if x.size > 1 and x[0] > x[-1]:
        x, values = x[::-1], values[:, :, ::-1]
    if y.size > 1 and y[0] > y[-1]:
        y, values = y[::-1], values[:, ::-1, :]
    return Block(x, y, values)


def pack(values: np.ndarray, spec: ArraySpec) -> np.ndarray:
    """Convert physical values to the stored representation described by `spec`."""
    scale = float(np.asarray(spec.attrs.get("scale_factor", 1.0)))
    offset = float(np.asarray(spec.attrs.get("add_offset", 0.0)))
    missing = np.isnan(values)
    if spec.dtype.kind == "f":
        stored = (values - offset) / scale
    else:
        stored = np.rint((values - offset) / scale)
        # EDR returns the unpacked values, so packing them again must be exact.
        error = np.abs(stored * scale + offset - values)[~missing]
        if error.size and error.max() > abs(scale) * 1e-3:
            raise ConversionError(
                f"'{spec.name}': values do not fit scale_factor {scale} (off by up to {error.max():g})"
            )
        info = np.iinfo(spec.dtype)
        in_range = stored[~missing]
        if in_range.size and (in_range.min() < info.min or in_range.max() > info.max):
            raise ConversionError(f"'{spec.name}': values do not fit in {spec.dtype}")
    if missing.any():
        if spec.fill_value is None:
            raise ConversionError(f"'{spec.name}' has missing values but the template defines no _FillValue")
        stored = np.where(missing, spec.fill_value, stored)
    return stored.astype(spec.dtype)


@dataclass
class Layout:
    """How the template's variables map onto the store being written."""

    data: dict[str, ArraySpec]  # EDR parameter name -> array
    coordinates: list[tuple[ArraySpec, np.ndarray]]  # arrays written once, with their values
    attrs: dict[str, Any]


def build_layout(
    template: netCDF4.Dataset,
    parameters: list[str],
    instance: Instance,
    times: list[datetime],
    levels: list[float],
    x: np.ndarray,
    y: np.ndarray,
    compression: str = "source",
) -> Layout:
    data: dict[str, ArraySpec] = {}
    coordinates: dict[str, tuple[ArraySpec, np.ndarray]] = {}

    def add_coordinate(name: str, values: np.ndarray) -> None:
        if name in coordinates or name not in template.variables:
            return
        spec = spec_from_variable(template.variables[name], compression)
        values = np.asarray(values, dtype=spec.dtype)
        coordinates[name] = (replace(spec, shape=values.shape, chunks=values.shape), values)

    def date_values(name: str, moments: list[datetime]) -> np.ndarray:
        var = template.variables[name]
        naive = [m.replace(tzinfo=None) for m in moments]
        return np.asarray(netCDF4.date2num(naive, var.units, getattr(var, "calendar", "standard")))

    for parameter in parameters:
        # EDR parameter ids cannot contain '-', which the file's variable names may use.
        name = next((n for n in (parameter, parameter.replace("_", "-")) if n in template.variables), None)
        if name is None:
            raise ConversionError(f"template has no variable for EDR parameter '{parameter}'")
        var = template.variables[name]
        if var.ndim != 4:
            raise ConversionError(f"template variable '{name}' is not a (time, level, y, x) variable")
        time_dim, level_dim, y_dim, x_dim = var.dimensions
        spec = spec_from_variable(var, compression)
        data[parameter] = replace(spec, shape=(len(times), len(levels), y.size, x.size))

        add_coordinate(time_dim, date_values(time_dim, times) if time_dim in template.variables else None)
        add_coordinate(level_dim, np.asarray(levels))
        add_coordinate(y_dim, y)
        add_coordinate(x_dim, x)
        grid_mapping = getattr(var, "grid_mapping", None)
        if grid_mapping in template.variables:
            add_coordinate(grid_mapping, np.asarray(template.variables[grid_mapping][...]))

    for name, var in template.variables.items():
        if var.ndim == 0 and getattr(var, "standard_name", None) == "forecast_reference_time":
            add_coordinate(name, date_values(name, [instance.reference_time])[0])

    attrs = _attributes(template)
    attrs["edr_instance"] = instance.url
    return Layout(data, list(coordinates.values()), attrs)


class Progress:
    """Record of finished (parameter, timestep) pairs, kept in an object next to the store."""

    def __init__(self, store_url: str, storage_options: dict[str, Any], selection: dict[str, Any]):
        self.fs, path = fsspec.core.url_to_fs(store_url, **storage_options)
        self.path = f"{path.rstrip('/')}.progress.json"
        self.selection = selection
        self.done: set[str] = set()

    def load(self) -> bool:
        """Pick up an earlier run. Returns False when there is nothing to resume."""
        if not self.fs.exists(self.path):
            return False
        state = json.loads(self.fs.cat_file(self.path))
        # Downloads started before the format could be chosen are Zarr v2.
        if {"zarr_format": 2, **state["selection"]} != self.selection:
            raise ConversionError(
                "an unfinished download with a different selection exists at the destination; "
                "use --overwrite to start again"
            )
        self.done = set(state["done"])
        return True

    def save(self) -> None:
        state = {"selection": self.selection, "done": sorted(self.done)}
        self.fs.pipe_file(self.path, json.dumps(state).encode())

    def clear(self) -> None:
        if self.fs.exists(self.path):
            self.fs.rm(self.path)


def download(
    instance_url: str,
    dest: str,
    template_path: str,
    *,
    parameters: list[str] | None = None,
    levels: list[float] | None = None,
    timesteps: int | None = None,
    levels_per_request: int = 8,
    workers: int = 2,
    storage_options: dict[str, Any] | None = None,
    overwrite: bool = False,
    zarr_format: int = 2,
    compression: str = "source",
) -> bool:
    """Write the run at `instance_url` to the Zarr store `dest`. Returns False if it already exists.

    `compression` is as for nctozar, with the template in the place of the source file.
    """
    check_options(compression, zarr_format)
    storage_options = storage_options or {}
    dest = dest.rstrip("/")
    fs, path = fsspec.core.url_to_fs(dest, **storage_options)

    instance = read_instance(instance_url)
    parameters = parameters or instance.parameters
    levels = levels or instance.levels
    times = instance.times[:timesteps] if timesteps else instance.times
    for name, chosen, offered in (("parameter", parameters, instance.parameters), ("level", levels, instance.levels)):
        unknown = [c for c in chosen if c not in offered]
        if unknown:
            raise ConversionError(f"unknown {name}(s) {unknown}; the instance offers {offered}")

    progress = Progress(
        dest,
        storage_options,
        {
            "instance": instance.url,
            "parameters": parameters,
            "levels": levels,
            "times": [_iso(t) for t in times],
            "zarr_format": zarr_format,
        },
    )
    if overwrite:
        progress.clear()
        if fs.exists(path):
            fs.rm(path, recursive=True)
    elif is_complete(fs, path, zarr_format, dest):
        log.info("skip: %s already exists", dest)
        return False
    resuming = progress.load()

    batches = [levels[i : i + levels_per_request] for i in range(0, len(levels), levels_per_request)]
    log.info(
        "%s: %d parameters x %d timesteps x %d levels = %d requests",
        instance.url, len(parameters), len(times), len(levels), len(parameters) * len(times) * len(batches),
    )  # fmt: skip

    def fetch(parameter: str, moment: datetime, batch: list[float]) -> Block:
        block = read_block(get_json(cube_url(instance, parameter, moment, batch)), parameter, moment, batch)
        if (block.x.size, block.y.size) != instance.grid_size:
            raise ConversionError(
                f"response grid is {block.x.size}x{block.y.size}, expected the native {instance.grid_size}"
            )
        return block

    with netCDF4.Dataset(template_path, "r") as template, ThreadPoolExecutor(max_workers=workers) as pool:
        template.set_auto_maskandscale(False)
        # The grid coordinates are only known from a response, so the first one is
        # fetched before the store is laid out, and reused below.
        first_key = (parameters[0], times[0], 0)
        first = fetch(parameters[0], times[0], batches[0])
        layout = build_layout(template, parameters, instance, times, levels, first.x, first.y, compression)

        if resuming:
            log.info("resuming: %d of %d already done", len(progress.done), len(parameters) * len(times))
            root = zarr.open_group(
                store=dest, mode="r+", zarr_format=zarr_format, storage_options=storage_options or None
            )
            arrays = {parameter: root[spec.name] for parameter, spec in layout.data.items()}
        else:
            root = zarr.open_group(
                store=dest,
                mode="w",
                zarr_format=zarr_format,
                attributes=layout.attrs,
                storage_options=storage_options or None,
            )
            for spec, values in layout.coordinates:
                create_array(root, spec)[...] = values.reshape(-1)
            arrays = {parameter: create_array(root, spec) for parameter, spec in layout.data.items()}
            progress.save()

        total, started = len(times) * len(parameters), time.monotonic()
        for time_index, moment in enumerate(times):
            for parameter in parameters:
                key = f"{parameter}/{_iso(moment)}"
                if key in progress.done:
                    continue

                def load(item: tuple[int, list[float]]) -> Block:
                    index, batch = item
                    if (parameter, moment, index) == first_key:
                        return first
                    return fetch(parameter, moment, batch)

                blocks = list(pool.map(load, enumerate(batches)))
                for block in blocks:
                    if not (np.allclose(block.x, first.x) and np.allclose(block.y, first.y)):
                        raise ConversionError(f"grid of {key} differs from the first response")
                # One write per timestep, so every chunk is written whole, exactly once.
                values = np.concatenate([block.values for block in blocks], axis=0)
                arrays[parameter][time_index] = pack(values, layout.data[parameter])
                progress.done.add(key)
                progress.save()
                log.info("%d/%d %s (%.0fs)", len(progress.done), total, key, time.monotonic() - started)

    consolidate(root.store, zarr_format)
    progress.clear()
    log.info("wrote %s", dest)
    return True


def store_location(pattern: str, run: datetime, moment: datetime) -> str:
    """Fill in a store pattern such as '{run:%Y/%m/%d}/name_{run:%Y%m%dT%H}_{time:%Y%m%dT%H}.zarr'."""
    try:
        location = pattern.format(run=run, time=moment)
    except (KeyError, IndexError, ValueError) as exc:
        raise ConversionError(f"invalid store pattern {pattern!r}: {exc}") from exc
    return location.strip("/")


def download_per_timestep(
    instance_url: str,
    dest: str,
    template_path: str,
    store_pattern: str,
    *,
    parameters: list[str] | None = None,
    levels: list[float] | None = None,
    timesteps: int | None = None,
    levels_per_request: int = 8,
    workers: int = 2,
    storage_options: dict[str, Any] | None = None,
    overwrite: bool = False,
    zarr_format: int = 2,
    compression: str = "source",
) -> int:
    """Write every timestep of the run at `instance_url` as its own store below `dest`.

    The location of each store below `dest` comes from `store_pattern`, a format string
    with the fields `run` (the reference time) and `time` (the valid time). Stores that
    are complete are skipped unless `overwrite`. Returns the number of stores written.
    """
    check_options(compression, zarr_format)
    if "{time" not in store_pattern or not store_pattern.endswith(".zarr"):
        raise ConversionError("the store pattern must contain {time...} and end in .zarr, so that every timestep has its own store")
    storage_options = storage_options or {}
    dest = dest.rstrip("/")

    instance = read_instance(instance_url)
    parameters = parameters or instance.parameters
    levels = levels or instance.levels
    times = instance.times[:timesteps] if timesteps else instance.times
    for name, chosen, offered in (("parameter", parameters, instance.parameters), ("level", levels, instance.levels)):
        unknown = [c for c in chosen if c not in offered]
        if unknown:
            raise ConversionError(f"unknown {name}(s) {unknown}; the instance offers {offered}")
    locations = [f"{dest}/{store_location(store_pattern, instance.reference_time, moment)}" for moment in times]
    if len(set(locations)) != len(locations):
        raise ConversionError(f"the store pattern {store_pattern!r} gives several timesteps the same store")

    batches = [levels[i : i + levels_per_request] for i in range(0, len(levels), levels_per_request)]
    log.info(
        "%s: %d stores of %d parameters x %d levels, %d requests each",
        instance.url, len(times), len(parameters), len(levels), len(parameters) * len(batches),
    )  # fmt: skip

    def fetch(parameter: str, moment: datetime, batch: list[float]) -> Block:
        block = read_block(get_json(cube_url(instance, parameter, moment, batch)), parameter, moment, batch)
        if (block.x.size, block.y.size) != instance.grid_size:
            raise ConversionError(
                f"response grid is {block.x.size}x{block.y.size}, expected the native {instance.grid_size}"
            )
        return block

    written, started = 0, time.monotonic()
    grid: Block | None = None
    with netCDF4.Dataset(template_path, "r") as template, ThreadPoolExecutor(max_workers=workers) as pool:
        template.set_auto_maskandscale(False)
        for index, (moment, url) in enumerate(zip(times, locations), start=1):
            fs, path = fsspec.core.url_to_fs(url, **storage_options)
            if not overwrite and is_complete(fs, path, zarr_format, url):
                log.info("%d/%d skip %s: already exists", index, len(times), url)
                continue
            if fs.exists(path):
                # An interrupted earlier attempt, or an overwrite: start clean.
                fs.rm(path, recursive=True)

            root = None
            for parameter in parameters:
                blocks = list(pool.map(lambda batch: fetch(parameter, moment, batch), batches))
                if grid is None:
                    grid = blocks[0]
                for block in blocks:
                    if not (np.allclose(block.x, grid.x) and np.allclose(block.y, grid.y)):
                        raise ConversionError(f"grid of {parameter} at {_iso(moment)} differs from the first response")
                if root is None:
                    # The grid is only known from a response, so the store is laid out after the first one.
                    layout = build_layout(
                        template, parameters, instance, [moment], levels, grid.x, grid.y, compression
                    )
                    root = zarr.open_group(
                        store=url,
                        mode="w",
                        zarr_format=zarr_format,
                        attributes=layout.attrs,
                        storage_options=storage_options or None,
                    )
                    for spec, values in layout.coordinates:
                        create_array(root, spec)[...] = values.reshape(-1)
                    arrays = {name: create_array(root, spec) for name, spec in layout.data.items()}
                values = np.concatenate([block.values for block in blocks], axis=0)
                arrays[parameter][0] = pack(values, layout.data[parameter])

            # Written last: from now on the store counts as complete.
            consolidate(root.store, zarr_format)
            written += 1
            log.info("%d/%d wrote %s (%.0fs)", index, len(times), url, time.monotonic() - started)
    return written


def _numbers(text: str) -> list[float]:
    return [float(v) for v in text.split(",") if v.strip()]


def _names(text: str) -> list[str]:
    return [v.strip() for v in text.split(",") if v.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="edrtozar",
        description="Download one model run from an EDR instance (cube query, native grid) into a Zarr store.",
    )
    parser.add_argument("instance", metavar="INSTANCE_URL", help="e.g. https://host/edr/collections/<id>/instances/<run>")
    parser.add_argument(
        "dest",
        metavar="DEST",
        help="the store to write (s3://bucket/name.zarr or a local path), or with --store-pattern the "
        "bucket or directory below which the stores are written",
    )
    parser.add_argument(
        "--template", required=True, help="NetCDF file whose variables, packing and attributes the store should mirror"
    )
    parser.add_argument("--parameters", type=_names, help="comma separated EDR parameter names (default: all)")
    parser.add_argument("--levels", type=_numbers, help="comma separated vertical levels (default: all)")
    parser.add_argument("--timesteps", type=int, help="only the first N timesteps of the run (default: all)")
    parser.add_argument(
        "--store-pattern",
        metavar="PATTERN",
        help="write one store per timestep instead of one for the run, at DEST/PATTERN. PATTERN is a Python "
        "format string with the datetimes run and time, e.g. "
        "'{run:%%Y/%%m/%%d}/soundings_{run:%%Y%%m%%dT%%H}_{time:%%Y%%m%%dT%%H}.zarr'",
    )
    parser.add_argument(
        "--compression",
        choices=COMPRESSION_MODES,
        default="source",
        help="'source' compresses the variables that are compressed in the template, in the same way "
        "(deflate + shuffle); 'zstd' compresses those variables with zstd instead of deflate; "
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
    parser.add_argument("--levels-per-request", type=int, default=8, help="levels per cube request (default: %(default)s)")
    parser.add_argument("--workers", type=int, default=2, help="concurrent requests (default: %(default)s)")
    parser.add_argument(
        "--endpoint-url",
        default=os.environ.get("AWS_ENDPOINT_URL"),
        help="S3 endpoint for non-AWS object stores (default: $AWS_ENDPOINT_URL)",
    )
    parser.add_argument("--overwrite", action="store_true", help="discard an existing or unfinished store and start again")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    for noisy in ("botocore", "aiobotocore", "s3fs", "fsspec", "asyncio", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    storage_options: dict[str, Any] = {}
    if args.dest.startswith("s3://") and args.endpoint_url:
        storage_options["endpoint_url"] = args.endpoint_url
    try:
        if args.store_pattern:
            download_per_timestep(
                args.instance,
                args.dest,
                args.template,
                args.store_pattern,
                parameters=args.parameters,
                levels=args.levels,
                timesteps=args.timesteps,
                levels_per_request=args.levels_per_request,
                workers=args.workers,
                storage_options=storage_options,
                overwrite=args.overwrite,
                zarr_format=args.zarr_format,
                compression=args.compression,
            )
            return 0
        download(
            args.instance,
            args.dest,
            args.template,
            parameters=args.parameters,
            levels=args.levels,
            timesteps=args.timesteps,
            levels_per_request=args.levels_per_request,
            workers=args.workers,
            storage_options=storage_options,
            overwrite=args.overwrite,
            zarr_format=args.zarr_format,
            compression=args.compression,
        )
    except ConversionError as exc:
        log.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

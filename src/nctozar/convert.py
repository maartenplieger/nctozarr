"""Convert a NetCDF file into a Zarr store: format 2, which netcdf-c (and so adaguc-server)
can read, or format 3.

The store layout is deliberately conservative, because netcdf-c's NCZarr reader is
much stricter than zarr-python or xarray. Each choice below was checked against
netcdf-c 4.9.0 (the version adaguc-server builds) and 4.9.2:

* Zarr format 2 with xarray's ``_ARRAY_DIMENSIONS`` attribute. netcdf-c cannot read
  Zarr v3.
* Scalar variables become 1-element arrays on a ``_scalar_`` dimension. netcdf-c
  fails to open a store that contains an array with ``shape: []``.
* ``_FillValue`` is written both as the Zarr ``fill_value`` and as an attribute.
  netcdf-c only exposes it as an attribute when it is present in ``.zattrs``.
* Only zlib (deflate) and shuffle are used. They are the filters netcdf-c ships
  itself; anything else needs extra plugins on the reading side. On request
  (``compression="zstd"``) zstd takes the place of zlib; netcdf-c then needs its zstd
  filter plugin. That was checked with netcdf-c 4.10.1 only.

A Zarr v3 store (``zarr_format=3``) holds the same arrays, with what format 3 has for
each of these. No netcdf-c reads it yet, so it follows what xarray reads and writes:

* Dimension names are in the ``dimension_names`` of each array.
* Deflate becomes the ``gzip`` codec and zstd the ``zstd`` codec. Format 3 has no
  shuffle codec, so a variable with shuffle gets the ``blosc`` codec, which shuffles
  and then compresses with zlib or zstd (its ``cname``).
* The ``_FillValue`` attribute of a floating point variable is the base64 text of
  the value as a float64, as xarray stores it. xarray refuses a number there.
* The consolidated metadata is in the root ``zarr.json`` instead of ``.zmetadata``.

Groups of the file become groups of the store, with their attributes and variables.
A variable of type string is stored as fixed-length UTF-8 bytes (``|Sn``) in Zarr v2,
which is the form of strings that netcdf-c reads; it fails to open a store with the
variable-length strings that xarray writes. In Zarr v3 it has the ``string`` type.
A char variable keeps its type (``|S1``).

A file becomes a store of its own (`convert_file`), or its timesteps are added to a
store that collects several files (`append_file`): all files of one model run
(docs/store-per-run.md) or all files of one period (docs/store-per-period.md).

Data is copied as stored: packed values are not unpacked and times are not decoded,
so ``scale_factor``, ``add_offset`` and ``units`` keep their meaning. The exception is
`unpack`, which stores packed variables as physical floating point values. That is
needed to collect files that are each packed with their own ``scale_factor``.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import struct
import warnings
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import fsspec
import netCDF4
import numcodecs
import numpy as np
import zarr
from zarr.codecs import BloscCodec, GzipCodec, ZstdCodec
from zarr.errors import ZarrUserWarning

log = logging.getLogger(__name__)

# Chunks made up entirely of fill values are stored too, instead of being left out.
zarr.config.set({"array.write_empty_chunks": True})

SCALAR_DIM = "_scalar_"
DIMENSIONS_ATTR = "_ARRAY_DIMENSIONS"
ZARR_FORMATS = (2, 3)
CHAR = np.dtype("S1")
# The type of string variables, as their values are read and compared.
STRING = np.dtypes.StringDType()
COMPRESSION_MODES = ("source", "none", "zstd")
# Level used with compression "zstd": the default of zstd itself. On the soundings it
# gives about the size of the deflate level 1 of the source files; level 1 is larger.
ZSTD_LEVEL = 3
# Upper bound on the amount of uncompressed data held in memory per write.
SLAB_BYTES = 256 * 1024 * 1024


class ConversionError(Exception):
    """The input file contains something this converter cannot represent."""


@dataclass(frozen=True)
class Result:
    source: Path
    dest: str
    skipped: bool


def _json_safe(value: Any) -> Any:
    """Turn a NetCDF attribute value into something valid in a JSON document."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, np.ndarray):
        return [_json_safe(v) for v in value.tolist()]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        # JSON has no NaN/Infinity; a bare NaN token breaks strict parsers.
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _attributes(obj: netCDF4.Dataset | netCDF4.Variable) -> dict[str, Any]:
    return {name: _json_safe(obj.getncattr(name)) for name in obj.ncattrs()}


def _compression(var: netCDF4.Variable, dtype: np.dtype, compression: str) -> tuple[str | None, int, bool]:
    """Compressor (None for uncompressed), its level, and shuffle for the array of `var`.

    A variable that is compressed in the source is compressed in the store, with shuffle
    if the source has it: with deflate at the level of the source, or with zstd.
    """
    source = var.filters() or {}
    compressed = any(source.get(k) for k in ("zlib", "szip", "zstd", "bzip2", "blosc"))
    if compression == "none" or not compressed:
        return None, 0, False
    # Shuffle reorders the bytes of numbers; it does nothing useful for text.
    shuffle = bool(source.get("shuffle")) and dtype.kind in "iuf" and dtype.itemsize > 1
    if compression == "zstd":
        return "zstd", ZSTD_LEVEL, shuffle
    return "deflate", source.get("complevel") or 1, shuffle


@dataclass(frozen=True)
class Packing:
    """How a packed source variable is turned into physical values."""

    scale: float
    offset: float
    fill_value: Any


@dataclass
class ArraySpec:
    """Everything needed to create one array in the store."""

    name: str
    dtype: np.dtype
    shape: tuple[int, ...]
    dims: list[str]
    chunks: tuple[int, ...]
    attrs: dict[str, Any]
    fill_value: Any = None
    # "deflate" or "zstd"; None stores the array uncompressed.
    compressor: str | None = None
    level: int = 0
    shuffle: bool = False
    # Set when the source values have to be unpacked before they are stored.
    packing: Packing | None = None
    # For a string variable: the size in bytes of its longest value, encoded as UTF-8.
    string_bytes: int = 0


# Attributes that CF defines in the packed units of a variable. They describe the
# packing of one file, not the physical quantity.
PACKED_UNIT_ATTRIBUTES = ("valid_min", "valid_max", "valid_range", "missing_value")


def spec_from_variable(var: netCDF4.Variable, compression: str = "source", unpack: bool = False) -> ArraySpec:
    """Describe the array that stores `var`: same type, chunking, attributes and filters.

    With `unpack`, a variable that has ``scale_factor`` or ``add_offset`` is described
    as the floating point array of its physical values instead.
    """
    string_bytes = 0
    if var.dtype is str:
        dtype = STRING
    elif isinstance(var.datatype, netCDF4.VLType) or (np.dtype(var.dtype).kind not in "iufb" and var.dtype != CHAR):
        raise ConversionError(
            f"variable '{var.name}' has unsupported type {var.datatype}; "
            "only numeric types, char and string are supported"
        )
    else:
        # Zarr chunks are written little-endian regardless of how the source stores them.
        dtype = np.dtype(var.dtype).newbyteorder("<") if np.dtype(var.dtype).itemsize > 1 else np.dtype(var.dtype)

    source_chunks = var.chunking() if var.ndim else None
    chunks = tuple(var.shape) if source_chunks in (None, "contiguous") else tuple(source_chunks)

    attrs = _attributes(var)
    fill_value = None
    if "_FillValue" in attrs:
        fill_value = np.asarray(var.getncattr("_FillValue")).astype(dtype).reshape(-1)[0]
        del attrs["_FillValue"]
    if dtype == STRING:
        fill_value = None if fill_value is None else str(fill_value)
        texts = [str(v) for v in np.asarray(var[...]).ravel()] + ([] if fill_value is None else [fill_value])
        string_bytes = max((len(text.encode()) for text in texts), default=0)

    packing = None
    if unpack and ("scale_factor" in attrs or "add_offset" in attrs):
        packing = Packing(
            scale=float(np.asarray(attrs.pop("scale_factor", 1.0))),
            offset=float(np.asarray(attrs.pop("add_offset", 0.0))),
            fill_value=fill_value,
        )
        # These would differ between files that are packed differently, so they are dropped.
        for name in PACKED_UNIT_ATTRIBUTES:
            attrs.pop(name, None)
        # 32 bits hold every value that fits in 16 packed bits; wider packing needs 64.
        dtype = np.dtype("<f4") if dtype.itemsize <= 2 else np.dtype("<f8")
        if fill_value is not None:
            fill_value = dtype.type(netCDF4.default_fillvals[f"f{dtype.itemsize}"])

    compressor, level, shuffle = _compression(var, dtype, compression)
    return ArraySpec(
        name=var.name,
        dtype=dtype,
        shape=tuple(var.shape),
        dims=list(var.dimensions),
        chunks=chunks,
        attrs=attrs,
        fill_value=fill_value,
        compressor=compressor,
        level=level,
        shuffle=shuffle,
        packing=packing,
        string_bytes=string_bytes,
    )


def read_values(var: netCDF4.Variable, key: Any, spec: ArraySpec) -> np.ndarray:
    """Read `var[key]` as the values that are stored for it: as they are, or unpacked."""
    data = np.asarray(var[key])
    if spec.packing is None:
        return data.astype(spec.dtype, copy=False)
    values = (data.astype("f8") * spec.packing.scale + spec.packing.offset).astype(spec.dtype)
    if spec.packing.fill_value is not None:
        values[data == spec.packing.fill_value] = spec.fill_value
    return values


def _codecs(spec: ArraySpec, zarr_format: int) -> dict[str, Any]:
    """The compression of `spec` as arguments for `create_array`."""
    if spec.compressor is None:
        return {"compressors": None, "filters": None}
    zstd, itemsize = spec.compressor == "zstd", stored_dtype(spec, zarr_format).itemsize
    if zarr_format == 2:
        # Filters that netcdf-c has plugins for.
        codec = numcodecs.Zstd(level=spec.level) if zstd else numcodecs.Zlib(level=spec.level)
        filters = [numcodecs.Shuffle(elementsize=itemsize)] if spec.shuffle else None
        return {"compressors": codec, "filters": filters}
    if spec.shuffle:
        # Zarr v3 has no shuffle codec; blosc is its codec that shuffles before it compresses.
        codec = BloscCodec(cname="zstd" if zstd else "zlib", clevel=spec.level, shuffle="shuffle", typesize=itemsize)
    else:
        codec = ZstdCodec(level=spec.level) if zstd else GzipCodec(level=spec.level)
    return {"compressors": codec, "filters": None}


def _fill_value_attribute(spec: ArraySpec, zarr_format: int) -> Any:
    """The ``_FillValue`` attribute for `spec`; None if it gets none."""
    if spec.fill_value is None:
        return None
    if spec.dtype in (CHAR, STRING) and zarr_format == 3:
        # xarray fails to open a Zarr v3 store that has this attribute on a char or string array.
        return None
    if spec.dtype == STRING:
        return str(spec.fill_value)
    if spec.dtype.kind != "f":
        return _json_safe(spec.fill_value)
    if zarr_format == 2:
        # A NaN fill value is kept as the Zarr fill_value only; it has no valid JSON
        # attribute form.
        return _json_safe(spec.fill_value) if np.isfinite(spec.fill_value) else None
    # What xarray stores and expects in Zarr v3: the float64, little-endian, as base64.
    return base64.standard_b64encode(struct.pack("<d", float(spec.fill_value))).decode()


def stored_dtype(spec: ArraySpec, zarr_format: int) -> np.dtype:
    """The type of the array for `spec`.

    A string variable is fixed-length UTF-8 bytes in Zarr v2, wide enough for its longest
    value. At least two bytes wide, so that one byte always means char.
    """
    if spec.dtype == STRING and zarr_format == 2:
        return np.dtype(f"S{max(2, spec.string_bytes)}")
    return spec.dtype


def to_stored(values: np.ndarray, array: zarr.Array) -> np.ndarray:
    """`values` as `array` holds them: strings become UTF-8 bytes for an array of bytes."""
    if array.dtype.kind != "S" or values.dtype.kind == "S":
        return values
    encoded = [str(text).encode() for text in values.ravel().tolist()]
    longest = max((len(text) for text in encoded), default=0)
    if longest > array.dtype.itemsize:
        raise ConversionError(
            f"'{array.basename}' has a string of {longest} bytes, the store holds at most {array.dtype.itemsize}"
        )
    return np.array(encoded, dtype=array.dtype).reshape(values.shape)


def create_array(group: zarr.Group, spec: ArraySpec) -> zarr.Array:
    """Create the array for `spec` in the format of `group`, applying the netcdf-c compatibility rules."""
    zarr_format = group.metadata.zarr_format
    dtype = stored_dtype(spec, zarr_format)
    fill_value = spec.fill_value
    if dtype.kind == "S" and isinstance(fill_value, str):
        fill_value = fill_value.encode()
    scalar = len(spec.shape) == 0
    shape = (1,) if scalar else spec.shape
    chunks = (1,) if scalar else tuple(max(1, min(c, n)) for c, n in zip(spec.chunks, shape))
    dims = [SCALAR_DIM] if scalar else list(spec.dims)

    attrs = dict(spec.attrs)
    fill_attribute = _fill_value_attribute(spec, zarr_format)
    if fill_attribute is not None:
        attrs["_FillValue"] = fill_attribute
    if zarr_format == 2:
        attrs[DIMENSIONS_ATTR] = dims

    return group.create_array(
        spec.name,
        shape=shape,
        chunks=chunks,
        dtype=dtype,
        fill_value=fill_value,
        attributes=attrs,
        dimension_names=dims if zarr_format == 3 else None,
        **_codecs(spec, zarr_format),
    )


def dimensions(array: zarr.Array) -> list[str]:
    """Names of the dimensions of an array made by `create_array`."""
    if array.metadata.zarr_format == 3:
        return list(array.metadata.dimension_names)
    return list(array.attrs[DIMENSIONS_ATTR])


def complete_format(fs: fsspec.AbstractFileSystem, path: str) -> int | None:
    """Zarr format of the complete store at `path`; None if there is no store or it is unfinished.

    The consolidated metadata is written last, so its presence marks a store as
    complete: ``.zmetadata`` in Zarr v2, the ``consolidated_metadata`` of the root
    ``zarr.json`` in Zarr v3.
    """
    if fs.exists(f"{path}/.zmetadata"):
        return 2
    try:
        root = json.loads(fs.cat_file(f"{path}/zarr.json"))
    except (FileNotFoundError, ValueError):
        return None
    return 3 if isinstance(root, dict) and "consolidated_metadata" in root else None


def is_complete(fs: fsspec.AbstractFileSystem, path: str, zarr_format: int, url: str) -> bool:
    """Whether a complete Zarr v`zarr_format` store is at `path`. One in another format is an error."""
    existing = complete_format(fs, path)
    if existing is not None and existing != zarr_format:
        raise ConversionError(
            f"{url} exists as a Zarr v{existing} store, not v{zarr_format}; use --overwrite to replace it"
        )
    return existing is not None


def consolidate(store: Any, zarr_format: int) -> None:
    """Write the consolidated metadata, which marks the store as complete."""
    with warnings.catch_warnings():
        # zarr-python warns that consolidated metadata is not in the Zarr v3 specification.
        warnings.simplefilter("ignore", ZarrUserWarning)
        zarr.consolidate_metadata(store, zarr_format=zarr_format)


def _copy_variable(var: netCDF4.Variable, group: zarr.Group, compression: str, unpack: bool) -> None:
    spec = spec_from_variable(var, compression, unpack)
    array = create_array(group, spec)

    if var.ndim == 0:
        array[0] = to_stored(read_values(var, ..., spec), array).reshape(())
    else:
        _write_rows(var, array, spec)


def _write_rows(var: netCDF4.Variable, array: zarr.Array, spec: ArraySpec, offset: int = 0) -> None:
    """Copy all of `var` into `array`, starting at row `offset` of the first axis."""
    shape = var.shape
    if 0 in shape:
        return
    # Copy in slabs along the first axis, aligned to chunk boundaries so that
    # every chunk is written exactly once.
    chunk0 = array.chunks[0]
    row_bytes = max(1, array.dtype.itemsize * int(np.prod(shape[1:], dtype=np.int64)))
    rows = max(chunk0, (SLAB_BYTES // row_bytes) // chunk0 * chunk0)
    for start in range(0, shape[0], rows):
        stop = min(start + rows, shape[0])
        array[offset + start : offset + stop] = to_stored(read_values(var, slice(start, stop), spec), array)


def prepare_destination(url: str, storage_options: dict[str, Any], overwrite: bool, zarr_format: int = 2) -> bool:
    """Clear the way for writing a store at `url`. Returns False if it is already complete."""
    fs, path = fsspec.core.url_to_fs(url, **storage_options)
    if not overwrite and is_complete(fs, path, zarr_format, url):
        return False
    if overwrite and fs.exists(path):
        fs.rm(path, recursive=True)
    return True


def check_options(compression: str, zarr_format: int) -> None:
    if compression not in COMPRESSION_MODES:
        raise ValueError(f"compression must be one of {COMPRESSION_MODES}, got {compression!r}")
    if zarr_format not in ZARR_FORMATS:
        raise ValueError(f"zarr_format must be one of {ZARR_FORMATS}, got {zarr_format!r}")


def store_url(source: Path, dest: str) -> str:
    """Location of the store for `source` below the destination prefix `dest`."""
    return f"{dest.rstrip('/')}/{source.stem}.zarr"


def convert_file(
    source: Path,
    dest: str,
    *,
    storage_options: dict[str, Any] | None = None,
    compression: str = "source",
    overwrite: bool = False,
    unpack: bool = False,
    zarr_format: int = 2,
) -> Result:
    """Convert one NetCDF file to ``<dest>/<source stem>.zarr``.

    `dest` is a local directory or an fsspec URL such as ``s3://bucket/prefix``.
    A store that was already converted completely is left alone unless `overwrite`.
    With `unpack`, packed variables are stored as physical floating point values.
    `zarr_format` is 2, which netcdf-c reads, or 3.
    """
    check_options(compression, zarr_format)
    storage_options = storage_options or {}
    url = store_url(source, dest)
    if not prepare_destination(url, storage_options, overwrite, zarr_format):
        log.info("skip %s: %s already exists", source.name, url)
        return Result(source, url, skipped=True)

    with _open_source(source) as nc:
        _write_store(nc, url, storage_options, compression, unpack, zarr_format)
    log.info("converted %s -> %s", source.name, url)
    return Result(source, url, skipped=False)


def _open_source(source: Path) -> netCDF4.Dataset:
    nc = netCDF4.Dataset(source, "r")
    # Both apply to the variables in the groups of the file as well.
    nc.set_auto_maskandscale(False)
    nc.set_auto_chartostring(False)
    return nc


def _copy_group(source: netCDF4.Group, target: zarr.Group, compression: str, unpack: bool) -> None:
    """Copy the variables of `source` and, with their attributes, the groups below it."""
    for name, var in source.variables.items():
        log.debug("  %s%s %s %s", target.path and target.path + "/", name, var.dtype, var.shape)
        _copy_variable(var, target, compression, unpack)
    for name, group in source.groups.items():
        _copy_group(group, target.create_group(name, attributes=_attributes(group)), compression, unpack)


def _write_store(
    nc: netCDF4.Dataset, url: str, storage_options: dict[str, Any], compression: str, unpack: bool, zarr_format: int
) -> None:
    """Write `nc` as a new store at `url`, replacing whatever is there."""
    root = zarr.open_group(
        store=url,
        mode="w",
        zarr_format=zarr_format,
        attributes=_attributes(nc),
        storage_options=storage_options or None,
    )
    _copy_group(nc, root, compression, unpack)
    consolidate(root.store, zarr_format)


GROUP_BY_RUN = "run"
GROUP_BY_PERIOD = "period"


@dataclass(frozen=True)
class Placement:
    """Where a file goes: the moment that names its store, and its position within it."""

    store_time: datetime
    first_step: float


def _to_datetime(value: Any, var: netCDF4.Variable) -> datetime:
    return netCDF4.num2date(
        value,
        var.units,
        getattr(var, "calendar", "standard"),
        only_use_cftime_datetimes=False,
        only_use_python_datetimes=True,
    )


def read_placement(source: Path, group_by: str, append_dim: str = "time") -> Placement:
    """Find the moment that decides which store `source` belongs to.

    For `GROUP_BY_RUN` that is the model run: the scalar variable with standard name
    ``forecast_reference_time``. For `GROUP_BY_PERIOD` it is the file's own first time.
    """
    with _open_source(source) as nc:
        steps = _steps(nc, append_dim, source)
        if steps.size == 0:
            raise ConversionError(f"{source} has no timesteps")
        if group_by == GROUP_BY_PERIOD:
            return Placement(_to_datetime(steps[0], nc.variables[append_dim]), float(steps[0]))
        for var in nc.variables.values():
            if var.ndim == 0 and getattr(var, "standard_name", None) == "forecast_reference_time":
                return Placement(_to_datetime(var[...].item(), var), float(steps[0]))
    raise ConversionError(f"{source} has no scalar variable with standard_name 'forecast_reference_time'")


def _steps(nc: netCDF4.Dataset, append_dim: str, source: Path) -> np.ndarray:
    var = nc.variables.get(append_dim)
    if var is None or var.dimensions != (append_dim,):
        raise ConversionError(f"{source} has no coordinate variable '{append_dim}({append_dim})'")
    return np.asarray(var[:])


def append_file(
    source: Path,
    url: str,
    *,
    append_dim: str = "time",
    storage_options: dict[str, Any] | None = None,
    compression: str = "source",
    unpack: bool = False,
    zarr_format: int = 2,
) -> Result:
    """Add the timesteps of `source` to the run store at `url`, creating it if needed.

    The first file defines the store; later files must match it and only add rows
    along `append_dim`. A file whose timesteps are already present is skipped.
    A store that exists in another format than `zarr_format` is refused.

    Matching includes the attributes: a file that packs its values with another
    ``scale_factor`` than the store cannot be added as it is, because the store has
    one ``scale_factor`` for all timesteps. Use `unpack` for such data.
    """
    check_options(compression, zarr_format)
    storage_options = storage_options or {}
    fs, path = fsspec.core.url_to_fs(url, **storage_options)

    with _open_source(source) as nc:
        if nc.groups:
            raise ConversionError(
                f"{source} contains groups {list(nc.groups)}; only files without groups can be collected in one store"
            )
        steps = _steps(nc, append_dim, source)
        if not is_complete(fs, path, zarr_format, url):
            _write_store(nc, url, storage_options, compression, unpack, zarr_format)
            log.info("created %s from %s", url, source.name)
            return Result(source, url, skipped=False)

        # Not through the consolidated metadata: if an append was cut short it is out of date.
        root = zarr.open_group(
            store=url,
            mode="r+",
            zarr_format=zarr_format,
            use_consolidated=False,
            storage_options=storage_options or None,
        )
        coordinate = root[append_dim]
        committed = coordinate.shape[0]
        # An append that was cut short leaves rows without a coordinate value; drop them.
        for _, array in root.arrays():
            if dimensions(array)[0] == append_dim and array.shape[0] > committed:
                array.resize((committed, *array.shape[1:]))

        present = np.isin(steps.astype(coordinate.dtype), coordinate[:])
        if present.all():
            log.info("skip %s: already in %s", source.name, url)
            _refresh_consolidated(root, append_dim, committed)
            return Result(source, url, skipped=True)
        if present.any():
            raise ConversionError(f"{source} overlaps only partly with the timesteps already in {url}")
        if set(nc.variables) != {name for name, _ in root.arrays()}:
            raise ConversionError(f"{source} does not have the same variables as {url}")

        growing = []
        for name, var in nc.variables.items():
            array = root[name]
            spec = spec_from_variable(var, compression, unpack)
            _check_same_encoding(spec, array, source, url)
            if append_dim not in var.dimensions:
                values = to_stored(read_values(var, ..., spec), array).reshape(array.shape)
                if not np.array_equal(values, array[...], equal_nan=array.dtype.kind == "f"):
                    raise ConversionError(f"'{name}' in {source} differs from {url}; is it the same grid?")
            elif var.dimensions[0] != append_dim or tuple(var.shape[1:]) != array.shape[1:]:
                raise ConversionError(f"'{name}' in {source} does not have the shape it has in {url}")
            elif name != append_dim:
                growing.append((var, array, spec))

        for var, array, spec in growing:
            array.resize((committed + steps.size, *array.shape[1:]))
            _write_rows(var, array, spec, offset=committed)
        # The coordinate goes last: a timestep exists once its coordinate value is stored.
        coordinate.resize((committed + steps.size,))
        coordinate[committed:] = steps.astype(coordinate.dtype)

    consolidate(root.store, zarr_format)
    log.info("appended %s to %s (%d timesteps)", source.name, url, committed + steps.size)
    return Result(source, url, skipped=False)


def _check_same_encoding(spec: ArraySpec, array: zarr.Array, source: Path, url: str) -> None:
    """Refuse a variable whose values would mean something else under the store's metadata."""
    hint = "; the files are packed differently, use --unpack to store unpacked values"
    dtype = stored_dtype(spec, array.metadata.zarr_format)
    if spec.dtype == STRING and array.dtype.kind == "S" and array.dtype != CHAR:
        # Strings in Zarr v2: the array is as wide as the longest string of the file that made it.
        if spec.string_bytes > array.dtype.itemsize:
            raise ConversionError(
                f"'{spec.name}' in {source} has a string of {spec.string_bytes} bytes, "
                f"{url} holds at most {array.dtype.itemsize}"
            )
    elif array.dtype != dtype:
        raise ConversionError(f"'{spec.name}' is {dtype} in {source} but {array.dtype} in {url}")
    stored = {k: v for k, v in array.attrs.asdict().items() if k not in (DIMENSIONS_ATTR, "_FillValue")}
    differing = sorted(k for k in stored.keys() | spec.attrs.keys() if stored.get(k) != spec.attrs.get(k))
    if differing:
        packed = {"scale_factor", "add_offset"} & set(differing)
        raise ConversionError(
            f"attributes {differing} of '{spec.name}' in {source} differ from {url}" + (hint if packed else "")
        )
    # A char or string array in Zarr v3 has no attribute that tells whether its variable has a fill value.
    text_v3 = spec.dtype in (CHAR, STRING) and array.metadata.zarr_format == 3
    if not text_v3 and not _same_fill_value(_stored_fill_value(array), spec.fill_value):
        raise ConversionError(f"_FillValue of '{spec.name}' in {source} differs from {url}")


def _stored_fill_value(array: zarr.Array) -> Any:
    """The fill value `array` was created with; None if its variable has none."""
    # A Zarr v3 array always has a fill value. Whether it comes from the variable shows
    # in the attribute, which `create_array` writes for every fill value in Zarr v3.
    if array.metadata.zarr_format == 3 and "_FillValue" not in array.attrs:
        return None
    return array.metadata.fill_value


def _same_fill_value(stored: Any, wanted: Any) -> bool:
    if stored is None or wanted is None:
        return stored is None and wanted is None
    if isinstance(wanted, str):
        return wanted == (stored.decode() if isinstance(stored, bytes) else str(stored))
    stored, wanted = np.asarray(stored), np.asarray(wanted)
    both_nan = stored.dtype.kind == "f" and wanted.dtype.kind == "f" and np.isnan(stored) and np.isnan(wanted)
    return bool(both_nan or stored == wanted)


def _refresh_consolidated(root: zarr.Group, append_dim: str, length: int) -> None:
    """Rewrite the consolidated metadata if an earlier append stopped just before updating it."""
    zarr_format = root.metadata.zarr_format
    consolidated = zarr.open_consolidated(root.store, zarr_format=zarr_format)
    if consolidated[append_dim].shape[0] != length:
        consolidate(root.store, zarr_format)

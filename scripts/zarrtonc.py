"""Write Zarr stores back to NetCDF files: the reverse of nctozar, for stores on local disk.

    uv run python scripts/zarrtonc.py SRC DEST

SRC is one store (a directory ending in .zarr) or a directory with stores at any depth.
Every SRC/<sub>/<name>.zarr becomes DEST/<sub>/<name>.nc, so the folder layout is kept.
Files that already exist are skipped, so the command can be run again when stores have
arrived. A file is written under a temporary name and renamed when complete.

Values, attributes and packing (scale_factor, _FillValue) are copied as stored, without
decoding. Chunks, shuffle and deflate level follow the store, so a NetCDF file written to
Zarr by nctozar and back again has the layout of the original file. Stores in Zarr v2 and
Zarr v3 are both read. Groups of the store become groups of the file; a dimension that the
file had in a parent group is then written in every group that uses it.
"""

import argparse
from pathlib import Path

import netCDF4
import numcodecs
import numpy as np
import xarray as xr
import zarr
from zarr.codecs import BloscCodec, GzipCodec

# netcdf-c writes NetCDF scalars to Zarr with a dimension of this name and length 1.
SCALAR_DIM = "_scalar_"


def _blosc_settings(codec: BloscCodec) -> tuple[str, str]:
    """Compressor and shuffle of a blosc codec: strings, or enums in older zarr-python."""
    return tuple(str(getattr(v, "value", v)) for v in (codec.cname, codec.shuffle))


def _encoding(var: xr.Variable) -> dict:
    """NetCDF encoding of one variable, from the chunks and codecs of its Zarr array."""
    zenc = var.encoding
    enc: dict = {}
    compressors = list(zenc.get("compressors") or ())
    if zenc.get("compressor") is not None:  # older xarray / Zarr v2 naming
        compressors.append(zenc["compressor"])
    filters = list(zenc.get("filters") or ())

    # What nctozar writes by default: zlib and shuffle in Zarr v2; gzip, or blosc for
    # deflate with shuffle, in Zarr v3. Not zstd: netCDF4 does not shuffle with it.
    levels, shuffle, others = [], False, []
    for codec in [*filters, *compressors]:
        if isinstance(codec, (numcodecs.Zlib, GzipCodec)):
            levels.append(codec.level)
        elif isinstance(codec, numcodecs.Shuffle):
            shuffle = True
        elif isinstance(codec, BloscCodec) and _blosc_settings(codec) == ("zlib", "shuffle"):
            levels.append(codec.clevel)
            shuffle = True
        else:
            others.append(codec)
    if others:
        raise ValueError(f"codecs without a NetCDF equivalent here: {others}")

    chunks = zenc.get("chunks")
    if 0 in var.shape:
        # A dimension without values is an unlimited one, which rules out contiguous storage.
        pass
    elif var.ndim > 0 and chunks and (levels or tuple(chunks) != var.shape):
        enc["chunksizes"] = tuple(chunks)
        if levels:
            enc.update(zlib=True, complevel=levels[0])
        enc["shuffle"] = shuffle
    else:
        enc["contiguous"] = True

    if "_FillValue" not in var.attrs:
        # Without this xarray adds a NaN fill value to every float variable. That is what
        # NetCDF files written by xarray have, also the originals of the soundings.
        enc["_FillValue"] = float("nan") if var.dtype.kind == "f" else None
    return enc


def _write_group(store: Path, group: str, target: Path, mode: str) -> None:
    """Write one group of a store to the same group of the NetCDF file `target`."""
    ds = xr.open_zarr(store, group=group or None, decode_cf=False, consolidated=None)
    if SCALAR_DIM in ds.dims:
        ds = ds.isel({SCALAR_DIM: 0})
    encoding = {name: _encoding(var) for name, var in ds.variables.items()}
    # xarray gives every char variable an extra dimension when it writes it, so that a char
    # scalar, as many files have for their projection, would become an array. These are
    # written with netCDF4 instead, uncompressed.
    chars = {name: ds[name] for name in ds.variables if ds[name].dtype == "S1"}
    ds = ds.drop_vars(list(chars))
    for name in chars:
        del encoding[name]
    # Strings: fixed-length UTF-8 bytes in a Zarr v2 store, the string type in Zarr v3.
    for name, var in list(ds.variables.items()):
        if var.dtype.kind not in "ST":
            continue
        values = var.values
        if var.dtype.kind == "S":
            values = np.array([v.decode() for v in values.ravel().tolist()], dtype=object).reshape(values.shape)
        ds[name] = xr.Variable(var.dims, values.astype(object), var.attrs)
        # netCDF4 writes strings without compression.
        encoding[name] = {"_FillValue": None}
    for var in ds.variables.values():
        var.encoding = {}
    ds.to_netcdf(target, mode=mode, group=group or None, format="NETCDF4", engine="netcdf4", encoding=encoding)
    if chars:
        with netCDF4.Dataset(target, "a") as nc:
            nc_group = nc[group] if group else nc
            for name, var in chars.items():
                for dim, size in zip(var.dims, var.shape):
                    if dim not in nc_group.dimensions:
                        nc_group.createDimension(dim, size)
                attrs = dict(var.attrs)
                out = nc_group.createVariable(name, "S1", var.dims, fill_value=attrs.pop("_FillValue", None))
                out.set_auto_chartostring(False)
                out.setncatts(attrs)
                out[...] = var.values


def convert(store: Path, out: Path) -> None:
    """Write one Zarr store to one NetCDF file, group by group."""
    root = zarr.open_group(str(store), mode="r")
    groups = [""] + sorted(path for path, node in root.members(max_depth=None) if isinstance(node, zarr.Group))
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.unlink(missing_ok=True)
    try:
        for index, group in enumerate(groups):
            _write_group(store, group, tmp, mode="w" if index == 0 else "a")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    tmp.rename(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("src", type=Path, help="a .zarr store, or a directory with stores")
    parser.add_argument("dest", type=Path, help="directory for the NetCDF files")
    args = parser.parse_args()

    if args.src.suffix == ".zarr":
        jobs = [(args.src, args.dest / args.src.with_suffix(".nc").name)]
    else:
        jobs = [
            (store, args.dest / store.relative_to(args.src).with_suffix(".nc"))
            for store in sorted(args.src.rglob("*.zarr"))
        ]
    for store, out in jobs:
        if out.exists():
            continue
        convert(store, out)
        print(out, flush=True)


if __name__ == "__main__":
    main()

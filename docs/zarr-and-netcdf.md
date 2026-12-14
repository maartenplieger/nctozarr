# NetCDF, Zarr v2 and Zarr v3

[README](../README.md) · [Store format](store-format.md)

NetCDF, Zarr v2 and Zarr v3 store the same thing: named arrays with dimensions,
attributes, chunks and compression. A NetCDF file keeps all of it in one file. A Zarr
store spreads it over a directory, or an S3 prefix: a few small JSON documents for the
metadata and one object per chunk.

## The same data, three ways

One file with the variable `air-temperature-ml`, as `nctozar` writes it:

```
soundings_20250902T10.nc                 NetCDF: one file with a header and the chunks

soundings_20250902T10.zarr/              Zarr v2: a directory
├── .zgroup  .zattrs  .zmetadata         the group, global attributes, all metadata in one document
└── air-temperature-ml/
    ├── .zarray  .zattrs                 type, shape, chunks, compression; attributes
    └── 0.0.0.0  0.0.0.1  ...            one object per chunk

soundings_20250902T10.zarr/              Zarr v3: a directory
├── zarr.json                            the group, its attributes, all metadata
└── air-temperature-ml/
    ├── zarr.json                        type, shape, chunks, compression and attributes
    └── c/0/0/0/0  c/0/0/0/1  ...        one object per chunk
```

## What they have in common

| | NetCDF-4 | Zarr v2 | Zarr v3 |
| --- | --- | --- | --- |
| Holds the dataset | one file | directory or S3 prefix | directory or S3 prefix |
| Dimension names | dimensions of the file | `_ARRAY_DIMENSIONS` attribute | `dimension_names` |
| Attributes | global and per variable | `.zattrs` | `attributes` in `zarr.json` |
| Chunks | sizes per variable, inside the file | `chunks`, one object each | `chunk_grid`, one object each |
| Compression | filters per variable | `compressor` and `filters` | `codecs` |
| Missing values | `_FillValue` attribute | `fill_value` | `fill_value` |
| Text | `char` and `string` | bytes: `\|S1`, `\|Sn` | `string` |
| All metadata in one read | the header | `.zmetadata` | `consolidated_metadata` |
| Groups | yes | yes | yes |

- **The data model is the same.** A variable can be copied between them without loss:
  `nctozar` from NetCDF to Zarr, `scripts/zarrtonc.py` back.
- **CF conventions carry over.** They are attributes, copied as they are.
- **Chunks are the unit of reading.** In Zarr each chunk is an object named after its
  position, so a reader fetches only what it needs from S3, many chunks at a time.
- **Compression is per variable and per chunk**, with different names: deflate in
  NetCDF is `zlib` in v2 and `gzip` in v3.

## Where they differ

- **One file or many objects.** A NetCDF file is complete or absent; a Zarr store can
  be seen half written. `nctozar` writes the consolidated metadata last, so a store
  that has it is complete.
- **Dimensions.** A NetCDF dimension has a name and a length by itself; a Zarr array
  only has a shape, and names are added per array.
- **Scalars.** netcdf-c fails on Zarr arrays with an empty shape, so `nctozar` writes
  one element on a `_scalar_` dimension.
- **Strings.** xarray writes strings to v2 with a filter (`vlen-utf8`) that netcdf-c
  cannot read, so `nctozar` writes fixed-length UTF-8 bytes. v3 has a `string` type.
- **v2 and v3** differ in layout, not content. v3 has no shuffle codec, so `nctozar`
  uses blosc, which has shuffle built in.

What `nctozar` writes in each format, and why: [store-format.md](store-format.md).
How adaguc-server reads the stores: [adaguc-server.md](adaguc-server.md).

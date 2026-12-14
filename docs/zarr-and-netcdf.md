# NetCDF, Zarr v2 and Zarr v3, and how adaguc-server reads Zarr

NetCDF, Zarr v2 and Zarr v3 store the same thing: named arrays with dimensions,
attributes, chunks and compression. A NetCDF file keeps all of it in one file. A Zarr
store spreads it over a directory, or a prefix in an S3 bucket: a few small JSON
documents for the metadata and one object per chunk.

adaguc-server treats such a directory as one file. A directory whose name ends in
`.zarr` is scanned and indexed like a NetCDF file, and is not descended into; see
[A `.zarr` directory is a file to adaguc-server](#a-zarr-directory-is-a-file-to-adaguc-server).

## The same data, three ways

One soundings file with the variable `air-temperature-ml`, as `nctozar` writes it:

```
soundings_20250902T10.nc                 NetCDF: one file with a header and the chunks

soundings_20250902T10.zarr/              Zarr v2: a directory
├── .zgroup  .zattrs                     the group and the global attributes
├── .zmetadata                           all metadata of the store in one document
└── air-temperature-ml/                  one array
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
| Holds the dataset | one file | a directory or S3 prefix | a directory or S3 prefix |
| Variable | variable | array: a subdirectory with `.zarray` | array: a subdirectory with `zarr.json` |
| Data type | `short` | `"dtype": "<i2"` | `"data_type": "int16"` |
| Dimension names | dimensions of the file | `_ARRAY_DIMENSIONS` attribute | `dimension_names` of the array |
| Attributes | global and per variable | `.zattrs` of the group and of each array | `attributes` in each `zarr.json` |
| Chunks | chunk sizes per variable, stored inside the file | `chunks`, one object per chunk | `chunk_grid`, one object per chunk |
| Compression | filters per variable: deflate, shuffle, and others such as zstd through plugins | `compressor` and `filters`: zlib, zstd, blosc, shuffle | `codecs`: gzip, zstd, blosc |
| Missing values | `_FillValue` attribute | `fill_value` of the array | `fill_value` of the array |
| Text | `char` and `string` | bytes: `\|S1` and `\|Sn` | `string` |
| Packing and CF | attributes: `scale_factor`, `add_offset`, `units`, `grid_mapping` | the same attributes | the same attributes |
| All metadata in one read | the header of the file | `.zmetadata` | `consolidated_metadata` in the root `zarr.json` |
| Groups | groups | groups | groups |

What this means in practice:

- **The data model is the same.** A variable with its dimensions, type, attributes
  and values can be copied from one to the other without loss. `nctozar` does that
  from NetCDF to Zarr and `scripts/zarrtonc.py` from Zarr back to NetCDF. A soundings
  file that went to Zarr v2 or v3 and back has the same variables, dimensions,
  attributes, values, chunking and compression as the original.
- **The CF conventions carry over unchanged.** They are attributes, and attributes
  are copied as they are: packed values stay packed and times stay numbers with their
  `units`.
- **Chunks are the unit of reading in all three.** A reader fetches only the chunks
  that hold the part it needs. In NetCDF they are found through the file; in Zarr each
  chunk is an object with a name derived from its position, so it can be fetched
  from S3 with one request and many at the same time.
- **Compression is per variable in all three**, and done per chunk. The same
  algorithms are available, under different names: deflate in NetCDF is `zlib` in
  Zarr v2 and `gzip` in Zarr v3.

## Where they differ

- **One file or many objects.** A NetCDF file is complete or absent. A Zarr store is
  written object by object, so a reader can see it half written. `nctozar` writes the
  document with all metadata last (`.zmetadata`, or the `consolidated_metadata` in
  Zarr v3); a store that has it is complete.
- **Dimensions.** In NetCDF a dimension exists by itself, with a name and a length,
  and can be unlimited. In Zarr an array only has a shape. The names are added per
  array: by a convention of xarray in v2 (`_ARRAY_DIMENSIONS`), and as part of the
  format in v3 (`dimension_names`).
- **Scalars.** A NetCDF scalar is a Zarr array with an empty shape. netcdf-c fails on
  those in a store, so `nctozar` writes one element on a dimension named `_scalar_`.
- **Strings.** A NetCDF string has any length. xarray writes such strings to Zarr v2
  with a filter (`vlen-utf8`) that netcdf-c cannot read, so `nctozar` writes them as
  UTF-8 bytes of a fixed length. Zarr v3 has a `string` type.
- **Zarr v2 and v3** differ in how the store is laid out, not in what it holds: one
  `zarr.json` per group and array in place of `.zgroup`, `.zarray` and `.zattrs`,
  chunks below `c/`, compression as one list of `codecs`, and dimension names in the
  format itself. Zarr v3 has no shuffle codec; `nctozar` uses blosc there, which has
  shuffle built in.

The README lists what `nctozar` writes in each format, and why:
[Store layout](../README.md#store-layout) and [Zarr v3](../README.md#zarr-v3).

## A `.zarr` directory is a file to adaguc-server

This describes branch `zarr-support-version2` of adaguc-server as it was on
2026-11-24, from its source and documentation. On that branch adaguc-server reads
Zarr v2 stores with a reader of its own; the NetCDF library is not used for them.

A layer points at a directory and filters on the names in it, exactly as for NetCDF
files:

```xml
<!-- NetCDF files -->
<FilePath filter="^3D_RADAR_COMPOSITE_.*\.nc$">/data/adaguc-data/RADAR/EWC/3d-radar-composite/1/2024/05/28/</FilePath>

<!-- Zarr stores -->
<FilePath filter="^3D_RADAR_COMPOSITE_[0-9]+\.zarr$">/data/adaguc-data/3dradarzarr/</FilePath>
```

When the dataset is scanned (`scan.sh -d <dataset>`), adaguc-server walks the
directory and the directories below it:

```mermaid
flowchart TD
    path["FilePath: a directory and a filter"] --> walk["Walk the directory"]
    walk --> kind{"What is the entry?"}
    kind -- "a file" --> filter{"Does its name<br/>match the filter?"}
    kind -- "a directory ending in .zarr" --> filter
    kind -- "any other directory" --> walk
    filter -- "no" --> ignore["Ignore it"]
    filter -- "yes" --> known{"In the database<br/>with the same date?"}
    known -- "yes" --> skip["Skip it"]
    known -- "no" --> open["Open it:<br/>a file with the NetCDF library,<br/>a store with the Zarr reader"]
    open --> index["Index it: its path, date and<br/>dimension values go in the database"]
```

- **A directory ending in `.zarr` is listed, not descended into.** The name may be in
  any case (`.zarr`, `.ZARR`). The filter applies to the name of the store, such as
  `3D_RADAR_COMPOSITE_202405280015.zarr`. The arrays and chunks inside it are never
  seen as files. Stores whose name starts with a dot are skipped.
- **Other directories are walked as before**, so stores can be in a hierarchy such as
  `2024/05/28/`.
- **A store is indexed like a file.** adaguc-server opens it, reads its dimensions
  (time, model run, height) and stores their values in the database under the path of
  the store. A request for a time is then answered by looking up the store that holds
  it and reading only the chunks that are needed.
- **A scan adds and removes.** Stores that are new are indexed; stores that are in
  the database but no longer on disk are removed from it.
- **The date is that of the store directory.** adaguc-server indexes a file again
  when its modification date has changed. For a store that is the date of the
  directory, which does not change when chunks are written into the arrays below it.
  A store that grows is therefore not reliably noticed. Stores that are written once
  and never changed, as in [store-per-timestep.md](store-per-timestep.md), avoid this.

Once a store is opened it looks like a NetCDF file to the rest of adaguc-server:
arrays are variables, `_ARRAY_DIMENSIONS` gives the dimensions and `.zattrs` the
attributes. A layer for Zarr stores is the layer for the NetCDF files with another
`FilePath`.

What adaguc-server reads of what `nctozar` writes:

| Written with | Read by adaguc-server |
| --- | --- |
| `--zarr-format 2` (the default) | yes |
| `--compression source` or `none` | yes |
| `--compression zstd` | yes, when adaguc-server is built with `libzstd-dev` |
| `--zarr-format 3` | no: the reader reports `is a Zarr v3 store, only Zarr v2 is supported` |

The reader decodes zlib, gzip, zstd and blosc and the shuffle filter.

### On S3

The same idea holds for a bucket. A `FilePath` that is a URL ending in a slash is a
directory of stores:

```xml
<FilePath filter="^3D_RADAR_COMPOSITE_[0-9]+\.zarr$">https://nctozar-s3:7443/radar/#mode=zarr,s3</FilePath>
```

A key prefix ending in `.zarr/` is a store; other prefixes are directories and are
listed as well. Each store is indexed under its own URL. Two things differ from disk:

- A new store is only indexed once its `.zmetadata` exists, so a store that is still
  being written is left for a later scan. On disk there is no such check: a store is
  indexed as it is at the moment of the scan.
- A URL has no modification date, so a store that was indexed is not looked at
  again.

[store-per-timestep.md](store-per-timestep.md) describes the scan of a bucket and
what it costs. The complete reference is `doc/configuration/FilePath.md` in
adaguc-server, section "Zarr stores".

### AutoWMS

AutoWMS, which serves files without a dataset configuration, lists a directory ending
in `.zarr` as a file that can be opened, not as a directory to browse into.

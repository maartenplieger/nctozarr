# Store format

[README](../README.md) · [Usage](usage.md) · [NetCDF, Zarr v2 and v3](zarr-and-netcdf.md)

## Compression

`--compression source` (default) keeps the compression of the file: deflate becomes
zlib (Zarr v2) or gzip (Zarr v3) at the same level, with shuffle where the file has
it. Uncompressed variables stay uncompressed.

`--compression zstd` uses zstd (level 3) in place of deflate. netcdf-c reads it only
with its zstd filter plugin. On the data tried it made little difference in size:

| MB | zlib (`source`) | zstd |
| --- | --- | --- |
| A model file of 90 levels, Zarr v2 | 112 | 120 |
| The same, Zarr v3 | 113 | 113 |
| Three radar files, Zarr v2 or v3 | 15 | 14 |

`--compression none` stores everything uncompressed (about three times larger for the
model file), but any netcdf-c with Zarr support reads it.

## Store layout (Zarr v2)

netcdf-c reads far less of Zarr than Python does. These choices were each needed to
make netcdf-c 4.9.0 and 4.9.2 read the result correctly:

| Choice | Reason |
| --- | --- |
| Zarr format 2 with `_ARRAY_DIMENSIONS` | netcdf-c 4.9.x does not read Zarr v3. |
| Scalars stored as one element on a `_scalar_` dimension | netcdf-c fails on arrays with `shape: []`, such as `forecast_reference_time` and grid mapping variables. |
| `_FillValue` also written as an attribute | Otherwise netcdf-c does not expose it. |
| Only zlib and shuffle, unless zstd is asked for | The filters netcdf-c provides itself. |
| No chunk larger than its array | netcdf-c fails to open such a store. |
| All chunks written, also those holding only fill values | Not checked how netcdf-c treats missing chunks. |
| Strings as fixed-length UTF-8 bytes (`\|Sn`) | netcdf-c 4.10.1 reads these; it fails on xarray's `vlen-utf8` and on `<Un`. |

Also:

- **Groups** become groups of the store. A variable in a group refers to a dimension
  of a parent group by name.
- **Char variables** keep their type (`|S1`).
- **String variables** are as wide as their longest value, at least two bytes. A
  growing store keeps the width of its first file; a later, longer string is refused.
- **`.zmetadata` is written last.** A store that has it is complete; one without it was
  interrupted and is rewritten by the next run.

## Zarr v3

`--zarr-format 3` writes the same arrays as Zarr v3, with every layout and with
`edrtozar`. The stores are for xarray, zarr-python and other v3 readers, and
`scripts/zarrtonc.py`. netcdf-c (4.9.3, 4.10.1) and adaguc-server do not read v3.

The v3 store follows what xarray reads and writes. Choices that are not tied to the
format are kept: `_scalar_` scalars, `_FillValue` also as attribute, no chunk larger
than its array, all chunks written. What differs:

| | Zarr v2 | Zarr v3 |
| --- | --- | --- |
| Metadata | `.zgroup`, `.zarray`, `.zattrs` | one `zarr.json` per group and array |
| Dimension names | `_ARRAY_DIMENSIONS` attribute | `dimension_names` |
| Deflate | `zlib` | `gzip` |
| Deflate with shuffle | `shuffle` filter and `zlib` | `blosc`, `cname: zlib`, shuffle |
| Floating point `_FillValue` attribute | the number; left out when NaN | base64 of the value as float64 |
| Char or string `_FillValue` attribute | the text | none |
| String variable | fixed-length bytes, `\|Sn` | `string` |
| Chunk objects | `<variable>/0.0.0.0` | `<variable>/c/0/0/0/0` |
| Complete when | `.zmetadata` exists | root `zarr.json` has `consolidated_metadata` |

- v3 has no shuffle codec; blosc shuffles and compresses in one. A 112 MB v2 store was
  113 MB in v3; with plain `gzip` one variable was 17% larger.
- The base64 `_FillValue` is how xarray writes it; xarray fails on a plain number there
  for floating point variables.
- A char variable is `|S1` in v2. v3 has no such type; zarr-python stores it as
  `null_terminated_bytes` and warns that other libraries may not read it.
- A store has one format: a store in the other format is refused, also for appending;
  `--overwrite` replaces it.

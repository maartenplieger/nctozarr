# nctozar

Converts NetCDF files to Zarr stores, on local disk or on S3.

Every variable keeps its values, dimensions, attributes, packing, chunking and
compression, so a store holds the same data as the file it was made from and the CF
conventions carry over unchanged. The stores are read by xarray and zarr-python, and
by default they are also in the form that netcdf-c and
[adaguc-server](https://github.com/KNMI/adaguc-server) read.

Three tools, all of which work on local directories as well as on S3:

| Tool | From | To |
| --- | --- | --- |
| `nctozar` | NetCDF files | Zarr stores |
| `scripts/zarrtonc.py` | Zarr stores | NetCDF files |
| `edrtozar` | a model run from an OGC EDR service | Zarr stores |

[docs/zarr-and-netcdf.md](docs/zarr-and-netcdf.md) explains what NetCDF, Zarr v2 and
Zarr v3 have in common and where they differ.

## Install

Needs Python 3.11 or newer. With [uv](https://docs.astral.sh/uv/), from a checkout of
this repository:

```bash
uv sync
uv run nctozar --help
```

Or with pip, which installs the commands `nctozar` and `edrtozar`:

```bash
pip install .
```

`scripts/zarrtonc.py` also needs xarray. `uv sync` installs it with the development
dependencies; with pip, `pip install xarray`.

## Quick start

```bash
# One file: writes out/forecast.zarr
uv run nctozar data/forecast.nc out/

# Every .nc file in a directory, each to a store of its own
uv run nctozar data/ out/

# To S3
uv run nctozar data/ s3://my-bucket/zarr --create-bucket
```

Each `name.nc` becomes `name.zarr` below the destination. Run the command again when
new files have arrived: stores that already exist are skipped, and a store that was
not finished is written again.

Read a store:

```python
import xarray as xr
ds = xr.open_zarr("out/forecast.zarr")
```

## What is converted

- **Variables** of numeric types, `char` and `string`. Variables of a compound or
  variable-length type are refused.
- **Groups**, with their attributes and variables, at any depth.
- **Values as stored.** Packed values stay packed, with their `scale_factor` and
  `add_offset`, and times stay numbers with their `units`. `--unpack` stores packed
  variables as their physical values instead.
- **Attributes**, of the file and of every variable, as they are.
- **Chunking** follows the file; a contiguous variable becomes one chunk.
- **Compression** follows the file: a variable compressed with deflate is stored with
  zlib at the same level, with shuffle if the file has it. See
  [Compression](#compression).

A few things are written in a particular way so that netcdf-c can read the store as
well, such as scalars and strings; [Store layout](#store-layout) lists them.

## Organising the stores

By default every file becomes a store of its own, directly below the destination.
Four options organise them differently:

| Option | Result | Typical use |
| --- | --- | --- |
| `--period-prefix '%Y/%m/%d'` | A store per file, in a folder per day of the file's own time | Observations |
| `--run-prefix '%Y/%m/%d'` | A store per file, in a folder per day of the file's model run | Model output |
| `--period-store 'radar_%Y%m%d.zarr'` | One store per period that grows as files arrive, with the timesteps of all its files | Observations |
| `--run-store 'model_%Y%m%dT%H.zarr'` | One store per model run that grows as files arrive | Model output |

The patterns are `strftime` patterns. The model run is the scalar variable of the file
with `standard_name: forecast_reference_time`; the file's own time is the first value
of its `time` coordinate (or of the dimension `--append-dim` names).

```bash
uv run nctozar data/radar/ out/radar --period-prefix '%Y/%m/%d'
uv run nctozar data/radar/ out/radar-daily --period-store 'radar_%Y%m%d.zarr' --unpack
```

A store per file is the simplest: a file and its store correspond one to one, and a
store never changes once written. The stores that grow need every file to have the
same variables, grid, packing and attributes. When each file is packed with its own
`scale_factor`, as radar composites often are, `--unpack` makes them fit together.
Files with groups cannot be collected into one store.

[docs/store-per-timestep.md](docs/store-per-timestep.md),
[docs/store-per-run.md](docs/store-per-run.md) and
[docs/store-per-period.md](docs/store-per-period.md) describe each layout in detail,
with what it costs on S3.

## Options

| Option | Meaning |
| --- | --- |
| `INPUT ...` | NetCDF files, or directories. From a directory the files directly in it that match `--pattern` are taken. |
| `DEST` | A local directory, or `s3://bucket[/prefix]`. |
| `--pattern '*.nc'` | Which files to take from an input directory. |
| `--compression source` | Default. Variables that are compressed in the NetCDF file are stored with zlib at the same level, with shuffle if the file has it; the rest uncompressed. |
| `--compression zstd` | As `source`, with zstd (level 3) in the place of zlib. |
| `--compression none` | Everything uncompressed. Readable by a netcdf-c without filter plugins. |
| `--zarr-format 2` | Default. Zarr v2 stores, which netcdf-c and adaguc-server read. |
| `--zarr-format 3` | Zarr v3 stores; see [Zarr v3](#zarr-v3). |
| `--period-prefix`, `--run-prefix`, `--period-store`, `--run-store` | See [Organising the stores](#organising-the-stores). |
| `--append-dim time` | The dimension along which a period or run store grows. |
| `--unpack` | Store packed variables as physical 32-bit float values. |
| `--overwrite` | Replace stores that already exist. |
| `--endpoint-url URL` | The S3 endpoint of an S3-compatible store other than AWS. Default: `$AWS_ENDPOINT_URL`. |
| `--create-bucket` | Create the bucket if it is missing. |
| `-v` | Log every variable. |

## Reading the stores

With xarray:

```python
import xarray as xr
ds = xr.open_zarr("out/forecast.zarr")                       # local
ds = xr.open_zarr("s3://my-bucket/zarr/forecast.zarr")       # S3, credentials from the environment
```

String variables come back as bytes in Zarr v2; decode them with
`ds["name"].str.decode("utf-8")`.

With the netcdf-c tools, if they have Zarr support and the filter plugins:

```bash
ncdump -h 'file:///absolute/path/out/forecast.zarr#mode=zarr,file'
```

A netcdf-c without the filter plugins either reports `undefined filter` (4.9.0) or
silently returns the compressed bytes as data (Ubuntu's 4.9.2), so check for the
plugins before trusting what it reads, or write the stores with `--compression none`.

adaguc-server, on its branch `zarr-support-version2`, reads Zarr v2 stores from disk
and from S3 with a reader of its own, and scans a directory of stores like a directory
of NetCDF files. [docs/adaguc-server.md](docs/adaguc-server.md) describes how to set
it up.

## Zarr v3

`--zarr-format 3` writes the same arrays as a Zarr v3 store. It works with every
layout and with `edrtozar`.

```bash
uv run nctozar data/ out-v3/ --zarr-format 3
```

The stores are for xarray, zarr-python and other Zarr v3 readers, and
`scripts/zarrtonc.py` reads them too. netcdf-c does not read Zarr v3 (4.9.3 and 4.10.1
answer `NetCDF: Unknown file format`), nor does adaguc-server.

With no netcdf-c to check against, a v3 store follows what xarray reads and writes.
The choices of [Store layout](#store-layout) that are not tied to the format are
kept: scalars on a `_scalar_` dimension, `_FillValue` also as an attribute, no chunk
larger than its array and all chunks written. What differs:

| | Zarr v2 | Zarr v3 |
| --- | --- | --- |
| Metadata | `.zgroup`, `.zarray` and `.zattrs` | one `zarr.json` per group and array |
| Dimension names | `_ARRAY_DIMENSIONS` attribute | `dimension_names` of the array |
| Deflate | `zlib` | `gzip` |
| Deflate with shuffle | `shuffle` filter and `zlib` | `blosc` with `cname: zlib` and `shuffle: shuffle` |
| zstd | `zstd` | `zstd` |
| zstd with shuffle | `shuffle` filter and `zstd` | `blosc` with `cname: zstd` and `shuffle: shuffle` |
| `_FillValue` attribute of a floating point variable | the number; left out when it is NaN | base64 of the value as float64 |
| `_FillValue` attribute of a char or string variable | the text | none; the value is the `fill_value` of the array only |
| String variable | UTF-8 bytes of a fixed length, `\|Sn` | `string`, of any length |
| Group | `.zgroup` and `.zattrs` | `zarr.json` |
| Chunk objects | `<variable>/0.0.0.0` | `<variable>/c/0/0/0/0` |
| A store is complete when | `.zmetadata` exists | the root `zarr.json` has `consolidated_metadata` |

- Zarr v3 has no shuffle codec. Blosc is the v3 codec that shuffles and compresses in
  one, at the deflate level of the source. A 112 MB store in v2 was 113 MB in v3;
  with `gzip` alone, without shuffle, one of its variables was 17% larger.
- The base64 `_FillValue` is how xarray writes it in Zarr v3. xarray fails to open a
  v3 store that has a number there for a floating point variable. The Zarr
  `fill_value` of the array holds the same value in the normal way. Integer variables
  have a plain number in both places.
- A char variable, such as the scalar that holds the projection in many files, is
  `|S1` in v2. Zarr v3 has no such type in its specification; zarr-python stores it
  as `null_terminated_bytes` and warns that other Zarr libraries may not read it.
- xarray fails to open a v3 store in which a char or string array has a `_FillValue`
  attribute, so there it is left out.
- A store has one format. A store that exists in the other format is refused, also
  for adding timesteps to it; `--overwrite` replaces it.

## Compression

`--compression source`, the default, keeps the compression of the file: deflate
becomes zlib (Zarr v2) or gzip (Zarr v3) at the same level, with shuffle where the
file has it. Variables that are not compressed in the file stay uncompressed.

`--compression zstd` uses zstd in the place of deflate, at level 3, the default of
zstd; the deflate level of the file says nothing about zstd levels. Shuffle still
follows the file. netcdf-c reads such a store when it has its zstd filter plugin;
that was checked with netcdf-c 4.10.1, the one inside the Python `netCDF4` package.
For the data it was tried on it made little difference in size, in MB:

| | zlib (`source`) | zstd |
| --- | --- | --- |
| A model file of 90 levels, Zarr v2 | 112 | 120 |
| The same, Zarr v3 | 113 | 113 |
| Three radar files, Zarr v2 or v3 | 15 | 14 |

`--compression none` stores everything uncompressed: about three times larger for the
model file above, but readable by any netcdf-c with Zarr support.

## Store layout

netcdf-c reads far less of Zarr than Python does. In Zarr v2 these choices were each
needed to make netcdf-c 4.9.0 and 4.9.2 read the result correctly:

| Choice | Reason |
| --- | --- |
| Zarr format 2 with `_ARRAY_DIMENSIONS` | netcdf-c 4.9.x does not read Zarr v3. |
| Scalars stored as one element on a `_scalar_` dimension | netcdf-c fails to open a store containing an array with `shape: []`. Affects for example `forecast_reference_time` and grid mapping variables. |
| `_FillValue` written as an attribute as well as the Zarr `fill_value` | Otherwise netcdf-c does not expose a `_FillValue` attribute. |
| Only zlib and shuffle, unless zstd is asked for | The filters netcdf-c provides itself. |
| No chunk larger than its array | netcdf-c fails to open a store in which `chunks` exceeds `shape` in any dimension. |
| All chunks are written, also those holding only fill values | Not checked how netcdf-c treats missing chunks, so none are left out. |
| String variables as UTF-8 bytes of a fixed length (`\|Sn`) | netcdf-c 4.10.1 reads these as strings. It fails to open a store that has the variable-length strings xarray writes (`vlen-utf8`), or `<Un`. |

Other things that carry over:

- **Groups** of the file become groups of the store. netcdf-c 4.10.1 reads them as
  groups. A dimension is only a name in a store, so a variable in a group refers to a
  dimension of a parent group by its name.
- **Char variables** keep their type (`|S1`). Many files have a char scalar whose
  attributes hold the projection; netcdf-c presents it as a string, with the same
  attributes.
- **String variables** are as wide as their longest value, and at least two bytes, so
  that one byte always means char. A store that grows keeps the width of its first
  file: a later file with a longer string is refused.

The consolidated metadata (`.zmetadata`) is written last. A store that has it is
complete; a store without it was interrupted and is written again by the next run.

## On S3

Every `DEST` can be an S3 prefix, `s3://bucket[/prefix]`. Credentials come the usual
AWS way: `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, `AWS_PROFILE`, or `~/.aws`.

```bash
AWS_PROFILE=my-profile uv run nctozar data/ s3://my-bucket/zarr
```

For an S3-compatible store other than AWS, set `AWS_ENDPOINT_URL` or pass
`--endpoint-url`.

### A local S3 with docker compose

To try it out, `docker-compose.yml` runs a local S3
([Versity S3 Gateway](https://github.com/versity/versitygw)) on
`http://localhost:7070`, which stores its buckets as plain directories in `./s3data`.

```bash
docker compose up -d
source local-s3.env        # local credentials and AWS_ENDPOINT_URL

uv run nctozar data/radar/ s3://radar --create-bucket --period-prefix '%Y/%m/%d'
aws s3 ls --recursive s3://radar/ | grep .zmetadata
```

```python
import xarray as xr
ds = xr.open_zarr("s3://radar/2024/05/28/radar_202405280015.zarr")   # with local-s3.env sourced
```

Treat `./s3data` as read-only. The gateway keeps a checksum for every object, so a
file changed by hand there can no longer be read through S3. Objects written just
before a power loss can come back empty; start the gateway with `VGW_FSYNC=true` if
that matters. If your uid is not 1000, start it with
`S3_UID=$(id -u) S3_GID=$(id -g) docker compose up -d` so the files in `./s3data`
belong to you.

The credentials in `local-s3.env` and the compose files are for this local gateway
only, which listens on `127.0.0.1`.

## Back to NetCDF

`scripts/zarrtonc.py` writes Zarr stores back to NetCDF files: the reverse of
`nctozar`. It takes one store, or a directory with stores at any depth, and keeps the
folder layout. Files that already exist are skipped.

```bash
uv run python scripts/zarrtonc.py out/ back-to-netcdf/
```

Values, attributes and packing are copied as stored, and chunks, shuffle and deflate
level follow the store. Stores in Zarr v2 and Zarr v3 are both read. A file that went
through `nctozar` and back has the same variables, dimensions, attributes, values and
chunking as the original; only the order of the variables and dimensions in the file
can differ, because a Zarr store does not keep it. The scalars on a `_scalar_`
dimension become scalars again.

Groups of a store become groups of the file. Three things come back differently: a
dimension that the file had in a parent group is written in every group that uses
it, string variables are written without chunks and compression, and a floating
point variable without `_FillValue` gets one of NaN.

It reads local stores only; a store on the local S3 is also a plain directory below
`./s3data/<bucket>/`. It does not convert stores compressed with zstd: it stops with
an error that names the codec.

## Download a model run from EDR

`edrtozar` fetches one model run from an
[OGC API - Environmental Data Retrieval](https://ogcapi.ogc.org/edr/) instance, with
cube queries on the native grid, and writes it to Zarr.

EDR does not say how the data is laid out in a file, so the stores mirror a
`--template` NetCDF file of the same model: variable and dimension names, packing,
chunking and attributes come from the template; values, grid coordinates, times and
levels come from EDR. The result can be served in the same way as the template.

```bash
uv run edrtozar \
  'https://<edr-server>/edr/collections/<collection>/instances/<run>' \
  out/soundings \
  --template data/soundings_20250902T10.nc \
  --parameters <parameter> \
  --timesteps 2 \
  --store-pattern '{run:%Y/%m/%d}/soundings_{run:%Y%m%dT%H}_{time:%Y%m%dT%H}.zarr'
```

With `--store-pattern` it writes one store per timestep, in the same layout as
`nctozar --run-prefix`. The pattern is a Python format string with the datetimes
`run` (reference time) and `time` (valid time). Without it, `DEST` is a single store
that holds the whole run with a time dimension.

Leave out `--parameters` and `--timesteps` and it downloads the whole run, which is
heavy on the service: 5 parameters x 36 timesteps x 90 levels is 2160 requests of
about 30 MB of JSON each, which took two to three hours. Ask the operator of the
service before you download full runs; EDR is meant for subsets, and most providers
offer bulk downloads of their model data elsewhere. Narrow a download down with
`--parameters`, `--levels` and `--timesteps`, and keep `--workers` low.

An interrupted download continues where it stopped when the same command is run
again: with `--store-pattern` from the first store that is not complete, otherwise
from progress kept in `<store>.progress.json` next to the store. `edrtozar --help`
lists all options; `--compression` and `--zarr-format` are the same as for `nctozar`.

## Tests

```bash
uv run pytest
```

One test reads a converted store with `ncdump`; it is skipped when netcdf-c tools
with NCZarr support are not installed.

## License

[Apache License 2.0](LICENSE).

## Acknowledgement

<a href="https://cloudnes.org"><img src="docs/images/cloud-nes-logo.png" alt="CLOUD-NES" width="320"></a>

This work is done for [CLOUD-NES](https://cloudnes.org), a project funded by NWO
through the Thematic Digital Competence Centre for the Natural & Engineering Sciences
(TDCC NES). CLOUD-NES helps researchers publish, access and process research data more
efficiently with cloud-native methods. With geospatial data as a case study, it builds
a prototype cloud-native data repository, converts datasets into cloud-optimized
formats and benchmarks them against traditional approaches. It also offers hands-on
training for researchers, research supporters and data publishers; the workshop at
KNMI that uses this repository is part of that training.

The CLOUD-NES logo belongs to the CLOUD-NES project and is not covered by the license
of this repository.

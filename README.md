# nctozar

Converts NetCDF files to Zarr stores on S3, in a layout that netcdf-c (and therefore
adaguc-server) can read.

The layout in use is one store per NetCDF file, in a folder hierarchy by time
(`YYYY/MM/DD/`), which adaguc-server lists like files in a directory. It is
used for the 3D radar composite and the UWCW DINI soundings; see
[docs/store-per-timestep.md](docs/store-per-timestep.md).

`nctozar` can also collect files into larger stores that grow as files arrive. These
layouts were tried and are not used: one store per model run
([docs/store-per-run.md](docs/store-per-run.md)) and one store per period, for
example per day ([docs/store-per-period.md](docs/store-per-period.md)).

Built for the UWCW soundings files in `/data/adaguc-data/arcusuwcw_soundings/`, but
it works for any flat NetCDF file with numeric variables.

The stores are Zarr v2, the format netcdf-c reads. With `--zarr-format 3` they are
written as Zarr v3 instead, for readers such as xarray; see [Zarr v3](#zarr-v3).

[docs/zarr-and-netcdf.md](docs/zarr-and-netcdf.md) explains what NetCDF, Zarr v2 and
Zarr v3 have in common, and how adaguc-server scans and indexes `.zarr` directories
as files.

Three tools, all of which work on local directories as well as on S3:

| Tool | From | To |
| --- | --- | --- |
| `nctozar` | NetCDF files | Zarr stores |
| `edrtozar` | a model run from an EDR service | Zarr stores |
| `scripts/zarrtonc.py` | Zarr stores | NetCDF files |

Nothing needs Docker. The local S3 from `docker-compose.yml` is only there to show
that the same stores also work on S3; see [On S3](#on-s3).

## Quick start, on local disk

```bash
uv sync

# Soundings: one store per file, in a folder per model run
uv run nctozar /data/adaguc-data/arcusuwcw_soundings /data/adaguc-data/zarr/arcusuwcw-soundings \
  --run-prefix '%Y/%m/%d'

# Radar: one store per file, in a folder per observation time
uv run nctozar /data/adaguc-data/RADAR/EWC/3d-radar-composite/1/2024/05/28 /data/adaguc-data/3dradarzarr \
  --period-prefix '%Y/%m/%d'

# And back: every store to a NetCDF file, in the same folders
uv run python scripts/zarrtonc.py /data/adaguc-data/zarr/arcusuwcw-soundings \
  /data/adaguc-data/netcdf/arcusuwcw-soundings
```

Each `name.nc` becomes `name.zarr`, below a folder named by the model run of the
file (`--run-prefix`) or by its own time (`--period-prefix`). Run the command again
whenever files have arrived: files that are already converted are skipped. Without
either option the stores go directly below the destination.

Files can instead be collected into stores that grow, one per model run
(`--run-store`) or one per period, for example per day:

```bash
uv run nctozar /data/adaguc-data/RADAR/EWC/3d-radar-composite/1/2024/05/28 /data/adaguc-data/3dradarzarr-daily \
  --period-store '3D_RADAR_COMPOSITE_%Y%m%d.zarr' --unpack
```

`--unpack` is needed there because each radar file is packed with its own
`scale_factor`; without it `nctozar` refuses to combine them.

Read a store back in Python:

```python
import xarray as xr
ds = xr.open_zarr("/data/adaguc-data/3dradarzarr/2024/05/28/3D_RADAR_COMPOSITE_202405280015.zarr")
```

Or with the netcdf-c tools, if they have Zarr support and the filter plugins:

```bash
ncdump -h 'file:///data/adaguc-data/3dradarzarr/2024/05/28/3D_RADAR_COMPOSITE_202405280015.zarr#mode=zarr,file'
```

## Back to NetCDF

`scripts/zarrtonc.py` writes Zarr stores back to NetCDF files: the reverse of
`nctozar`. It takes one store, or a directory with stores at any depth, and keeps the
folder layout. Files that already exist are skipped.

```bash
uv run python scripts/zarrtonc.py SRC DEST
```

Values, attributes and packing are copied as stored, and chunks, shuffle and deflate
level follow the store. Stores in Zarr v2 and Zarr v3 are both read. A file that went
through `nctozar` and back has the same
variables, dimensions, attributes, values and chunking as the original; only the order
of the variables and dimensions in the file can differ, because a Zarr store does not
keep it. The scalars that netcdf-c writes with a `_scalar_` dimension become scalars
again.

This is how the NetCDF files in `/data/adaguc-data/netcdf/arcusuwcw-soundings/` were
made, from the soundings downloaded with `edrtozar`, so that the NetCDF and Zarr
datasets in adaguc-server serve the same data.

It reads local stores only, and needs `xarray`, which is in the dev dependencies that
`uv sync` installs.

## Download a run from EDR

`edrtozar` fetches one model run from an EDR instance (cube query, native grid). With
`--store-pattern` it writes one store per timestep, in the same layout as `nctozar`
writes from NetCDF files; this is how the soundings were made:

```bash
uv run edrtozar \
  https://geoservices.knmi.nl/edr/collections/uwcw-ha-det-dini-5p5km.ml/instances/202611190900 \
  /data/adaguc-data/zarr/arcusuwcw-soundings \
  --template /data/adaguc-data/arcusuwcw_soundings/uwcw_ha43_dini_5p5km_soundings_geoweb_nc_20250902T10_20250902T10.nc \
  --timesteps 36 \
  --store-pattern '{run:%Y/%m/%d}/uwcw_ha43_dini_5p5km_soundings_geoweb_nc_{run:%Y%m%dT%H}_{time:%Y%m%dT%H}.zarr'
```

The pattern is a Python format string with the datetimes `run` (reference time) and
`time` (valid time). The names above are those of the NetCDF files for that run and
time, so the sounding dataset in adaguc-server picks them up with the same filter.

Without `--store-pattern`, DEST is a single store that holds the whole run with a time
dimension.

EDR does not say how the data is laid out on disk, so the stores mirror the
`--template` NetCDF file: variable and dimension names (`wind_speed_ml` in EDR is
`wind-speed-ml` in the file), packing, chunking and attributes come from the
template; values, grid coordinates, times and levels come from EDR. The result can
be served with the same adaguc dataset configuration as the template.

A full run is heavy on the service: 5 parameters x 36 timesteps x 90 levels is 2160
requests of about 30 MB of JSON each, which takes two to three hours. Narrow it down
with `--parameters`, `--levels` and `--timesteps`. An interrupted download continues
where it stopped when the same command is run again: with `--store-pattern` from the
first store that is not complete, otherwise from progress kept in
`<store>.progress.json` next to the store.

## On S3

Every `DEST` above can also be an S3 prefix, `s3://bucket[/prefix]`. This is an
extra, to show that the same stores work on S3 and that adaguc-server reads them
from there too.

### A local S3 with docker compose

`docker-compose.yml` runs a local S3 ([Versity S3 Gateway](https://github.com/versity/versitygw))
on `http://localhost:7070` that stores its buckets as plain directories in `./s3data`.

```bash
docker compose up -d
source local-s3.env        # local credentials + AWS_ENDPOINT_URL

uv run nctozar /data/adaguc-data/arcusuwcw_soundings s3://arcusuwcw-soundings --create-bucket \
  --run-prefix '%Y/%m/%d'
uv run nctozar /data/adaguc-data/RADAR/EWC/3d-radar-composite/1/2024/05/28 s3://radar --create-bucket \
  --period-prefix '%Y/%m/%d'

aws s3 ls --recursive s3://radar/ | grep .zmetadata
```

`edrtozar` takes an `s3://` destination in the same way; the soundings on the local
S3 were downloaded with the command above and `s3://arcusuwcw-soundings` as
destination.

Read a store back in Python (with `local-s3.env` sourced):

```python
import xarray as xr
ds = xr.open_zarr("s3://radar/2024/05/28/3D_RADAR_COMPOSITE_202405280015.zarr")
```

`scripts/zarrtonc.py` reads local stores only. A store on the local S3 is also a
plain directory below `./s3data/<bucket>/`, and can be converted from there.

Treat `./s3data` as read-only. The gateway keeps a checksum for every object, so a
file changed by hand there can no longer be read through S3. Objects written just
before a power loss can come back empty; start the gateway with `VGW_FSYNC=true`
if that matters.

If your uid is not 1000, start the gateway with `S3_UID=$(id -u) S3_GID=$(id -g) docker compose up -d`
so the files in `./s3data` belong to you.

### Real S3

Leave `AWS_ENDPOINT_URL` unset (or pass `--endpoint-url` for another S3-compatible
store) and provide credentials the usual AWS way:

```bash
AWS_PROFILE=my-profile uv run nctozar /data/adaguc-data/arcusuwcw_soundings s3://my-bucket/soundings
```

## Options

These are for `nctozar`; see `edrtozar --help` for the EDR downloader, which has
`--compression` and `--zarr-format` too.

| Option | Meaning |
| --- | --- |
| `--compression source` | Default. Variables that are compressed in the NetCDF file are stored with zlib + shuffle at the same level; the rest uncompressed. |
| `--compression zstd` | As `source`, with zstd (level 3) in the place of zlib: the variables that are compressed in the NetCDF file get zstd, with shuffle if the file has it. See [Compression with zstd](#compression-with-zstd). |
| `--compression none` | Everything uncompressed. About 3x larger for the soundings files, but readable by a netcdf-c without filter plugins. |
| `--zarr-format 2` | Default. Zarr v2 stores, which netcdf-c and adaguc-server read. |
| `--zarr-format 3` | Zarr v3 stores; see [Zarr v3](#zarr-v3). |
| `--run-prefix PATTERN` | Put each store below a folder named by this `strftime` pattern of the file's model run (`forecast_reference_time`), e.g. `'%Y/%m/%d'`. |
| `--period-prefix PATTERN` | The same, with the file's own time. |
| `--run-store PATTERN` | One store per model run, named by this `strftime` pattern of the run's reference time. |
| `--period-store PATTERN` | One store per period, named by this `strftime` pattern of the file's own time. |
| `--append-dim time` | The dimension along which a run or period store grows. |
| `--unpack` | Store packed variables as physical 32-bit float values. Needed with the two options above when every file has its own `scale_factor`, as the radar files do. |
| `--overwrite` | Replace stores that already exist. |
| `--create-bucket` | Create the bucket if it is missing. |
| `--pattern '*.nc'` | Which files to pick up from an input directory. |

## Store layout

The data is copied as stored (unless `--unpack` is given): packed values stay packed
and time values stay numbers, with `scale_factor`, `units` and all other attributes
carried over. Chunking follows
the source file (`1 x 90 x 60 x 60` for the soundings, so one object holds the full
profile for a 60 x 60 block of grid points).

netcdf-c reads far less of Zarr than Python does. These choices were each needed to
make netcdf-c 4.9.0 and 4.9.2 read the result correctly:

| Choice | Reason |
| --- | --- |
| Zarr format 2 with `_ARRAY_DIMENSIONS` | netcdf-c 4.9.x does not read Zarr v3. |
| Scalars stored as one element on a `_scalar_` dimension | netcdf-c fails to open a store containing an array with `shape: []`. Affects `forecast_reference_time` and the grid mapping variable. |
| `_FillValue` written as an attribute as well as the Zarr `fill_value` | Otherwise netcdf-c does not expose a `_FillValue` attribute. |
| Only zlib and shuffle, unless zstd is asked for | The filters netcdf-c provides itself. |
| No chunk larger than its array | netcdf-c fails to open a store in which `chunks` exceeds `shape` in any dimension. |
| All chunks are written, also those holding only fill values | Not checked how netcdf-c treats missing chunks, so none are left out. |

### Compression with zstd

`--compression zstd` compresses with zstd where `source` uses zlib. Shuffle still
follows the NetCDF file, and variables that are not compressed there stay
uncompressed. The level is 3, the default of zstd; the deflate level of the file says
nothing about zstd levels.

netcdf-c reads such a store when it has its zstd filter plugin. That was checked with
netcdf-c 4.10.1, the one inside the Python `netCDF4` package. The Zarr reader of
adaguc-server (branch `zarr-support-version2`) decodes zstd when it is built with
`libzstd-dev`; that was not tried with these stores.

It made little difference in size for the data here, in MB:

| | zlib (`source`) | zstd |
| --- | --- | --- |
| One soundings file, Zarr v2 | 112 | 120 |
| One soundings file, Zarr v3 | 113 | 113 |
| Three radar files, Zarr v2 or v3 | 15 | 14 |

`scripts/zarrtonc.py` does not convert stores with zstd: it stops with an error that
names the codec.

### Zarr v3

`--zarr-format 3` writes the same arrays as a Zarr v3 store. It is an option of
`nctozar` and of `edrtozar`, and works with every layout: a store per file, a store
per run or period that grows, and the EDR downloads.

```bash
uv run nctozar /data/adaguc-data/arcusuwcw_soundings /data/adaguc-data/zarr3/arcusuwcw-soundings \
  --run-prefix '%Y/%m/%d' --zarr-format 3
```

adaguc-server cannot serve these stores yet. Its own Zarr reader reads Zarr v2 only,
and netcdf-c does not read Zarr v3 either: netcdf-c 4.9.3 and 4.10.1 answer
`NetCDF: Unknown file format`. The stores are for xarray, zarr-python and other
Zarr v3 readers, and `scripts/zarrtonc.py` reads them too.

With no netcdf-c to check against, a v3 store follows what xarray reads and writes.
The choices from the table above that are not tied to the format are kept: scalars on
a `_scalar_` dimension, `_FillValue` also as an attribute, no chunk larger than its
array and all chunks written. What differs:

| | Zarr v2 | Zarr v3 |
| --- | --- | --- |
| Metadata | `.zgroup`, `.zarray` and `.zattrs` | one `zarr.json` per group and array |
| Dimension names | `_ARRAY_DIMENSIONS` attribute | `dimension_names` of the array |
| Deflate | `zlib` | `gzip` |
| Deflate with shuffle | `shuffle` filter and `zlib` | `blosc` with `cname: zlib` and `shuffle: shuffle` |
| zstd | `zstd` | `zstd` |
| zstd with shuffle | `shuffle` filter and `zstd` | `blosc` with `cname: zstd` and `shuffle: shuffle` |
| `_FillValue` attribute of a floating point variable | the number; left out when it is NaN | base64 of the value as float64 |
| Chunk objects | `<variable>/0.0.0.0` | `<variable>/c/0/0/0/0` |
| A store is complete when | `.zmetadata` exists | the root `zarr.json` has `consolidated_metadata` |

- Zarr v3 has no shuffle codec. Blosc is the v3 codec that shuffles and compresses in
  one, at the deflate level of the source. A soundings store is 113 MB in v3 and
  112 MB in v2; with `gzip` alone `air-temperature-ml` was 17% larger.
- The base64 `_FillValue` is how xarray writes it in Zarr v3. xarray fails to open a
  v3 store that has a number there for a floating point variable. The Zarr
  `fill_value` of the array holds the same value in the normal way. Integer variables,
  such as the packed soundings and radar data, have a plain number in both places.
- A store has one format. A store that exists in the other format is refused, also
  for adding timesteps to it; `--overwrite` replaces it. A store that was not
  finished is written again in the format asked for.

## Reading from adaguc-server

adaguc-server reads the stores through netcdf-c, which needs Zarr support and the
filter plugins (zlib and shuffle). This works with branch `zarr-support-version2` of
adaguc-server.

### From disk

No S3 and no Docker are needed. Build adaguc-server from that branch against a
netcdf-c with Zarr support and the filter plugins, and give the layer a directory as
`FilePath`:

```xml
<FilePath filter="^3D_RADAR_COMPOSITE_[0-9]+\.zarr$">/data/adaguc-data/3dradarzarr/</FilePath>
```

adaguc-server scans every store below it whose name matches the filter, like files in
a directory. A store is a directory, but it is read as one file and not descended
into. A normal scan picks up new stores and drops the ones that are gone.

The datasets in `/data/adaguc-datasets/` that read from disk:

| Dataset | Reads | Compare with |
| --- | --- | --- |
| `radar3d_zarr_disk.xml` | `/data/adaguc-data/3dradarzarr/` | `radar3d_netcdf.xml` |
| `uwcw_ha43_dini_sounding_zarr_disk.xml` | `/data/adaguc-data/zarr/arcusuwcw-soundings/` | `uwcw_ha43_dini_sounding_netcdf_disk.xml` |
| `uwcw_ha43_dini_sounding_netcdf_disk.xml` | `/data/adaguc-data/netcdf/arcusuwcw-soundings/` (written by `scripts/zarrtonc.py`) | the two Zarr sounding datasets |

`uwcw_ha43_dini_sounding_2025.xml` serves the original sounding file of 2025-09-02.

### From S3

adaguc-server reads the stores from S3 with a layer whose `FilePath` is a netcdf-c
S3 URL:

```xml
<FilePath filter="">https://nctozar-s3:7443/radar/2024/05/28/3D_RADAR_COMPOSITE_202405280015.zarr#mode=zarr,s3</FilePath>
```

A URL of which the path ends in a slash is a directory of stores, which adaguc-server
lists through the S3 API and scans like files in a directory:

```xml
<FilePath filter="^3D_RADAR_COMPOSITE_[0-9]+\.zarr$">https://nctozar-s3:7443/radar/#mode=zarr,s3</FilePath>
```

The datasets in `/data/adaguc-datasets/` that read from the local S3:

| Dataset | Reads | Compare with |
| --- | --- | --- |
| `radar3d_zarr_s3.xml` | `radar` | `radar3d_netcdf.xml` |
| `uwcw_ha43_dini_sounding_zarr_s3.xml` | `arcusuwcw-soundings` | `uwcw_ha43_dini_sounding_netcdf_disk.xml` |

Both returned the same output as the NetCDF files they were made from, also for
several model runs at once; [docs/store-per-timestep.md](docs/store-per-timestep.md)
lists what was compared and describes how new stores are picked up. For the
soundings that comparison was made with test files; the run of 2026-11-19 now on S3
has its NetCDF counterpart in `uwcw_ha43_dini_sounding_netcdf_disk.xml`, which has
not been compared yet.

This needs four things.

**1. An adaguc-server with S3 support.** Branch `zarr-support-version2` of
adaguc-server has the changes:

- The `Dockerfile` builds netcdf-c from a commit on its main branch with S3 support
  and the filter plugins. No release has both the fixes adaguc-server needs and S3;
  see the comment in the Dockerfile.
- `FilePath` values that are URLs are no longer run through the path clean-up that
  turned `https://` into `https:/`.
- An S3 lister (`adagucserverEC/utils/S3Lister.cpp`) for directories of stores, and
  `scan.sh -f` accepting the URL of a store.
- The `AWS_*` environment variables are passed on to the adaguc binary.

```bash
cd <adaguc-server>
docker build -t knmiadaguc/adaguc-server:zarr-s3 --add-host=host.docker.internal:host-gateway .
```

**2. An https endpoint.** netcdf-c only speaks https to S3 and verifies the
certificate. The `s3-tls` service serves the same `./s3data` on
`https://localhost:7443` with a self-signed certificate:

```bash
./scripts/make-local-cert.sh
docker compose -f docker-compose.yml -f docker-compose.adaguc.yml up -d
```

The second compose file attaches the endpoint to adaguc's docker network, where it
is reachable as `nctozar-s3:7443`.

**3. Credentials and the certificate in the adaguc containers.**
`adaguc/docker-compose.s3.yml` adds them to adaguc-server's own compose file:

```bash
cd <adaguc-server>/Docker
NCTOZAR_DIR=<this project> docker compose -f docker-compose.yml -f $NCTOZAR_DIR/adaguc/docker-compose.s3.yml up -d
```

**4. A scan**, as for any dataset: `docker exec my-adaguc-server scan.sh -d radar3d_zarr_s3`

### What does not work yet

- **The Docker image has to be rebuilt** to get the S3 lister. The image built
  earlier (`knmiadaguc/adaguc-server:zarr-s3`) reads single stores only; the lister
  was built and tried with a local build of adaguc-server.
- **A store that has grown is not noticed by a normal scan.** adaguc-server decides
  from the file date whether to scan again, and a URL has none. This does not matter
  for one store per timestep, where stores never change. For stores that grow,
  `scan.sh -t` (recreate the tables) picks up the new timesteps. `scan.sh -r`
  (rescan) should be the lighter way, but it currently fails with a database error,
  also for ordinary NetCDF datasets.
- **Reading is slow**: about 1 s per map. Not looked into yet.
- **Plain http endpoints** cannot be used: netcdf-c always switches to https.

### What netcdf-c needs from a store

Found while testing, and all handled by `nctozar`: Zarr format 2, no scalar arrays,
`_FillValue` also as an attribute, only zlib and shuffle, and no chunk larger than
its array (see [Store layout](#store-layout)). A netcdf-c without the filter plugins
either reports `undefined filter` (4.9.0) or silently returns the compressed bytes
as data (Ubuntu's 4.9.2), so check for the plugins before trusting what it reads.

## Tests

```bash
uv run pytest
```

One test reads a converted store with `ncdump`; it is skipped when netcdf-c tools
with NCZarr support are not installed.

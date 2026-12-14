# Usage

[README](../README.md) · [Store format](store-format.md) · [EDR download](edrtozar.md)

## From Python or a notebook

A step-by-step walkthrough, with generated example data, is in
[notebooks/netcdftozarr-tutorial.ipynb](../notebooks/netcdftozarr-tutorial.ipynb).

```python
%pip install git+https://github.com/maartenplieger/nctozarr.git   # in a notebook cell

import nctozar

summary = nctozar.convert("data/", "out/", zarr_format=3)
print(summary)            # 12 converted, 0 skipped, 0 failed
summary.failed            # the files that could not be converted
```

`convert(inputs, dest, ...)` takes a file, a directory or a list of them, and the
options below as keyword arguments with underscores: `pattern`, `compression`,
`zarr_format`, `run_store`, `period_store`, `run_prefix`, `period_prefix`,
`append_dim`, `unpack`, `overwrite`, `endpoint_url`, `create_bucket`. It returns a
`Summary` (`converted`, `skipped`, `failed`, `ok`) and logs through the `nctozar`
logger; one bad file is listed in `failed` and does not stop the rest. Bad options
raise `ValueError`, a missing input `FileNotFoundError`. For S3, set the `AWS_*`
variables in the notebook's environment before calling it.

## What is converted

- **Variables** of numeric types, `char` and `string`. Compound and variable-length
  types are refused.
- **Groups**, with their attributes and variables, at any depth.
- **Values as stored.** Packed values stay packed, with `scale_factor` and
  `add_offset`; times stay numbers with their `units`. `--unpack` stores packed
  variables as physical values instead.
- **Attributes**, of the file and of every variable, as they are.
- **Chunking and compression** follow the file; see [store-format.md](store-format.md).

## Options

| Option | Meaning |
| --- | --- |
| `INPUT ...` | NetCDF files, or directories (files matching `--pattern`). |
| `DEST` | A local directory, or `s3://bucket[/prefix]`. |
| `--pattern '*.nc'` | Which files to take from an input directory. |
| `--compression source\|zstd\|none` | Default `source`; see [Compression](store-format.md#compression). |
| `--zarr-format 2\|3` | Default 2, which netcdf-c and adaguc-server read; see [Zarr v3](store-format.md#zarr-v3). |
| `--period-prefix`, `--run-prefix`, `--period-store`, `--run-store` | See below. |
| `--append-dim time` | The dimension along which a period or run store grows. |
| `--unpack` | Store packed variables as physical 32-bit floats. |
| `--overwrite` | Replace stores that already exist. |
| `--endpoint-url URL` | S3 endpoint other than AWS. Default `$AWS_ENDPOINT_URL`. |
| `--create-bucket` | Create the bucket if it is missing. |
| `-v` | Log every variable. |

## Organising the stores

By default every file becomes a store of its own, directly below the destination.

| Option | Result | Typical use |
| --- | --- | --- |
| `--period-prefix '%Y/%m/%d'` | A store per file, in a folder per day of the file's own time | Observations |
| `--run-prefix '%Y/%m/%d'` | A store per file, in a folder per day of its model run | Model output |
| `--period-store 'radar_%Y%m%d.zarr'` | One store per period, growing as files arrive | Observations |
| `--run-store 'model_%Y%m%dT%H.zarr'` | One store per model run, growing as files arrive | Model output |

The patterns are `strftime` patterns. The model run is the scalar variable with
`standard_name: forecast_reference_time`; the file's own time is the first value of its
`time` coordinate.

A store per file is the simplest and never changes once written; it is the layout in
use ([store-per-timestep.md](store-per-timestep.md)). Growing stores need every file
to have the same variables, grid, packing and attributes (`--unpack` helps when each
file has its own `scale_factor`), and cannot hold groups. See
[store-per-run.md](store-per-run.md) and [store-per-period.md](store-per-period.md).

## Reading the stores

```python
import xarray as xr
ds = xr.open_zarr("out/forecast.zarr")                  # local
ds = xr.open_zarr("s3://my-bucket/zarr/forecast.zarr")  # S3, credentials from the environment
```

Strings come back as bytes from Zarr v2; decode with `ds["name"].str.decode("utf-8")`.

With netcdf-c, if it has Zarr support **and the filter plugins**:

```bash
ncdump -h 'file:///absolute/path/out/forecast.zarr#mode=zarr,file'
```

Without the plugins netcdf-c either reports `undefined filter` (4.9.0) or silently
returns compressed bytes (Ubuntu's 4.9.2). Check for them, or write with
`--compression none`.

adaguc-server reads Zarr v2 stores directly: [adaguc-server.md](adaguc-server.md).

## On S3

Every `DEST` can be `s3://bucket[/prefix]`. Credentials come the usual AWS way
(`AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, `AWS_PROFILE`, or `~/.aws`). For an
S3-compatible store set `AWS_ENDPOINT_URL` or pass `--endpoint-url`.

To try it out, `docker-compose.yml` runs a local S3
([Versity S3 Gateway](https://github.com/versity/versitygw)) on
`http://localhost:7070`, with its buckets as plain directories in `./s3data`:

```bash
docker compose up -d
source local-s3.env        # local credentials and AWS_ENDPOINT_URL
uv run nctozar data/radar/ s3://radar --create-bucket --period-prefix '%Y/%m/%d'
```

Treat `./s3data` as read-only: the gateway keeps a checksum per object. If your uid is
not 1000, start it with `S3_UID=$(id -u) S3_GID=$(id -g) docker compose up -d`. The
credentials in `local-s3.env` are for this local gateway only.

## Back to NetCDF

```bash
uv run python scripts/zarrtonc.py out/ back-to-netcdf/
```

`scripts/zarrtonc.py` takes one store, or a directory with stores at any depth, and
keeps the folder layout; existing files are skipped. Zarr v2 and v3 are both read.
Values, attributes and packing are copied as stored; chunks, shuffle and deflate level
follow the store. A file that went through `nctozar` and back has the same variables,
dimensions, attributes, values and chunking; only the order of variables and dimensions
can differ.

Limits: local stores only (a store on the local S3 is a plain directory below
`./s3data/<bucket>/`); zstd stores are refused. Three things come back differently: a
dimension of a parent group is written in every group that uses it, string variables
are written without chunks and compression, and a floating point variable without
`_FillValue` gets one of NaN.

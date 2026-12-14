# Serving the stores with adaguc-server

[README](../README.md) · [Usage](usage.md) · [One store per timestep](store-per-timestep.md)

adaguc-server reads the stores `nctozar` writes with a Zarr reader of its own, on its
branch `zarr-support-version2` (state of 2026-11-24). The NetCDF library is not used,
so no netcdf-c with Zarr or S3 support and no filter plugins are needed.

- It reads Zarr v2 only; a `--zarr-format 3` store is refused with
  `is a Zarr v3 store, only Zarr v2 is supported`.
- It decodes zlib, gzip, zstd (built with `libzstd-dev`), blosc and shuffle, so
  `--compression source`, `none` and `zstd` all work.
- A layer with `<DataReader>NetCDF</DataReader>` reads through netcdf-c instead, which
  needs Zarr support, the filter plugins and, for S3, S3 support.

## A `.zarr` directory is a file

A layer points at a directory and filters on names, exactly as for NetCDF files; only
the `FilePath` and the filter change:

```xml
<FilePath filter="^3D_RADAR_COMPOSITE_[0-9]+\.zarr$">/data/adaguc-data/3dradarzarr/</FilePath>
```

A scan (`scan.sh -d <dataset>`) walks the directory and the ones below it. A directory
ending in `.zarr` is listed like a file, not descended into; its dimensions (time,
run, height) go in the database under its path, and a request reads only the chunks it
needs. A scan adds new stores and removes ones that are gone. Stores whose name starts
with a dot are skipped.

The date of a store is that of its directory, which does not change when chunks are
written below it, so **a store that grows is not reliably noticed**. Stores written
once, as in [store-per-timestep.md](store-per-timestep.md), avoid this.

## From disk

Build adaguc-server from the branch (needs `libzstd-dev`, `libblosc-dev`,
`libssl-dev`; `libdeflate-dev` makes zlib faster) and give the layer a directory as
`FilePath`. No S3 or Docker is needed.

## From S3

The `FilePath` is a URL; `s3` in the fragment makes the reader sign its requests. A
URL ending in a slash is a directory of stores, listed through the S3 API:

```xml
<FilePath filter="^3D_RADAR_COMPOSITE_[0-9]+\.zarr$">https://nctozar-s3:7443/radar/#mode=zarr,s3</FilePath>
```

Differences from disk: a new store is only indexed once its `.zmetadata` exists, and a
URL has no modification date, so an indexed store is not looked at again. Without
`AWS_*` credentials the reader does not sign, so a public bucket needs none.

To run it against the local S3 of this project with Docker:

1. **Build the image** from the branch:
   `docker build -t knmiadaguc/adaguc-server:zarr-support-version2 --add-host=host.docker.internal:host-gateway .`
   (An older `zarr-s3` image has no reader.)
2. **Give it an endpoint it can reach.** The `s3-tls` service serves `./s3data` on
   `https://localhost:7443` with a self-signed certificate:
   ```bash
   ./scripts/make-local-cert.sh
   docker compose -f docker-compose.yml -f docker-compose.adaguc.yml up -d
   ```
   It is reachable from adaguc's network as `nctozar-s3:7443`. The reader also takes
   `http://` URLs.
3. **Credentials and the certificate** go in with
   [adaguc/docker-compose.s3.yml](../adaguc/docker-compose.s3.yml):
   ```bash
   cd <adaguc-server>/Docker
   NCTOZAR_DIR=<this project> docker compose -f docker-compose.yml -f $NCTOZAR_DIR/adaguc/docker-compose.s3.yml up -d
   ```
   Set `ADAGUC_S3_IMAGE` for another image.
4. **Scan**: `docker exec my-adaguc-server scan.sh -d radar3d_zarr_s3`

## An open bucket for testing

`docker-compose.open-bucket.yml` serves a directory as the bucket `adaguc-zarr` on
`http://localhost:7080`, readable without credentials and read-only
(`OPEN_BUCKET_DATA` sets the directory, default `/data/adaguc-data/adaguc-zarr`).
`data/` holds converted stores plus the files that were not converted; `config/` holds
dataset configurations that read from the bucket (`ADAGUCENV_ZARR_BUCKET` sets its URL).
GeoJSON files are read from disk, because the NetCDF library cannot read them from a
bucket.

```bash
./scripts/open-bucket.sh     # first start sets an anonymous-read policy; needs the aws CLI
```

```xml
<FilePath filter="^3D_RADAR_COMPOSITE_.*\.zarr$">http://localhost:7080/adaguc-zarr/data/RADAR/EWC/3d-radar-composite/1/2024/05/28/#mode=zarr,s3</FilePath>
```

## What was compared

Datasets of the test set-up (not in this repository) served the same data from NetCDF
files and from stores: 3D radar and UWCW soundings, from disk and from S3. They gave
the same output, also for several model runs at once;
[store-per-timestep.md](store-per-timestep.md#what-this-was-checked-with) lists the
details. The open bucket was checked with 22 dataset configurations: each scanned
without errors and gave the same layers and images as from disk.

Speed: a WMS GetMap of the 3D radar composite on S3 took 0.95 s through netcdf-c (0.76 s
to open the store, 62 requests) and 0.07 s with the Zarr reader. The reader gets the
metadata in one request, fetches only needed chunks in parallel and decodes on several
threads.

## What does not work yet

- **Zarr v3 stores** are not read, by adaguc-server or netcdf-c.
- **A store that has grown** is not noticed by a normal scan. `scan.sh -t` (recreate
  tables) picks up new timesteps; `scan.sh -r` failed with a database error, also for
  ordinary NetCDF datasets.
- **On disk, a store still being written is indexed as it is.** Scan after conversion.
- **Autotiling** writes NetCDF tiles into the data directory; set
  `<TileSettings autotile="true">` to `false` for a read-only bucket.
- **Retention clean-up** deletes files, not store directories.

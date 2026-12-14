# Serving the stores with adaguc-server

adaguc-server reads the stores that `nctozar` writes with a Zarr reader of its own, on
its branch `zarr-support-version2`. The NetCDF library is not used for them, so
adaguc-server needs no netcdf-c with Zarr or S3 support and no filter plugins. This
document follows the source and documentation of that branch, and the set-up it was
tested with.

- It reads Zarr v2. A store written with `--zarr-format 3` is refused with
  `is a Zarr v3 store, only Zarr v2 is supported`.
- It decodes zlib, gzip, zstd and blosc and the shuffle filter, so stores written
  with `--compression source`, `none` or `zstd` can be read.
- A directory ending in `.zarr` is scanned and indexed as one file;
  [zarr-and-netcdf.md](zarr-and-netcdf.md) describes how.
- A layer with `<DataReader>NetCDF</DataReader>` reads a store through netcdf-c
  instead. That needs a netcdf-c with Zarr support, the filter plugins and, for S3,
  S3 support.

## From disk

No S3 and no Docker are needed. Build adaguc-server from that branch and give the
layer a directory as `FilePath`. The build needs `libzstd-dev`, `libblosc-dev` and
`libssl-dev`; with `libdeflate-dev` zlib chunks are inflated faster.

```xml
<FilePath filter="^3D_RADAR_COMPOSITE_[0-9]+\.zarr$">/data/adaguc-data/3dradarzarr/</FilePath>
```

adaguc-server scans every store below it whose name matches the filter, like files in
a directory. A store is a directory, but it is read as one file and not descended
into. A normal scan picks up new stores and drops the ones that are gone.

A layer for Zarr stores is the layer for the NetCDF files they were made from, with
another `FilePath` and a filter on `.zarr` in place of `.nc`.

## From S3

adaguc-server reads a store from S3 with a layer whose `FilePath` is the URL of the
store. The fragment is the notation of the NetCDF library, which the reader of
adaguc-server takes as well; `s3` in the mode makes it sign the requests:

```xml
<FilePath filter="">https://nctozar-s3:7443/radar/2024/05/28/3D_RADAR_COMPOSITE_202405280015.zarr#mode=zarr,s3</FilePath>
```

A URL of which the path ends in a slash is a directory of stores, which adaguc-server
lists through the S3 API and scans like files in a directory:

```xml
<FilePath filter="^3D_RADAR_COMPOSITE_[0-9]+\.zarr$">https://nctozar-s3:7443/radar/#mode=zarr,s3</FilePath>
```

The reader does not sign its requests when no `AWS_*` credentials are set, so a
public bucket needs none. With credentials set for another S3 service, it signs with
those, and a bucket that does not know them refuses the requests.

With the local S3 of this project and adaguc-server in Docker, this needs four things.

**1. An adaguc-server with the Zarr reader.** Branch `zarr-support-version2` of
adaguc-server has:

- The Zarr reader, for stores on disk, over HTTP(S) and on S3. Its `Dockerfile`
  installs the libraries the reader needs and builds a plain netcdf-c 4.9.0, without
  S3 support.
- An S3 lister (`adagucserverEC/utils/S3Lister.cpp`) for directories of stores, and
  `scan.sh -f` accepting the URL of a store.
- `FilePath` values that are URLs are no longer run through the path clean-up that
  turned `https://` into `https:/`.
- The `AWS_*` environment variables are passed on to the adaguc binary.

```bash
cd <adaguc-server>
docker build -t knmiadaguc/adaguc-server:zarr-support-version2 --add-host=host.docker.internal:host-gateway .
```

An image built before the reader was added does not read the stores:
`knmiadaguc/adaguc-server:zarr-s3` of 2026-11-19 has neither the reader nor the S3
lister.

**2. An endpoint that adaguc-server can reach.** The `s3-tls` service of
`docker-compose.yml` serves the same `./s3data` as the plain local S3, on
`https://localhost:7443` with a self-signed certificate.

```bash
./scripts/make-local-cert.sh
docker compose -f docker-compose.yml -f docker-compose.adaguc.yml up -d
```

The second compose file attaches the endpoint to adaguc's docker network, where it
is reachable as `nctozar-s3:7443`. The reader also takes `http://` URLs, for an
endpoint without TLS; netcdf-c does not, it always uses https for S3.

**3. Credentials and the certificate in the adaguc containers.** The reader signs
its requests with `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_REGION`, and
verifies the certificate of an https endpoint against the CA certificates of the
container. `adaguc/docker-compose.s3.yml` adds the credentials, and a CA bundle with
the self-signed certificate, to adaguc-server's own compose file:

```bash
cd <adaguc-server>/Docker
NCTOZAR_DIR=<this project> docker compose -f docker-compose.yml -f $NCTOZAR_DIR/adaguc/docker-compose.s3.yml up -d
```

It runs the image `knmiadaguc/adaguc-server:zarr-support-version2`; set
`ADAGUC_S3_IMAGE` for another one.

**4. A scan**, as for any dataset: `docker exec my-adaguc-server scan.sh -d radar3d_zarr_s3`

## An open bucket for testing

`docker-compose.open-bucket.yml` serves a directory as the bucket `adaguc-zarr` on
`http://localhost:7080`, readable without credentials. The directory is
`/data/adaguc-data/adaguc-zarr` unless `OPEN_BUCKET_DATA` names another one. In the
set-up it was made for, it has two folders:

| Folder | Holds |
| --- | --- |
| `data/` | Zarr stores converted from a tree of NetCDF files, and the files that were not converted (GeoJSON, HDF5, PNG, …), in the same folder structure. |
| `config/` | adaguc-server dataset configurations that read their data from the bucket, with the `includes/` and `subdatasets/` they use. Set `ADAGUC_DATASET_DIR` to this folder to use them. |

In those configurations every path to a store or a directory of stores is a URL in
the bucket, `{ADAGUCENV_ZARR_BUCKET}/data/...#mode=zarr,s3`, with
`http://localhost:7080/adaguc-zarr` as default; set the environment variable
`ADAGUCENV_ZARR_BUCKET` for another bucket. GeoJSON files are read from disk:
adaguc-server opens a file at a URL with the NetCDF library, which cannot read GeoJSON
from a bucket.

```bash
./scripts/open-bucket.sh
```

The first start gives the bucket a policy that allows anonymous reads and listing; it
is kept in `./open-bucket-meta`. Setting it needs the `aws` command line tool. The data
is mounted read-only and the gateway runs with `--readonly`, so nothing can be written
through it, also not with the credentials `nctozar` / `nctozar-secret`, which it
accepts as well. It listens on `127.0.0.1` only, and restarts with Docker.

In adaguc-server, a directory of stores in the bucket:

```xml
<FilePath filter="^3D_RADAR_COMPOSITE_.*\.zarr$">http://localhost:7080/adaguc-zarr/data/RADAR/EWC/3d-radar-composite/1/2024/05/28/#mode=zarr,s3</FilePath>
```

## What was compared

The datasets of the test set-up, which are not part of this repository, each served
the same data from NetCDF files and from the stores made of them:

| Dataset | Reads | Compare with |
| --- | --- | --- |
| `radar3d_zarr_disk.xml` | `/data/adaguc-data/3dradarzarr/` | `radar3d_netcdf.xml` |
| `uwcw_ha43_dini_sounding_zarr_disk.xml` | `/data/adaguc-data/zarr/arcusuwcw-soundings/` | `uwcw_ha43_dini_sounding_netcdf_disk.xml` |
| `uwcw_ha43_dini_sounding_netcdf_disk.xml` | `/data/adaguc-data/netcdf/arcusuwcw-soundings/` (written by `scripts/zarrtonc.py`) | the two Zarr sounding datasets |
| `radar3d_zarr_s3.xml` | the bucket `radar` on the local S3 | `radar3d_netcdf.xml` |
| `uwcw_ha43_dini_sounding_zarr_s3.xml` | the bucket `arcusuwcw-soundings` on the local S3 | `uwcw_ha43_dini_sounding_netcdf_disk.xml` |

The S3 datasets take the host and port of the endpoint from the environment variable
`ADAGUCENV_S3_ENDPOINT`, with `nctozar-s3:7443` as default.

They returned the same output as the NetCDF files they were made from, also for
several model runs at once; [store-per-timestep.md](store-per-timestep.md) lists what
was compared and describes how new stores are picked up. For the soundings on S3 that
comparison was made with test files; the run of 2026-11-19 now there has its NetCDF
counterpart in `uwcw_ha43_dini_sounding_netcdf_disk.xml`, which has not been compared
yet.

The open bucket was checked with copies of 22 dataset configurations: each scanned
without errors and gave the same layers and the same images from the bucket as from
disk.

## Speed

Read through netcdf-c, a map from a store on S3 took about 1 s. The release notes of
the branch give 0.95 s for a WMS GetMap of the 3D radar composite on S3 with the
NetCDF library, of which 0.76 s to open the store in 62 requests, and 0.07 s with the
Zarr reader, with the same image. The reader gets the metadata in one request from
`.zmetadata`, fetches only the chunks it needs, several at a time, and decodes them
on several threads.

## What does not work yet

- **Zarr v3 stores are not read**, by the reader of adaguc-server nor by netcdf-c.
- **A store that has grown is not noticed by a normal scan.** adaguc-server decides
  from the file date whether to scan again. A URL has none, and for a store on disk
  it is the date of the store directory, which does not change when chunks are
  written below it. This does not matter for one store per timestep, where stores
  never change. For stores that grow, `scan.sh -t` (recreate the tables) picks up the
  new timesteps. `scan.sh -r` (rescan) should be the lighter way, but it failed with
  a database error when it was tried, also for ordinary NetCDF datasets.
- **On disk a store that is still being written is indexed as it is.** On S3 a new
  store is only indexed once its `.zmetadata` exists; a directory on disk has no such
  check. Scan after the conversion has finished.
- **Autotiling writes NetCDF tiles next to the data.** A dataset with
  `<TileSettings autotile="true">` writes its tiles during a scan into the directory
  of the data; for a read-only bucket set it to `false`.
- **Retention clean-up does not remove stores.** It deletes files, and a store is a
  directory.

The reader of adaguc-server asks less of a store than netcdf-c does. According to its
documentation it takes the dimensions from `_ARRAY_DIMENSIONS`, uses the `fill_value`
of an array that has no `_FillValue` attribute, and reads a chunk that does not exist
as fill values.

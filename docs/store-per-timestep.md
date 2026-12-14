# One Zarr store per timestep

Every NetCDF file becomes its own small Zarr store, in a folder per day:
`YYYY/MM/DD/`. adaguc-server indexes the stores in the bucket the way it
indexes files in a directory. Nothing that has been written is ever changed.

This is the layout for both datasets:

| Data | Files | Hierarchy by | Example store |
| --- | --- | --- | --- |
| 3D radar composite | one per 5 minutes | observation time | `radar/2024/05/28/3D_RADAR_COMPOSITE_202405280015.zarr` |
| UWCW DINI soundings | one per run and hour | model run (reference time) | `arcusuwcw-soundings/2026/11/19/uwcw_..._nc_20261119T09_20261119T10.zarr` |

For the soundings the day folder follows the model run, not the valid time, so all
timesteps of a run are in the folder of the day the run started. The store name,
taken from the file, holds both the run and the valid time.

The radar archive can grow to a million timesteps, which is why stores are never
appended to: see [store-per-run.md](store-per-run.md) and
[store-per-period.md](store-per-period.md) for the layouts that do, and why they are
not used.

```mermaid
flowchart LR
    files["NetCDF files<br/>one timestep per file"]
    nctozar["nctozar --period-prefix<br/>or --run-prefix"]

    subgraph bucket["S3 bucket"]
        old["2024/05/27/<br/>an old day, removed by retention"]
        day["2024/05/28/<br/>the stores of today, up to 288"]
        next["2024/05/28/..._202405280015.zarr<br/>the newest file, a new store"]
    end

    adaguc["adaguc-server<br/>index in its database"]

    files --> nctozar
    nctozar -- "one new store per file" --> next
    bucket -- "scan: list the bucket,<br/>or be told the new store" --> adaguc

    classDef notPresent stroke-dasharray: 5 5
    class old notPresent
```

The dashed folder is no longer in the bucket.

## Writing the stores

```bash
# Radar: by the time of each file
uv run nctozar /data/adaguc-data/RADAR/EWC/3d-radar-composite/1/2024/05/28 s3://radar \
  --period-prefix '%Y/%m/%d'

# Soundings: by the model run of each file
uv run nctozar /data/adaguc-data/arcusuwcw_soundings s3://arcusuwcw-soundings \
  --run-prefix '%Y/%m/%d'
```

The soundings now on the local S3 are run 2026-11-19 09:00, downloaded from the
geoservices EDR service into the same layout with `edrtozar --store-pattern`, because
no recent NetCDF files are at hand; see [Download a model run from EDR](../README.md#download-a-model-run-from-edr).

Each `name.nc` becomes `name.zarr` with the values as they are in the file. Run the
command again whenever files have arrived: files that are already converted are
skipped. A store only gets its `.zmetadata` when it is complete, and an interrupted
conversion is redone.

Every store keeps the packing (`scale_factor`) of its own file, so `--unpack` is not
needed, also not for the radar files that are each packed differently.

Removing old data is deleting a day folder, for example
`aws s3 rm --recursive s3://radar/2024/05/27/`, followed by a scan of the
dataset to drop it from the index. A single model run shares its folder with the
other runs of that day; remove it by name, for example
`aws s3 rm --recursive s3://arcusuwcw-soundings/2026/11/19/ --exclude '*' --include '*_nc_20261119T09_*'`.

## Reading them in adaguc-server

The layer points at the bucket; the trailing slash makes it a directory of stores,
and the folders below it are listed as well:

```xml
<FilePath filter="^3D_RADAR_COMPOSITE_[0-9]+\.zarr$">https://{ADAGUCENV_S3_ENDPOINT}/radar/#mode=zarr,s3</FilePath>
<FilePath filter="^uwcw_ha43_dini_5p5km_soundings_geoweb_nc_.*\.zarr$">https://{ADAGUCENV_S3_ENDPOINT}/arcusuwcw-soundings/#mode=zarr,s3</FilePath>
```

The datasets are `radar3d_zarr_s3.xml` and `uwcw_ha43_dini_sounding_zarr_s3.xml` in
`/data/adaguc-datasets/`. The sounding dataset is a copy of
`uwcw_ha43_dini_sounding_2025.xml` with only the `FilePath`, its own database tables and
no retention.

What happens when a new file has been converted:

```mermaid
flowchart TD
    new["New store in the bucket"] --> how{"How does<br/>adaguc-server hear of it?"}
    how -- "scan.sh -d dataset" --> list["List the hierarchy through the S3 API<br/>one request per folder"]
    list --> known{"Store already<br/>in the database?"}
    known -- "yes" --> skip["Skip it"]
    known -- "no" --> complete{"Is it complete?<br/>(.zmetadata exists)"}
    complete -- "yes" --> open["Open the store and<br/>index its dimensions"]
    complete -- "no, still being written" --> later["Leave it for the next scan"]
    list --> gone["Stores in the database that are<br/>no longer in the bucket are removed"]
    how -- "scan.sh -f store-URL" --> match{"Does the URL lie in the directory<br/>and match the filter?"}
    match -- "yes" --> complete
    match -- "no" --> ignore["Ignore it"]
```

- `scan.sh -d <dataset>` is the full scan: it lists the whole hierarchy, adds new
  stores and removes the ones that are gone.
- `scan.sh -f 'https://<endpoint>/radar/2024/05/28/3D_RADAR_COMPOSITE_202405280015.zarr#mode=zarr,s3'`
  adds one store without listing anything.
- `adagucserver --updatedb --tailpath 2024/05/28 --config <config>,<dataset>` lists
  and adds only one part of the hierarchy. It does not remove anything.
- A store that is still being written is not indexed: a new store is only opened
  once its `.zmetadata` exists, which nctozar and edrtozar write last. A later scan
  picks it up. Scanning while data arrives is therefore safe.
- If the bucket cannot be listed, the scan fails and the database is left as it is.
- Stores are taken to be immutable: a store that was indexed is not opened again.

### The cost of listing

S3 lists one folder level per request, up to 1000 entries each, so a full scan needs
at least one request per folder. A radar day folder holds 288 stores and a sounding
day folder up to 24 runs x 36 hours = 864, so each takes one request:

| Radar stores | Folders (YYYY/MM/DD) | Requests for a full scan |
| --- | --- | --- |
| 7 (now) | 4 | 4 |
| 1,000,000 (9.5 years) | about 3,600 | about 3,600 |

A folder per hour and minute, tried first, took about 1,090,000 requests for a
million stores. A full scan also checks every store against the database, so add new
stores with `scan.sh -f` as they arrive, or scan the current day with `--tailpath`,
and keep the full scan for an occasional clean-up.

## What this was checked with

With a locally built adaguc-server, against the NetCDF files:

- Radar, 7 timesteps: for all 7 timesteps at 3 heights the GetMap images are
  byte-identical (21 of 21) in a folder per minute, and 6 of 6 compared after the
  move to day folders. Each time the stores moved (flat, per minute, per day), a
  normal scan dropped the old entries and indexed the new ones by itself.
- Radar, flat layout earlier: a normal scan opened only stores that were new, and
  dropped a store that was deleted from the bucket.
- Soundings, with test files for two runs that overlap (run 10:00 with 10, 11 and 12;
  run 11:00 with 11 and 12), one store per run prefix:
  - GetCapabilities identical, with both runs in `reference_time`.
  - GetMap and 90-level GetFeatureInfo identical for every run and time, each
    returning the data of its own run.
  - EDR: the same instances per run, and identical position profiles (about 0.1 s
    each from S3).
- Listing: a bucket with 2300 non-matching stores, 40 empty folders and stores three
  levels deep took 47 requests and found the stores.

Not tried: a bucket with hundreds of thousands of real stores, and the retention
system of adaguc-server, which is switched off in the sounding dataset.

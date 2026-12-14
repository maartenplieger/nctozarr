# One Zarr store per timestep

[README](../README.md) · [Usage](usage.md) · [adaguc-server](adaguc-server.md)

Every NetCDF file becomes its own small Zarr store, in a folder per day (`YYYY/MM/DD/`).
adaguc-server indexes the stores in the bucket the way it indexes files in a
directory. Nothing that has been written is ever changed.

| Data | Files | Hierarchy by | Example store |
| --- | --- | --- | --- |
| 3D radar composite | one per 5 minutes | observation time | `radar/2024/05/28/3D_RADAR_COMPOSITE_202405280015.zarr` |
| UWCW DINI soundings | one per run and hour | model run | `arcusuwcw-soundings/2026/11/19/uwcw_..._nc_20261119T09_20261119T10.zarr` |

For the soundings the day folder follows the model run, not the valid time; the store
name holds both. The radar archive can grow to a million timesteps, which is why
stores are not appended to: see [per run](store-per-run.md) and
[per period](store-per-period.md).

```mermaid
flowchart LR
    files["NetCDF files<br/>one timestep per file"]
    nctozar["nctozar --period-prefix<br/>or --run-prefix"]
    subgraph bucket["S3 bucket"]
        day["2024/05/28/<br/>the stores of today, up to 288"]
        next["..._202405280015.zarr<br/>the newest file, a new store"]
    end
    adaguc["adaguc-server<br/>index in its database"]
    files --> nctozar
    nctozar -- "one new store per file" --> next
    bucket -- "scan, or be told the new store" --> adaguc
```

## Writing the stores

```bash
# Radar: by the time of each file
uv run nctozar /data/radar/2024/05/28 s3://radar --period-prefix '%Y/%m/%d'

# Soundings: by the model run of each file
uv run nctozar /data/soundings s3://arcusuwcw-soundings --run-prefix '%Y/%m/%d'
```

Each `name.nc` becomes `name.zarr`. Run it again whenever files have arrived: converted
files are skipped, and an interrupted conversion (no `.zmetadata`) is redone. Every
store keeps the packing of its own file, so `--unpack` is not needed. The soundings now
on the local S3 were downloaded into the same layout with
[`edrtozar --store-pattern`](edrtozar.md).

Removing old data is deleting a folder, such as
`aws s3 rm --recursive s3://radar/2024/05/27/`, then scanning the dataset. A model run
shares its day folder with other runs; remove it by name with `--exclude '*' --include
'*_nc_20261119T09_*'`.

## Reading them in adaguc-server

The trailing slash makes the `FilePath` a directory of stores, and the folders below it
are listed as well:

```xml
<FilePath filter="^3D_RADAR_COMPOSITE_[0-9]+\.zarr$">https://{ADAGUCENV_S3_ENDPOINT}/radar/#mode=zarr,s3</FilePath>
<FilePath filter="^uwcw_ha43_dini_5p5km_soundings_geoweb_nc_.*\.zarr$">https://{ADAGUCENV_S3_ENDPOINT}/arcusuwcw-soundings/#mode=zarr,s3</FilePath>
```

```mermaid
flowchart TD
    new["New store in the bucket"] --> how{"How does<br/>adaguc-server hear of it?"}
    how -- "scan.sh -d dataset" --> list["List the hierarchy, one request per folder"]
    list --> known{"Already in the database?"}
    known -- "yes" --> skip["Skip it"]
    known -- "no" --> complete{"Complete?<br/>(.zmetadata exists)"}
    complete -- "yes" --> open["Open and index its dimensions"]
    complete -- "no" --> later["Leave it for the next scan"]
    list --> gone["Stores no longer in the bucket are removed"]
    how -- "scan.sh -f store-URL" --> match{"URL in the directory<br/>and matching the filter?"}
    match -- "yes" --> complete
    match -- "no" --> ignore["Ignore it"]
```

- `scan.sh -d <dataset>`: full scan; adds new stores, removes gone ones.
- `scan.sh -f '<store URL>#mode=zarr,s3'`: adds one store without listing.
- `adagucserver --updatedb --tailpath 2024/05/28 --config <config>,<dataset>`: lists
  and adds one part of the hierarchy; removes nothing.
- A store still being written is not indexed until its `.zmetadata` exists, so
  scanning while data arrives is safe. Indexed stores are never opened again.
- If the bucket cannot be listed, the scan fails and the database is left as it is.

### The cost of listing

S3 lists one folder level per request, up to 1000 entries. A radar day folder holds
288 stores and a sounding day folder up to 864, so each takes one request:

| Radar stores | Folders | Requests for a full scan |
| --- | --- | --- |
| 7 (now) | 4 | 4 |
| 1,000,000 (9.5 years) | about 3,600 | about 3,600 |

A folder per hour and minute, tried first, took about 1,090,000 requests for a million
stores. Add new stores with `scan.sh -f` as they arrive, or scan the current day with
`--tailpath`, and keep the full scan for an occasional clean-up.

## What this was checked with

Locally built adaguc-server, against the NetCDF files:

- **Radar**, 7 timesteps: GetMap images byte-identical (21 of 21) in a folder per
  minute, 6 of 6 after the move to day folders. Each layout move was handled by a normal
  scan.
- **Soundings**, test files for two overlapping runs: identical GetCapabilities,
  GetMap, 90-level GetFeatureInfo and EDR position profiles, each run returning its
  own data.
- **Listing**: a bucket with 2300 non-matching stores, 40 empty folders and stores
  three levels deep took 47 requests.

Not tried: hundreds of thousands of real stores, and adaguc-server's retention system
(off in the sounding dataset).

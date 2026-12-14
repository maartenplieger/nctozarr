# One Zarr store per model run

> **Not used.** The soundings are stored one store per file, in a folder per model
> run: see [store-per-timestep.md](store-per-timestep.md). A store that grows is not
> noticed by a normal adaguc-server scan, and is briefly inconsistent while it grows;
> stores that are written once avoid both. This page describes the layout as it was
> tried.

Every model run gets its own Zarr store in the bucket. A store holds all timesteps of
that run along a `time` dimension. A new run never changes an existing store: it
becomes a new store next to the others.

For data without model runs, such as radar observations, see
[store-per-period.md](store-per-period.md).

```mermaid
flowchart LR
    files["NetCDF files<br/>one timestep per file"]
    nctozar["nctozar --run-store"]

    subgraph bucket["S3 bucket, one store per run"]
        runOld["soundings_20261119T03.zarr<br/>old run, removed by retention"]
        runDone["soundings_20261119T06.zarr<br/>complete run, never changes again"]
        runGrowing["soundings_20261119T09.zarr<br/>current run, grows per timestep"]
        runNext["soundings_20261119T12.zarr<br/>next run, created on its first timestep"]
    end

    subgraph readers["Readers"]
        adaguc["adaguc-server<br/>via netcdf-c"]
        python["xarray / zarr-python"]
    end

    files --> nctozar
    nctozar -- "append timestep" --> runGrowing
    nctozar -. "first timestep of a new run" .-> runNext
    bucket --> adaguc
    bucket --> python

    classDef notPresent stroke-dasharray: 5 5
    class runOld,runNext notPresent
```

The dashed stores are not in the bucket at this moment: the run that retention has
removed, and the run that has yet to start.

## Why per run

- A run maps onto what adaguc-server already expects of this dataset: one "file" per
  forecast reference time, each with its own time axis. The layer configuration for
  the NetCDF files fits a run store with only the path changed.
- Valid times of consecutive runs overlap. Keeping runs apart avoids a fifth
  dimension (reference time x time x level x y x x).
- Finished runs are immutable, so they can be cached and copied freely.
- Removing an old run is deleting one prefix. Nothing else has to be rewritten.

## What is in the bucket

```
s3://arcusuwcw-soundings/
├── uwcw_ha43_dini_5p5km_soundings_20261119T06.zarr/     one run
│   ├── .zgroup  .zattrs  .zmetadata
│   ├── forecast_reference_time/      2026-11-19T06:00, identifies the run
│   ├── time/                         one value per timestep, grows
│   ├── x/  y/  rotated_latitude_longitude/
│   ├── wind_at_ml/  temp_at_ml/  ...  level coordinates
│   ├── wind-speed-ml/                (time, level, y, x)
│   │   ├── .zarray  .zattrs
│   │   ├── 0.0.0.0 ... 0.0.9.11      chunks of timestep 0
│   │   └── 1.0.0.0 ... 1.0.9.11      chunks of timestep 1
│   └── air-temperature-ml/  ...
└── uwcw_ha43_dini_5p5km_soundings_20261119T09.zarr/     next run
```

The store name comes from the run's reference time through the `--run-store` pattern,
for example `uwcw_ha43_dini_5p5km_soundings_%Y%m%dT%H.zarr`.

Chunks are one timestep long (`1 x 90 x 60 x 60` for the soundings). Adding a
timestep therefore only adds objects; no existing chunk is rewritten.

## What happens when new data arrives

`nctozar --run-store PATTERN <directory> <bucket>` can be run again whenever files
have arrived. For every file it does this:

```mermaid
flowchart TD
    file["NetCDF file"] --> ref["Read forecast_reference_time<br/>gives the store name of its run"]
    ref --> exists{"Does the store<br/>of this run exist?"}
    exists -- "no, this is a new run" --> create["Create the store<br/>from this file"]
    exists -- "yes" --> present{"Is this timestep<br/>already in the store?"}
    present -- "yes" --> skip["Skip the file"]
    present -- "no" --> match{"Same variables,<br/>grid and levels?"}
    match -- "no" --> refuse["Refuse the file<br/>store stays as it was"]
    match -- "yes" --> append["Append along time:<br/>first the data chunks of the new timestep,<br/>then the time value,<br/>then .zmetadata"]
```

So over a morning the bucket develops like this:

| Arrives | Effect on the bucket |
| --- | --- |
| run 06, timestep 07:00 | `..._20261119T06.zarr` is created with 1 timestep |
| run 06, timestep 08:00 | `..._20261119T06.zarr` grows to 2 timesteps |
| ... | ... |
| run 09, timestep 10:00 | `..._20261119T09.zarr` is created; the 06 store is not touched |
| the same files again | nothing changes |

Details that matter when operating this:

- **A file belongs to a run** through its scalar variable with
  `standard_name = "forecast_reference_time"`. Files without it are refused in this mode.
- **Order.** Files given in one invocation are added in time order. A timestep that
  arrives after later ones is added at the end, so `time` is then not ascending.
- **Interrupted appends repair themselves.** The time value is written after the
  data. If the converter stops halfway, the next invocation removes the data rows
  that have no time value yet and adds the timestep again.
- **One writer per store.** There is no locking; do not run two converters on the
  same run at the same time.
- **Readers during an append.** For a few seconds the arrays of a store disagree on
  the length of `time`. Readers that use `.zmetadata` (xarray) keep seeing the
  previous, consistent state until the append is finished. netcdf-c reads the arrays
  directly and can see the intermediate state, so adaguc-server should scan a store
  after the converter has finished with it.

## Removing old runs

Not built into this project. Removing a run is deleting its prefix, for example
`aws s3 rm --recursive s3://arcusuwcw-soundings/uwcw_ha43_dini_5p5km_soundings_20261119T03.zarr/`.
An S3 lifecycle rule that expires objects by age also works, but it removes the
objects of a run one by one over the hours in which they were written, so a run is
incomplete for a while before it is gone.

## Still open for adaguc-server

- adaguc-server finds new files by scanning a directory. For stores in a bucket it
  needs an equivalent: listing the prefix, or being told about each store that was
  created, extended or removed.
- Reading a store that has grown was only checked with `ncdump` from the netcdf-c
  4.9.0 that adaguc-server builds, on a store with two timesteps. adaguc-server itself
  has not been tried on these stores, and neither has reading over S3. See [Store layout](../README.md#store-layout)
  for what netcdf-c needs.

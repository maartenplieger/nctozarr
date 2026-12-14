# One Zarr store per model run

[README](../README.md) · [Usage](usage.md)

> **Not used.** The soundings are stored one store per file, in a folder per model run
> ([store-per-timestep.md](store-per-timestep.md)): a store that grows is not noticed
> by a normal adaguc-server scan and is briefly inconsistent while it grows. This page
> describes the layout as it was tried. For data without runs see
> [store-per-period.md](store-per-period.md); the mechanics are the same.

Every model run gets its own store, with all its timesteps along a `time` dimension.
A new run never changes an existing store.

```
s3://arcusuwcw-soundings/
├── uwcw_ha43_dini_5p5km_soundings_20261119T06.zarr/     one run
│   ├── .zgroup  .zattrs  .zmetadata
│   ├── forecast_reference_time/      identifies the run
│   ├── time/                         one value per timestep, grows
│   └── wind-speed-ml/                (time, level, y, x), one chunk per timestep
└── uwcw_ha43_dini_5p5km_soundings_20261119T09.zarr/     next run
```

The name comes from the run's reference time through `--run-store`, for example
`uwcw_ha43_dini_5p5km_soundings_%Y%m%dT%H.zarr`. A run maps onto what adaguc-server
expects (one "file" per reference time), overlapping valid times of consecutive runs
need no extra dimension, finished runs are immutable, and removing a run is deleting
one prefix.

## When new data arrives

`nctozar --run-store PATTERN <directory> <bucket>` can be run whenever files arrive:

```mermaid
flowchart TD
    file["NetCDF file"] --> ref["Read forecast_reference_time<br/>gives the store name"]
    ref --> exists{"Store of this run exists?"}
    exists -- "no" --> create["Create it from this file"]
    exists -- "yes" --> present{"Timestep already in it?"}
    present -- "yes" --> skip["Skip the file"]
    present -- "no" --> match{"Same variables, grid, levels?"}
    match -- "no" --> refuse["Refuse the file"]
    match -- "yes" --> append["Append: data chunks, then the time value, then .zmetadata"]
```

- A file belongs to a run through its `forecast_reference_time` variable; files
  without it are refused.
- Files are added in time order; a late timestep goes at the end, so `time` is then
  not ascending.
- Interrupted appends repair themselves: the next run removes data rows that have no
  time value yet and adds the timestep again.
- One writer per store; there is no locking.
- During an append the arrays briefly disagree on the length of `time`. xarray, which
  uses `.zmetadata`, keeps seeing the previous state; netcdf-c reads the arrays
  directly and can see the intermediate one.

Removing a run is deleting its prefix. An S3 lifecycle rule also works, but leaves a
run incomplete for a while before it is gone.

## Still open for adaguc-server

- It finds new files by scanning a directory; for stores that grow it needs to be told
  about each one that was created, extended or removed.
- Reading a grown store was only checked with `ncdump` (netcdf-c 4.9.0) on a store of
  two timesteps; adaguc-server itself and S3 have not been tried.

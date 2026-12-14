# One Zarr store per period

[README](../README.md) · [Usage](usage.md)

> **Not used.** The 3D radar composite is stored one store per timestep
> ([store-per-timestep.md](store-per-timestep.md)): its archive can grow to a million
> timesteps, and separate stores never have to be changed. For model data see
> [store-per-run.md](store-per-run.md); the mechanics are the same, only the grouping
> differs.

Observations such as 5-minute radar have no model run, so they are grouped by time:
every period (here a day) gets its own store with all its observation times along a
`time` dimension. When a new period starts, a new store starts.

```
s3://radar/
├── radar_20261118.zarr/              one day
│   ├── .zgroup  .zattrs  .zmetadata
│   ├── time/                         one value per observation, grows to 288
│   └── reflectivity/                 (time, z, y, x), 65 objects per timestep
└── radar_20261119.zarr/              the next day
```

The name comes from the observation time through `--period-store`, which also sets the
period: `radar_%Y%m%dT%H.zarr` is an hour (12 steps at 5 minutes), `radar_%Y%m%d.zarr` a
day (288), `radar_%Y%m.zarr` a month (about 8640). Times are taken as stored, UTC here.

`nctozar --period-store PATTERN --unpack <directory> <bucket>` can be run every 5
minutes. Each file is read for its time, then the store of its period is created, or
the file is skipped (time already present), refused (different variables, grid or
levels) or appended, as in [store-per-run.md](store-per-run.md). Around midnight the
first file of the 20th creates `radar_20261120.zarr` and leaves the store of the 19th
alone; a late observation of the 19th is added at its end.

## Packed data needs `--unpack`

A store has one `scale_factor` and `add_offset` per variable. The radar files are each
packed with their own `scale_factor` (it follows the strongest echo), so their packed
values cannot be put side by side. `nctozar` therefore refuses a file whose attributes
differ from the store, and `--unpack` stores 32-bit physical values instead, about 1.7
times larger than packed. Data packed the same everywhere, such as the soundings
(`scale_factor` 0.1), does not need it.

## How this differs from model runs

- A period never closes by itself; it is complete only by the clock.
- A time already stored is not replaced; `--overwrite` rebuilds the stores of the given
  files' periods from those files only.
- netcdf-c cannot open a chunk larger than its array, so the time axis is one small
  object per timestep: reading a day takes 288 requests. The cost in adaguc-server over
  S3 was not measured.
- Interrupted appends, one writer per store, and readers that bypass `.zmetadata`: as
  for runs.

## What this was checked with

Seven consecutive 3D radar files (5-minute steps, 64 levels, 765 x 700) written with
`--unpack` to a day store on the local S3: decoded values equal the sources to within
0.000002 dBZ, and adaguc-server returned byte-identical GetMap images and the same
GetFeatureInfo as from NetCDF ([adaguc-server.md](adaguc-server.md)). Compare decoded
values when checking a store: an earlier check on packed values missed the differing
`scale_factor`. Only flat NetCDF input is supported; HDF5 radar files with groups
(`RAD_NL25_*.h5`) are refused.

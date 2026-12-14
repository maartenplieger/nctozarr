# One Zarr store per period, for data without model runs

Observations such as 5-minute radar data have no model run to group by. They are
grouped by time instead: every period (here a day) gets its own Zarr store, holding
all observation times of that period along a `time` dimension. When a new period
starts, a new store starts next to the others.

> **Not used.** The 3D radar composite is stored one store per timestep instead,
> see [store-per-timestep.md](store-per-timestep.md): its archive can grow to a
> million timesteps, and separate stores never have to be changed once written. The
> stores described below have been removed from the local S3.

For model data see [store-per-run.md](store-per-run.md); the mechanics are the same,
only the grouping differs.

```mermaid
flowchart LR
    files["NetCDF files<br/>one observation time per file<br/>a new file every 5 minutes"]
    nctozar["nctozar --period-store"]

    subgraph bucket["S3 bucket, one store per day"]
        dayOld["radar_20261117.zarr<br/>old day, removed by retention"]
        dayDone["radar_20261118.zarr<br/>yesterday, 288 timesteps"]
        dayGrowing["radar_20261119.zarr<br/>today, grows every 5 minutes"]
        dayNext["radar_20261120.zarr<br/>tomorrow, created by its first file"]
    end

    subgraph readers["Readers"]
        adaguc["adaguc-server<br/>via netcdf-c"]
        python["xarray / zarr-python"]
    end

    files --> nctozar
    nctozar -- "append timestep" --> dayGrowing
    nctozar -. "first file after midnight" .-> dayNext
    bucket --> adaguc
    bucket --> python

    classDef notPresent stroke-dasharray: 5 5
    class dayOld,dayNext notPresent
```

The dashed stores are not in the bucket at this moment: the day that retention has
removed, and the day that has yet to start.

## What is in the bucket

```
s3://radar/
├── radar_20261118.zarr/              one day
│   ├── .zgroup  .zattrs  .zmetadata
│   ├── time/                         one value per observation, grows to 288
│   ├── x/  y/  z/  projection/
│   └── reflectivity/                 (time, z, y, x)
│       ├── .zarray  .zattrs
│       ├── 0.0.0.0 ... 0.63.0.0      chunks of 00:00
│       ├── 1.0.0.0 ... 1.63.0.0      chunks of 00:05
│       └── ...
└── radar_20261119.zarr/              the next day
```

The store name comes from the time of the observation through the `--period-store`
pattern. The pattern also sets the length of the period:

| Pattern | Period | Timesteps per store at 5 minutes |
| --- | --- | --- |
| `radar_%Y%m%dT%H.zarr` | hour | 12 |
| `radar_%Y%m%d.zarr` | day | 288 |
| `radar_%Y%m.zarr` | month | about 8640 |

Times are taken as stored in the file, which is UTC for the data this was made for.

## What happens when new data arrives

`nctozar --period-store PATTERN --unpack <directory> <bucket>` can be run again
whenever files have arrived, for instance every 5 minutes. For every file it does this:

```mermaid
flowchart TD
    file["NetCDF file"] --> when["Read its time<br/>gives the store name of its period"]
    when --> exists{"Does the store<br/>of this period exist?"}
    exists -- "no, a new period has started" --> create["Create the store<br/>from this file"]
    exists -- "yes" --> present{"Is this time<br/>already in the store?"}
    present -- "yes" --> skip["Skip the file"]
    present -- "no" --> match{"Same variables,<br/>grid and levels?"}
    match -- "no" --> refuse["Refuse the file<br/>store stays as it was"]
    match -- "yes" --> append["Append along time:<br/>first the data chunks of the new timestep,<br/>then the time value,<br/>then .zmetadata"]
```

Around midnight the bucket develops like this:

| Arrives | Effect on the bucket |
| --- | --- |
| observation of 19 Nov 23:50 | `radar_20261119.zarr` grows to 287 timesteps |
| observation of 19 Nov 23:55 | `radar_20261119.zarr` grows to 288 timesteps |
| observation of 20 Nov 00:00 | `radar_20261120.zarr` is created; the store of the 19th is not touched |
| observation of 19 Nov 23:45, late | added at the end of `radar_20261119.zarr` |
| the same files again | nothing changes |

## Packed data needs `--unpack`

A store has one `scale_factor` and `add_offset` per variable, for all timesteps. The
3D radar composite files are each packed with their own `scale_factor` (it follows
the strongest echo in that file), so their packed values cannot be put side by side:
every timestep after the first would be read with the wrong scale.

`nctozar` therefore refuses to add a file whose attributes differ from the store, and
`--unpack` stores the physical values as 32-bit floats instead, without
`scale_factor` and `add_offset`. Missing values become the NetCDF default fill value
for floats. This costs space: the radar store is about 1.7 times as large as with
the packed values.

Data that is packed the same in every file, such as the UWCW soundings
(`scale_factor` 0.1 everywhere), does not need it.

## How this differs from model runs

- **A period never closes by itself.** A run is complete when its last timestep is
  in; a day is only complete by the clock. A late observation is still added to the
  store of its own day, at the end, so `time` is then not in ascending order.
- **A time that is already stored is not replaced.** If a corrected file for the same
  time is delivered, it is skipped. `--overwrite` deletes the stores of the periods
  the given files belong to and rebuilds them from those files only.
- **The period is a choice.** A shorter period means more, smaller stores for readers
  to discover; a longer one means fewer stores with a longer time axis. netcdf-c
  cannot open a store in which a chunk is larger than its array, so the time axis is
  stored as one small object per timestep: reading the time axis of a full day store
  takes 288 requests. How much that costs adaguc-server over S3 has not been measured.

The rest is as for model runs: interrupted appends repair themselves on the next
invocation, there must be one writer per store at a time, readers that bypass
`.zmetadata` can briefly see a store while it is being extended, and old periods are
removed by deleting their prefix.

## What this was checked with

Seven consecutive files of the 3D radar composite (`3D_RADAR_COMPOSITE_*.nc`, 5-minute
steps, 64 levels on a 765 x 700 grid) were written with `--unpack` to a per-day store
on the local S3.

- Decoded, all seven timesteps equal the source files to within 0.000002 dBZ.
- adaguc-server, reading the store over S3, returns byte-identical GetMap images and
  the same GetFeatureInfo values as it does from the NetCDF files, for the times and
  heights that were compared. See [adaguc-server.md](adaguc-server.md) for the set-up.

Each timestep adds about 8 MB in 65 objects, which comes to roughly 2.4 GB and 18,700
objects for a full day.

An earlier version of this check compared the packed values only, and so missed that
the files are packed differently; it was the comparison in adaguc-server that showed
it. Compare decoded values when checking a store.

Only flat NetCDF files are supported as input. KNMI HDF5 radar files such as
`RAD_NL25_*.h5` store their data in groups and are refused.

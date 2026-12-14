# Download a model run from EDR

[README](../README.md) · [Usage](usage.md)

`edrtozar` fetches one model run from an
[OGC API - Environmental Data Retrieval](https://ogcapi.ogc.org/edr/) instance, with
cube queries on the native grid, and writes it to Zarr.

EDR does not say how data is laid out in a file, so the stores mirror a `--template`
NetCDF file of the same model: variable and dimension names, packing, chunking and
attributes come from the template; values, grid coordinates, times and levels come
from EDR. The result can be served the same way as the template.

```bash
uv run edrtozar \
  'https://<edr-server>/edr/collections/<collection>/instances/<run>' \
  out/soundings \
  --template data/soundings_20250902T10.nc \
  --parameters <parameter> \
  --timesteps 2 \
  --store-pattern '{run:%Y/%m/%d}/soundings_{run:%Y%m%dT%H}_{time:%Y%m%dT%H}.zarr'
```

With `--store-pattern` it writes one store per timestep, the layout of
`nctozar --run-prefix` ([store-per-timestep.md](store-per-timestep.md)). The pattern is
a Python format string with the datetimes `run` and `time` (valid time). Without it,
`DEST` is one store holding the whole run along a time dimension.

## Be gentle with the service

Without `--parameters` and `--timesteps` it downloads the whole run: 5 parameters x 36
timesteps x 90 levels is 2160 requests of about 30 MB of JSON, two to three hours. EDR
is meant for subsets, so ask the operator before downloading full runs. Narrow down
with `--parameters`, `--levels` and `--timesteps`, and keep `--workers` low.

An interrupted download continues when the same command is run again: with
`--store-pattern` from the first incomplete store, otherwise from
`<store>.progress.json`. `--compression` and `--zarr-format` are as for `nctozar`;
`edrtozar --help` lists the rest.

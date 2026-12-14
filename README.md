# nctozar

Converts NetCDF files to Zarr stores (v2 or v3), on local disk or on S3.

Every variable keeps its values, dimensions, attributes, packing, chunking and
compression, so a store holds the same data as the file it was made from and the CF
conventions carry over unchanged. The stores are read by xarray and zarr-python, and
by default also by netcdf-c and [adaguc-server](https://github.com/KNMI/adaguc-server).

| Tool | From | To |
| --- | --- | --- |
| `nctozar` | NetCDF files | Zarr stores |
| `scripts/zarrtonc.py` | Zarr stores | NetCDF files |
| `edrtozar` | a model run from an OGC EDR service | Zarr stores |

## Install

Needs Python 3.11 or newer.

```bash
uv sync                      # or: pip install .
uv run nctozar --help
```

## Quick start

```bash
uv run nctozar data/forecast.nc out/                  # writes out/forecast.zarr
uv run nctozar data/ out/                             # every .nc file in a directory
uv run nctozar data/ s3://my-bucket/zarr --create-bucket
```

Run it again when new files have arrived: stores that already exist are skipped.

From Python or a notebook:

```python
import nctozar, xarray as xr

nctozar.convert("data/forecast.nc", "out/")
ds = xr.open_zarr("out/forecast.zarr")
```

## Documentation

| Page | About |
| --- | --- |
| [Notebook tutorial](notebooks/netcdftozarr-tutorial.ipynb) | Step by step in Jupyter: convert, look inside a store, read it, organise stores. Runs on generated data |
| [Usage](docs/usage.md) | Use from Python or a notebook, what is converted, all options, organising stores, reading them, S3, back to NetCDF |
| [Store format](docs/store-format.md) | How the stores are written: compression, Zarr v3, and the choices that keep netcdf-c working |
| [NetCDF, Zarr v2 and Zarr v3](docs/zarr-and-netcdf.md) | What the three formats have in common and where they differ |
| [Download from EDR](docs/edrtozar.md) | `edrtozar`: one model run from an OGC EDR service to Zarr |
| [Serving with adaguc-server](docs/adaguc-server.md) | Reading the stores from disk or S3 |
| [One store per timestep](docs/store-per-timestep.md) | The layout in use for radar and soundings |
| [Per run](docs/store-per-run.md), [per period](docs/store-per-period.md) | Growing stores, tried and not used |

## Tests

```bash
uv run pytest
```

## License

[Apache License 2.0](LICENSE).

## Acknowledgement

<a href="https://cloudnes.org"><img src="docs/images/cloud-nes-logo.png" alt="CLOUD-NES" width="320"></a>

This work is done for [CLOUD-NES](https://cloudnes.org), a project funded by NWO
through the Thematic Digital Competence Centre for the Natural & Engineering Sciences
(TDCC NES). CLOUD-NES helps researchers publish, access and process research data more
efficiently with cloud-native methods; the workshop at KNMI that uses this repository
is part of its training.

The CLOUD-NES logo belongs to the CLOUD-NES project and is not covered by the license
of this repository.

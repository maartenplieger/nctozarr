import json
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import netCDF4
import numpy as np
import pytest
import xarray as xr
from helpers import completed, make_incomplete

from nctozar import edr
from nctozar.convert import ArraySpec, ConversionError

INSTANCE = "https://edr.test/edr/collections/model.ml/instances/202611190600"
NX, NY = 6, 4
LEVELS = [1.0, 2.0, 3.0, 4.0, 5.0]
X = -1.0 + 0.5 * np.arange(NX)
Y = 10.0 + 0.5 * np.arange(NY)
PARAMETERS = {"wind_speed_ml": 0.0, "air_temperature_ml": 1000.0}


def expected(parameter: str, hour: int, level: float) -> np.ndarray:
    """Physical values on the (y ascending, x) grid; one cell is missing."""
    yy, xx = np.meshgrid(np.arange(NY), np.arange(NX), indexing="ij")
    values = (PARAMETERS[parameter] + hour * 100 + level * 10 + yy + xx / 10).round(1)
    values[1, 2] = np.nan
    return values


class FakeEdr:
    """Stands in for `edr.get_json`, answering like the adaguc EDR service."""

    def __init__(self):
        self.cube_requests: list[dict[str, str]] = []
        self.fail_on_request: int | None = None

    def __call__(self, url: str):
        parsed = urllib.parse.urlparse(url)
        if not parsed.path.endswith("/cube"):
            return self.instance()
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        self.cube_requests.append(query)
        if self.fail_on_request == len(self.cube_requests):
            raise ConnectionError("simulated outage")
        return self.cube(query)

    def instance(self):
        return {
            "id": "202611190600",
            "extent": {
                "temporal": {"values": ["R3/2026-11-19T07:00:00Z/PT1H"]},
                "vertical": {"values": [str(int(v)) for v in LEVELS]},
            },
            "parameter_names": {name: {} for name in PARAMETERS},
            "data_queries": {
                "cube": {
                    "link": {
                        "variables": {
                            "crs_details": [
                                {"crs": "EPSG:4326"},
                                {
                                    "crs": "native",
                                    "bbox": [X[0] - 0.25, Y[0] - 0.25, X[-1] + 0.25, Y[-1] + 0.25],
                                    "cellsize": [0.5, 0.5],
                                    "size": [NX, NY],
                                },
                            ]
                        }
                    }
                }
            },
        }

    def cube(self, query):
        assert query["crs"] == "native"
        parameter = query["parameter-name"]
        hour = datetime.fromisoformat(query["datetime"].replace("Z", "+00:00")).hour
        levels = [float(v) for v in query["z"].split(",")]
        # Like the real service: y runs north to south and missing values are nulls.
        cube = np.stack([expected(parameter, hour, level)[::-1] for level in levels])[np.newaxis]
        values = [None if np.isnan(v) else float(v) for v in cube.ravel()]
        return {
            "type": "Coverage",
            "domain": {
                "axes": {
                    "x": {"values": X.tolist()},
                    "y": {"values": Y[::-1].tolist()},
                    "z": {"values": levels},
                    "t": {"values": [query["datetime"]]},
                }
            },
            "ranges": {
                parameter: {"axisNames": ["t", "z", "y", "x"], "shape": list(cube.shape), "values": values}
            },
        }


@pytest.fixture
def service(monkeypatch) -> FakeEdr:
    fake = FakeEdr()
    monkeypatch.setattr(edr, "get_json", fake)
    return fake


@pytest.fixture
def template(tmp_path: Path) -> str:
    """A file shaped like the soundings files: hyphenated names, one level dimension per variable."""
    path = tmp_path / "template.nc"
    with netCDF4.Dataset(path, "w") as nc:
        nc.title = "template"
        for name, size in (("time", 1), ("y", 9), ("x", 9), ("wind_at_ml", 7), ("temp_at_ml", 7)):
            nc.createDimension(name, size)
        for name, level_dim in (("wind-speed-ml", "wind_at_ml"), ("air-temperature-ml", "temp_at_ml")):
            var = nc.createVariable(
                name, "i2", ("time", level_dim, "y", "x"), fill_value=-9999, zlib=True, chunksizes=(1, 7, 3, 3)
            )
            var.scale_factor = 0.1
            var.grid_mapping = "projection"
            nc.createVariable(level_dim, "f8", (level_dim,)).long_name = "Model level"
        nc.createVariable("x", "f8", ("x",)).units = "degrees"
        nc.createVariable("y", "f8", ("y",)).units = "degrees"
        nc.createVariable("time", "f8", ("time",)).units = "seconds since 1970-01-01"
        reference_time = nc.createVariable("forecast_reference_time", "i8")
        reference_time.standard_name = "forecast_reference_time"
        reference_time.units = "seconds since 1970-01-01"
        projection = nc.createVariable("projection", "i8")
        projection.grid_mapping_name = "rotated_latitude_longitude"
        projection[...] = 0
    return str(path)


def _check_store(store: str, levels=LEVELS):
    ds = xr.open_zarr(store, consolidated=True, chunks=None)
    np.testing.assert_allclose(ds.x, X)
    np.testing.assert_allclose(ds.y, Y)
    assert list(ds.time.values) == [np.datetime64(f"2026-11-19T{h:02d}:00:00") for h in (7, 8, 9)]
    assert ds.forecast_reference_time.values[0] == np.datetime64("2026-11-19T06:00:00")
    for parameter, name, level_dim in (
        ("wind_speed_ml", "wind-speed-ml", "wind_at_ml"),
        ("air_temperature_ml", "air-temperature-ml", "temp_at_ml"),
    ):
        assert ds[name].dims == ("time", level_dim, "y", "x")
        assert list(ds[level_dim].values) == levels
        want = np.stack([[expected(parameter, hour, level) for level in levels] for hour in (7, 8, 9)])
        np.testing.assert_allclose(ds[name].values, want, atol=1e-9)

    raw = xr.open_zarr(store, decode_cf=False, consolidated=True, chunks=None)
    packed = raw["wind-speed-ml"]
    assert packed.dtype == "int16" and packed.attrs["scale_factor"] == 0.1 and packed.attrs["_FillValue"] == -9999
    assert packed.values[0, 0, 1, 2] == -9999
    assert packed.encoding["chunks"] == (1, len(levels), 3, 3)
    assert raw["projection"].attrs["grid_mapping_name"] == "rotated_latitude_longitude"
    assert raw.attrs["title"] == "template" and raw.attrs["edr_instance"] == INSTANCE


@pytest.fixture(params=[2, 3])
def zarr_format(request) -> int:
    return request.param


def test_run_is_downloaded_into_one_store(service: FakeEdr, template: str, tmp_path: Path, zarr_format: int):
    store = str(tmp_path / "run.zarr")
    assert edr.download(INSTANCE, store, template, levels_per_request=2, workers=2, zarr_format=zarr_format)

    _check_store(store)
    assert completed(tmp_path / "run.zarr") == zarr_format
    # 2 parameters x 3 timesteps x 3 batches of levels, each fetched once.
    assert len(service.cube_requests) == 18
    assert sorted({r["z"] for r in service.cube_requests}) == ["1,2", "3,4", "5"]
    assert not (tmp_path / "run.zarr.progress.json").exists()

    # A finished store is left alone, and one in the other format is not taken for it.
    assert not edr.download(INSTANCE, store, template, zarr_format=zarr_format)
    with pytest.raises(ConversionError, match=f"Zarr v{zarr_format} store, not v{5 - zarr_format}"):
        edr.download(INSTANCE, store, template, zarr_format=5 - zarr_format)
    assert len(service.cube_requests) == 18


def test_interrupted_download_resumes(service: FakeEdr, template: str, tmp_path: Path, zarr_format: int):
    store = str(tmp_path / "run.zarr")
    progress = tmp_path / "run.zarr.progress.json"
    service.fail_on_request = 9  # during the third of six (timestep, parameter) pairs
    with pytest.raises(ConnectionError):
        edr.download(INSTANCE, store, template, levels_per_request=2, workers=1, zarr_format=zarr_format)
    assert progress.exists()
    assert completed(tmp_path / "run.zarr") is None

    # What is there cannot be continued in the other format.
    with pytest.raises(ConversionError, match="different selection"):
        edr.download(INSTANCE, store, template, levels_per_request=2, workers=1, zarr_format=5 - zarr_format)

    service.fail_on_request = None
    service.cube_requests.clear()
    assert edr.download(INSTANCE, store, template, levels_per_request=2, workers=1, zarr_format=zarr_format)
    _check_store(store)
    assert completed(tmp_path / "run.zarr") == zarr_format
    # Four pairs were left (12 requests), plus the one request that establishes the grid.
    assert len(service.cube_requests) == 13

    with pytest.raises(ConversionError, match="different selection"):
        make_incomplete(tmp_path / "run.zarr")
        progress.write_text('{"selection": {}, "done": []}')
        edr.download(INSTANCE, store, template, zarr_format=zarr_format)


def test_download_from_before_the_format_option_resumes_as_zarr_v2(service: FakeEdr, template: str, tmp_path: Path):
    store = str(tmp_path / "run.zarr")
    progress = tmp_path / "run.zarr.progress.json"
    service.fail_on_request = 9
    with pytest.raises(ConnectionError):
        edr.download(INSTANCE, store, template, levels_per_request=2, workers=1)
    # Progress as it was recorded before the format could be chosen.
    state = json.loads(progress.read_text())
    del state["selection"]["zarr_format"]
    progress.write_text(json.dumps(state))

    service.fail_on_request = None
    with pytest.raises(ConversionError, match="different selection"):
        edr.download(INSTANCE, store, template, levels_per_request=2, workers=1, zarr_format=3)
    assert edr.download(INSTANCE, store, template, levels_per_request=2, workers=1)
    _check_store(store)
    assert completed(tmp_path / "run.zarr") == 2


def test_selection_of_levels_parameters_and_timesteps(service: FakeEdr, template: str, tmp_path: Path):
    store = str(tmp_path / "subset.zarr")
    edr.download(INSTANCE, store, template, parameters=["wind_speed_ml"], levels=[2.0, 4.0], timesteps=2)

    ds = xr.open_zarr(store, consolidated=True, chunks=None)
    assert "air-temperature-ml" not in ds and "temp_at_ml" not in ds.variables
    assert ds["wind-speed-ml"].shape == (2, 2, NY, NX)
    assert list(ds.wind_at_ml.values) == [2.0, 4.0]

    with pytest.raises(ConversionError, match="unknown level"):
        edr.download(INSTANCE, str(tmp_path / "bad.zarr"), template, levels=[99.0])


def test_expand_times():
    utc = timezone.utc
    assert edr.expand_times(["R3/2026-11-19T23:00:00Z/PT30M", "2026-11-21T00:00:00Z"]) == [
        datetime(2026, 11, 19, 23, 0, tzinfo=utc),
        datetime(2026, 11, 19, 23, 30, tzinfo=utc),
        datetime(2026, 11, 20, 0, 0, tzinfo=utc),
        datetime(2026, 11, 21, 0, 0, tzinfo=utc),
    ]
    with pytest.raises(ConversionError):
        edr.expand_times(["R3/2026-11-19T23:00:00Z/P1M"])


def test_pack_rejects_values_that_do_not_fit_the_packing():
    spec = ArraySpec("v", np.dtype("<i2"), (2,), ["x"], (2,), {"scale_factor": 0.1}, fill_value=np.int16(-9999))
    np.testing.assert_array_equal(edr.pack(np.array([1.2, np.nan]), spec), [12, -9999])
    with pytest.raises(ConversionError, match="scale_factor"):
        edr.pack(np.array([1.23]), spec)
    with pytest.raises(ConversionError, match="do not fit in"):
        edr.pack(np.array([5000.0]), spec)


PATTERN = "{run:%Y/%m/%d/%H/%M}/model_{run:%Y%m%dT%H}_{time:%Y%m%dT%H}.zarr"


def test_one_store_per_timestep(service: FakeEdr, template: str, tmp_path: Path, zarr_format: int):
    out = tmp_path / "bucket"
    per_timestep = (INSTANCE, str(out), template, PATTERN)
    assert edr.download_per_timestep(*per_timestep, levels_per_request=2, zarr_format=zarr_format) == 3

    stores = sorted(str(p.relative_to(out)) for p in out.glob("2026/11/19/06/00/*.zarr"))
    assert stores == [f"2026/11/19/06/00/model_20261119T06_20261119T{h:02d}.zarr" for h in (7, 8, 9)]
    for hour, store in zip((7, 8, 9), stores):
        assert completed(out / store) == zarr_format
        ds = xr.open_zarr(out / store, consolidated=True, chunks=None)
        assert list(ds.time.values) == [np.datetime64(f"2026-11-19T{hour:02d}:00:00")]
        assert ds.forecast_reference_time.values[0] == np.datetime64("2026-11-19T06:00:00")
        for parameter, name in (("wind_speed_ml", "wind-speed-ml"), ("air_temperature_ml", "air-temperature-ml")):
            want = np.stack([expected(parameter, hour, level) for level in LEVELS])
            np.testing.assert_allclose(ds[name].values[0], want, atol=1e-9)
        raw = xr.open_zarr(out / store, decode_cf=False, consolidated=True, chunks=None)
        assert raw["wind-speed-ml"].dtype == "int16" and raw["wind-speed-ml"].encoding["chunks"] == (1, 5, 3, 3)
    # 2 parameters x 3 batches of levels per store, nothing fetched twice
    assert len(service.cube_requests) == 3 * 2 * 3


def test_per_timestep_download_resumes_by_store(service: FakeEdr, template: str, tmp_path: Path, zarr_format: int):
    out = tmp_path / "bucket"
    options = {"levels_per_request": 2, "workers": 1, "zarr_format": zarr_format}
    service.fail_on_request = 9  # in the second store, after its first parameter
    with pytest.raises(ConnectionError):
        edr.download_per_timestep(INSTANCE, str(out), template, PATTERN, **options)
    complete = [p.name for p in sorted(out.glob("**/*.zarr")) if completed(p) == zarr_format]
    assert complete == ["model_20261119T06_20261119T07.zarr"]

    service.fail_on_request = None
    service.cube_requests.clear()
    assert edr.download_per_timestep(INSTANCE, str(out), template, PATTERN, **options) == 2
    # Only the two stores that were not complete were fetched
    assert len(service.cube_requests) == 2 * 2 * 3
    assert edr.download_per_timestep(INSTANCE, str(out), template, PATTERN, zarr_format=zarr_format) == 0
    assert len(list(out.glob("**/*.zarr"))) == 3


def test_compression_option_replaces_that_of_the_template(service: FakeEdr, template: str, tmp_path: Path):
    out = tmp_path / "bucket"
    assert edr.download_per_timestep(INSTANCE, str(out), template, PATTERN, timesteps=1, compression="zstd") == 1

    store = next(out.glob("**/*.zarr"))
    array = json.loads((store / "wind-speed-ml" / ".zarray").read_text())
    assert array["compressor"] == {"id": "zstd", "level": 3}
    assert array["filters"] == [{"id": "shuffle", "elementsize": 2}]
    ds = xr.open_zarr(store, consolidated=True, chunks=None)
    want = np.stack([expected("wind_speed_ml", 7, level) for level in LEVELS])
    np.testing.assert_allclose(ds["wind-speed-ml"].values[0], want, atol=1e-9)

    assert edr.download(INSTANCE, str(tmp_path / "plain.zarr"), template, timesteps=1, compression="none")
    array = json.loads((tmp_path / "plain.zarr" / "wind-speed-ml" / ".zarray").read_text())
    assert array["compressor"] is None and array["filters"] is None

    with pytest.raises(ValueError, match="compression"):
        edr.download(INSTANCE, str(tmp_path / "bad.zarr"), template, compression="lz4")


def test_store_pattern_must_separate_timesteps(service: FakeEdr, template: str, tmp_path: Path):
    with pytest.raises(ConversionError, match="must contain"):
        edr.download_per_timestep(INSTANCE, str(tmp_path), template, "{run:%Y%m%d}.zarr")
    with pytest.raises(ConversionError, match="same store"):
        edr.download_per_timestep(INSTANCE, str(tmp_path), template, "x_{time:%Y%m%d}.zarr")

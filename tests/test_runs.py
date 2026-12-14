"""Grouped stores: files holding one timestep each are appended to the store of their run or period."""

import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import netCDF4
import numpy as np
import pytest
import xarray as xr
import zarr
from helpers import completed, texts

from nctozar.cli import main
from nctozar.convert import ConversionError, append_file

PATTERN = "soundings_%Y%m%dT%H.zarr"


def _seconds(day: int, hour: int) -> int:
    return int(datetime(2026, 11, day, hour, tzinfo=timezone.utc).timestamp())


def _values(run_hour: int, hour: int) -> np.ndarray:
    return (np.arange(2 * 3 * 4).reshape(1, 2, 3, 4) + 100 * hour + 1000 * run_hour).astype("i2")


def write_step(
    directory: Path, run_hour: int, hour: int, *, x_origin: float = 0.0, reference_time: bool = True, model: str = "harmonie"
) -> Path:
    """A file like the soundings files: one timestep of one run."""
    path = directory / f"soundings_202611{19:02d}T{run_hour:02d}_202611{19:02d}T{hour:02d}.nc"
    with netCDF4.Dataset(path, "w") as nc:
        for name, size in (("time", 1), ("level", 2), ("y", 3), ("x", 4)):
            nc.createDimension(name, size)
        data = nc.createVariable(
            "wind-speed-ml", "i2", ("time", "level", "y", "x"), fill_value=-9999, zlib=True, chunksizes=(1, 2, 3, 2)
        )
        data.set_auto_maskandscale(False)
        data.scale_factor = 0.1
        data[:] = _values(run_hour, hour)
        x = nc.createVariable("x", "f8", ("x",))
        x[:] = x_origin + np.arange(4.0)
        time = nc.createVariable("time", "f8", ("time",))
        time.units = "seconds since 1970-01-01"
        time[:] = [_seconds(19, hour)]
        # Text that is the same in every file of a run: a char scalar and a string.
        nc.createVariable("crs", "S1").grid_mapping_name = "latitude_longitude"
        nc.createVariable("model", str, ("x",))[:] = np.array([model, "", "ä", "x"], dtype=object)
        if reference_time:
            ref = nc.createVariable("forecast_reference_time", "i8")
            ref.standard_name = "forecast_reference_time"
            ref.units = "seconds since 1970-01-01"
            ref[...] = _seconds(19, run_hour)
    return path


def _hours(store: Path) -> list[int]:
    ds = xr.open_zarr(store, consolidated=True, chunks=None)
    return [int(t.astype("datetime64[h]").astype(int) % 24) for t in ds.time.values]


def _check_run(store: Path, run_hour: int, hours: list[int]):
    assert _hours(store) == hours
    raw = xr.open_zarr(store, decode_cf=False, consolidated=True, chunks=None)
    want = np.concatenate([_values(run_hour, hour) for hour in hours])
    np.testing.assert_array_equal(raw["wind-speed-ml"].values, want)
    assert raw["forecast_reference_time"].values[0] == _seconds(19, run_hour)
    assert raw["wind-speed-ml"].encoding["chunks"] == (1, 2, 3, 2)


def test_files_are_grouped_into_one_store_per_run(tmp_path: Path):
    incoming, out = tmp_path / "incoming", tmp_path / "out"
    incoming.mkdir()
    # Written in an order that differs from time order.
    for run_hour, hour in ((6, 9), (6, 7), (9, 10), (6, 8)):
        write_step(incoming, run_hour, hour)

    assert main([str(incoming), str(out), "--run-store", PATTERN]) == 0

    assert sorted(p.name for p in out.iterdir()) == ["soundings_20261119T06.zarr", "soundings_20261119T09.zarr"]
    _check_run(out / "soundings_20261119T06.zarr", 6, [7, 8, 9])
    _check_run(out / "soundings_20261119T09.zarr", 9, [10])


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_new_timesteps_and_new_runs_extend_what_is_there(tmp_path: Path, zarr_format: int):
    incoming, out = tmp_path / "incoming", tmp_path / "out"
    incoming.mkdir()
    command = [str(incoming), str(out), "--run-store", PATTERN, "--zarr-format", str(zarr_format)]
    write_step(incoming, 6, 7)
    assert main(command) == 0

    # The next timestep of the same run arrives: the store grows by one.
    write_step(incoming, 6, 8)
    assert main(command) == 0
    _check_run(out / "soundings_20261119T06.zarr", 6, [7, 8])
    assert completed(out / "soundings_20261119T06.zarr") == zarr_format
    first_chunk = out / "soundings_20261119T06.zarr" / "wind-speed-ml" / ("0.0.0.0" if zarr_format == 2 else "c/0/0/0/0")
    written = first_chunk.stat().st_mtime_ns

    # A new run arrives: a new store appears and the old one is left untouched.
    write_step(incoming, 9, 10)
    assert main(command) == 0
    _check_run(out / "soundings_20261119T09.zarr", 9, [10])
    _check_run(out / "soundings_20261119T06.zarr", 6, [7, 8])
    assert first_chunk.stat().st_mtime_ns == written

    # Nothing new: nothing changes.
    assert main(command) == 0
    _check_run(out / "soundings_20261119T06.zarr", 6, [7, 8])

    assert main([*command, "--overwrite"]) == 0
    _check_run(out / "soundings_20261119T06.zarr", 6, [7, 8])


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_interrupted_append_is_rolled_back(tmp_path: Path, zarr_format: int):
    store = tmp_path / "run.zarr"
    append_file(write_step(tmp_path, 6, 7), str(store), zarr_format=zarr_format)

    # What a crash halfway through an append leaves behind: data rows without a time value.
    array = zarr.open_group(str(store), mode="r+", zarr_format=zarr_format, use_consolidated=False)["wind-speed-ml"]
    array.resize((2, 2, 3, 4))
    array[1] = -1

    append_file(write_step(tmp_path, 6, 8), str(store), zarr_format=zarr_format)
    _check_run(store, 6, [7, 8])


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_stale_consolidated_metadata_is_refreshed(tmp_path: Path, zarr_format: int):
    store = tmp_path / "run.zarr"
    first, second = write_step(tmp_path, 6, 7), write_step(tmp_path, 6, 8)
    append_file(first, str(store), zarr_format=zarr_format)
    consolidated = store / (".zmetadata" if zarr_format == 2 else "zarr.json")
    before = consolidated.read_bytes()
    append_file(second, str(store), zarr_format=zarr_format)
    # A crash right before the last step of the append: the consolidated metadata still shows one timestep.
    consolidated.write_bytes(before)
    assert _hours(store) == [7]

    assert append_file(second, str(store), zarr_format=zarr_format).skipped
    _check_run(store, 6, [7, 8])


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_file_that_does_not_match_the_run_is_refused(tmp_path: Path, zarr_format: int):
    store = tmp_path / "run.zarr"
    append_file(write_step(tmp_path, 6, 7), str(store), zarr_format=zarr_format)

    with pytest.raises(ConversionError, match="'x'.*differs"):
        append_file(write_step(tmp_path, 6, 8, x_origin=5.0), str(store), zarr_format=zarr_format)
    with pytest.raises(ConversionError, match="forecast_reference_time.*differs"):
        append_file(write_step(tmp_path, 9, 9), str(store), zarr_format=zarr_format)
    # In Zarr v2 a string that is longer than those in the store has no room; in v3 it just differs.
    with pytest.raises(ConversionError, match="'model'.*(at most 8|differs)"):
        append_file(write_step(tmp_path, 6, 10, model="another model"), str(store), zarr_format=zarr_format)
    with pytest.raises(ConversionError, match="'model'.*differs"):
        append_file(write_step(tmp_path, 6, 11, model="arome"), str(store), zarr_format=zarr_format)
    _check_run(store, 6, [7])
    assert texts(xr.open_zarr(store, decode_cf=False, chunks=None)["model"].values) == ["harmonie", "", "ä", "x"]


def test_store_in_the_other_format_is_not_appended_to(tmp_path: Path):
    store = tmp_path / "run.zarr"
    append_file(write_step(tmp_path, 6, 7), str(store), zarr_format=3)

    with pytest.raises(ConversionError, match="Zarr v3 store, not v2"):
        append_file(write_step(tmp_path, 6, 8), str(store))
    _check_run(store, 6, [7])
    append_file(write_step(tmp_path, 6, 8), str(store), zarr_format=3)
    _check_run(store, 6, [7, 8])


def test_file_without_reference_time_fails_in_run_mode(tmp_path: Path):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    write_step(incoming, 6, 7)
    write_step(incoming, 9, 8, reference_time=False)

    assert main([str(incoming), str(tmp_path / "out"), "--run-store", PATTERN]) == 1
    _check_run(tmp_path / "out" / "soundings_20261119T06.zarr", 6, [7])


@pytest.mark.skipif(not shutil.which("ncdump"), reason="needs netcdf-c tools")
def test_netcdf_c_reads_a_store_that_has_grown(tmp_path: Path):
    store = tmp_path / "run.zarr"
    for hour in (7, 8, 9):
        append_file(write_step(tmp_path, 6, hour), str(store), compression="none")

    dump = subprocess.run(
        ["ncdump", "-v", "wind-speed-ml,time", f"file://{store}#mode=zarr,file"], capture_output=True, text=True
    )
    if "NetCDF: Unknown file format" in dump.stderr:
        pytest.skip("netcdf-c built without NCZarr")
    assert dump.returncode == 0, dump.stderr
    assert "time = 3 ;" in dump.stdout
    assert f"time = {_seconds(19, 7)}, {_seconds(19, 8)}, {_seconds(19, 9)} ;" in dump.stdout
    values = dump.stdout.split("wind-speed-ml =", 1)[1].split(";", 1)[0]
    actual = np.array([int(v) for v in values.split(",")], dtype="i2")
    np.testing.assert_array_equal(actual, np.concatenate([_values(6, h) for h in (7, 8, 9)]).ravel())


def write_observation(directory: Path, day: int, hour: int, minute: int) -> Path:
    """A file like 5-minute radar data: one timestep, no model run."""
    path = directory / f"radar_202611{day:02d}{hour:02d}{minute:02d}.nc"
    with netCDF4.Dataset(path, "w") as nc:
        for name, size in (("time", 1), ("y", 3), ("x", 4)):
            nc.createDimension(name, size)
        data = nc.createVariable("reflectivity", "u4", ("time", "y", "x"), fill_value=0, zlib=True)
        data.set_auto_maskandscale(False)
        data[:] = np.full((1, 3, 4), day * 10000 + hour * 100 + minute, dtype="u4")
        time = nc.createVariable("time", "f8", ("time",))
        time.units = "seconds since 1970-01-01 00:00:00"
        time[:] = [datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc).timestamp()]
    return path


def _stamps(store: Path) -> list[int]:
    raw = xr.open_zarr(store, decode_cf=False, consolidated=True, chunks=None)
    return [int(v) for v in raw["reflectivity"].values[:, 0, 0]]


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_observations_are_grouped_into_one_store_per_period(tmp_path: Path, zarr_format: int):
    incoming, out = tmp_path / "incoming", tmp_path / "out"
    incoming.mkdir()
    zarr_option = ["--zarr-format", str(zarr_format)]
    command = [str(incoming), str(out), "--period-store", "radar_%Y%m%d.zarr", *zarr_option]
    for day, hour, minute in ((19, 23, 50), (19, 23, 55)):
        write_observation(incoming, day, hour, minute)
    assert main(command) == 0
    assert _stamps(out / "radar_20261119.zarr") == [192350, 192355]

    # Midnight passes: the next observation starts the store of the new day.
    write_observation(incoming, 20, 0, 0)
    write_observation(incoming, 20, 0, 5)
    assert main(command) == 0
    assert sorted(p.name for p in out.iterdir()) == ["radar_20261119.zarr", "radar_20261120.zarr"]
    assert _stamps(out / "radar_20261119.zarr") == [192350, 192355]
    assert _stamps(out / "radar_20261120.zarr") == [200000, 200005]

    # An observation that arrives late still lands in the store of its own day, at the end.
    write_observation(incoming, 19, 23, 45)
    assert main(command) == 0
    assert _stamps(out / "radar_20261119.zarr") == [192350, 192355, 192345]

    # The pattern sets the period: here one store per hour.
    hourly = [str(incoming), str(tmp_path / "hourly"), "--period-store", "radar_%Y%m%dT%H.zarr", *zarr_option]
    assert main(hourly) == 0
    assert sorted(p.name for p in (tmp_path / "hourly").iterdir()) == ["radar_20261119T23.zarr", "radar_20261120T00.zarr"]
    assert _stamps(tmp_path / "hourly" / "radar_20261119T23.zarr") == [192345, 192350, 192355]


def write_packed(directory: Path, minute: int, scale: float) -> Path:
    """Radar-like file that packs its values with its own scale_factor, as the 3D radar composite does."""
    path = directory / f"packed_2026111900{minute:02d}.nc"
    with netCDF4.Dataset(path, "w") as nc:
        for name, size in (("time", 1), ("y", 2), ("x", 3)):
            nc.createDimension(name, size)
        data = nc.createVariable("reflectivity", "u2", ("time", "y", "x"), fill_value=65535, zlib=True)
        data.set_auto_maskandscale(False)
        data.scale_factor = scale
        data.add_offset = np.float32(-30.0)
        data.valid_range = np.array([0, 60000], dtype="u2")
        data[:] = np.array([[[0, 1000, 20000], [40000, 65534, 65535]]], dtype="u2")
        time = nc.createVariable("time", "f8", ("time",))
        time.units = "seconds since 1970-01-01 00:00:00"
        time[:] = [datetime(2026, 11, 19, 0, minute, tzinfo=timezone.utc).timestamp()]
    return path


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_files_packed_differently_are_refused_unless_unpacked(tmp_path: Path, zarr_format: int):
    first, second = write_packed(tmp_path, 0, 0.001), write_packed(tmp_path, 5, 0.002)

    # Stored as they are, the values of the second file would be read with the first file's scale_factor.
    packed = tmp_path / "packed.zarr"
    append_file(first, str(packed), zarr_format=zarr_format)
    with pytest.raises(ConversionError, match="scale_factor.*--unpack"):
        append_file(second, str(packed), zarr_format=zarr_format)
    assert xr.open_zarr(packed, chunks=None).sizes["time"] == 1

    unpacked = tmp_path / "unpacked.zarr"
    append_file(first, str(unpacked), unpack=True, zarr_format=zarr_format)
    append_file(second, str(unpacked), unpack=True, zarr_format=zarr_format)

    raw = xr.open_zarr(unpacked, decode_cf=False, consolidated=True, chunks=None)["reflectivity"]
    assert raw.dtype == "float32"
    assert "scale_factor" not in raw.attrs and "add_offset" not in raw.attrs
    # valid_range is defined in packed units; it says nothing about the unpacked values.
    assert "valid_range" not in raw.attrs
    assert raw.values[0, 1, 2] == raw.attrs["_FillValue"] == netCDF4.default_fillvals["f4"]

    # Each timestep now has the physical values of its own file.
    stored = xr.open_zarr(unpacked, consolidated=True, chunks=None)["reflectivity"].values
    for index, path in enumerate((first, second)):
        np.testing.assert_allclose(stored[index], xr.open_dataset(path)["reflectivity"].values[0], rtol=1e-6)
    assert np.isnan(stored[0, 1, 2])
    np.testing.assert_allclose(stored[:, 0, 2], [-30 + 20000 * 0.001, -30 + 20000 * 0.002], rtol=1e-6)

    # A store holds either packed or unpacked values, not a mix.
    with pytest.raises(ConversionError, match="float32"):
        append_file(write_packed(tmp_path, 10, 0.002), str(unpacked), zarr_format=zarr_format)


def test_unpack_for_a_single_file(tmp_path: Path):
    source = write_packed(tmp_path, 0, 0.001)
    assert main([str(source), str(tmp_path / "out"), "--unpack"]) == 0
    stored = xr.open_zarr(tmp_path / "out" / "packed_202611190000.zarr", chunks=None)["reflectivity"].values
    np.testing.assert_allclose(stored, xr.open_dataset(source)["reflectivity"].values, rtol=1e-6)


def test_run_prefix_puts_each_file_in_the_prefix_of_its_run(tmp_path: Path):
    incoming, out = tmp_path / "incoming", tmp_path / "out"
    incoming.mkdir()
    for run_hour, hour in ((6, 7), (6, 8), (9, 10)):
        write_step(incoming, run_hour, hour)

    assert main([str(incoming), str(out), "--run-prefix", "%Y%m%dT%H"]) == 0
    stores = sorted(str(p.relative_to(out)) for p in out.glob("*/*.zarr"))
    assert stores == [
        "20261119T06/soundings_20261119T06_20261119T07.zarr",
        "20261119T06/soundings_20261119T06_20261119T08.zarr",
        "20261119T09/soundings_20261119T09_20261119T10.zarr",
    ]
    # Every store is a plain copy of its file
    raw = xr.open_zarr(out / stores[2], decode_cf=False, consolidated=True, chunks=None)
    np.testing.assert_array_equal(raw["wind-speed-ml"].values, _values(9, 10))
    assert raw["wind-speed-ml"].attrs["scale_factor"] == 0.1

    # Running again converts nothing; a file without a model run is refused
    write_step(incoming, 9, 11, reference_time=False)
    assert main([str(incoming), str(out), "--run-prefix", "%Y%m%dT%H"]) == 1
    assert len(list(out.glob("*/*.zarr"))) == 3


def test_period_prefix_uses_the_time_of_the_file(tmp_path: Path):
    incoming, out = tmp_path / "incoming", tmp_path / "out"
    incoming.mkdir()
    for day, hour, minute in ((19, 23, 55), (20, 0, 0)):
        write_observation(incoming, day, hour, minute)
    assert main([str(incoming), str(out), "--period-prefix", "%Y/%m/%d"]) == 0
    assert sorted(str(p.relative_to(out)) for p in out.glob("*/*/*/*.zarr")) == [
        "2026/11/19/radar_202611192355.zarr",
        "2026/11/20/radar_202611200000.zarr",
    ]


def test_prefix_and_store_grouping_cannot_be_combined(tmp_path: Path, capsys):
    with pytest.raises(SystemExit):
        main([str(tmp_path), str(tmp_path / "out"), "--run-prefix", "%Y", "--run-store", "a_%Y.zarr"])
    assert "not allowed with argument" in capsys.readouterr().err

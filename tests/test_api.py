from pathlib import Path

import netCDF4
import numpy as np
import pytest
import xarray as xr

import nctozar
from helpers import completed


def _source(path: Path) -> Path:
    with netCDF4.Dataset(path, "w") as nc:
        nc.createDimension("x", 4)
        var = nc.createVariable("v", "f4", ("x",))
        var[:] = np.arange(4, dtype="f4")
    return path


def test_convert_a_file_and_a_directory(tmp_path: Path):
    (tmp_path / "in").mkdir()
    _source(tmp_path / "in" / "a.nc")
    _source(tmp_path / "in" / "b.nc")
    summary = nctozar.convert(tmp_path / "in", tmp_path / "out")
    assert (summary.converted, summary.skipped, summary.failed) == (2, 0, [])
    assert summary.ok and str(summary) == "2 converted, 0 skipped, 0 failed"
    assert completed(tmp_path / "out" / "a.zarr") == 2
    assert xr.open_zarr(tmp_path / "out" / "b.zarr")["v"].values.tolist() == [0, 1, 2, 3]

    again = nctozar.convert([str(tmp_path / "in" / "a.nc")], str(tmp_path / "out"))
    assert (again.converted, again.skipped) == (0, 1)


def test_options_are_passed_on(tmp_path: Path):
    source = _source(tmp_path / "a.nc")
    nctozar.convert(source, tmp_path / "out", zarr_format=3)
    assert completed(tmp_path / "out" / "a.zarr") == 3


def test_a_bad_file_is_reported_not_raised(tmp_path: Path):
    good = _source(tmp_path / "good.nc")
    bad = tmp_path / "bad.nc"
    bad.write_bytes(b"not netcdf")
    summary = nctozar.convert([bad, good], tmp_path / "out")
    assert summary.converted == 1 and summary.failed == [bad] and not summary.ok


def test_bad_arguments_raise(tmp_path: Path):
    source = _source(tmp_path / "a.nc")
    with pytest.raises(FileNotFoundError):
        nctozar.convert(tmp_path / "missing.nc", tmp_path / "out")
    with pytest.raises(ValueError, match="compression"):
        nctozar.convert(source, tmp_path / "out", compression="lzma")
    with pytest.raises(ValueError, match="at most one"):
        nctozar.convert(source, tmp_path / "out", run_store="a", period_store="b")
    with pytest.raises(ValueError, match="s3://"):
        nctozar.convert(source, tmp_path / "out", create_bucket=True)

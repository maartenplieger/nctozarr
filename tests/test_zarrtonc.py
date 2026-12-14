"""scripts/zarrtonc.py writes a store back to a NetCDF file like the one it was made from."""

import importlib.util
from pathlib import Path

import netCDF4
import numpy as np
import pytest

from nctozar.convert import convert_file

SCRIPT = Path(__file__).parent.parent / "scripts" / "zarrtonc.py"


@pytest.fixture(scope="module")
def zarrtonc():
    spec = importlib.util.spec_from_file_location("zarrtonc", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_source(path: Path) -> Path:
    rng = np.random.default_rng(1)
    with netCDF4.Dataset(path, "w") as nc:
        nc.title = "round trip"
        for name, size in (("time", 1), ("y", 4), ("x", 6)):
            nc.createDimension(name, size)
        shuffled = nc.createVariable(
            "shuffled", "i2", ("time", "y", "x"), fill_value=-9999, zlib=True, complevel=2, chunksizes=(1, 2, 3)
        )
        shuffled.set_auto_maskandscale(False)
        shuffled.scale_factor = 0.1
        shuffled[:] = rng.integers(-500, 500, size=(1, 4, 6)).astype("i2")
        deflated = nc.createVariable("deflated", "i4", ("y", "x"), zlib=True, complevel=5, shuffle=False)
        deflated[:] = rng.integers(0, 9, size=(4, 6)).astype("i4")
        physical = nc.createVariable("physical", "f4", ("y", "x"), fill_value=np.float32(-1.5))
        physical.set_auto_maskandscale(False)
        physical[:] = rng.random((4, 6), dtype="f4")
        physical[0, 0] = -1.5
        x = nc.createVariable("x", "f8", ("x",), fill_value=np.nan)
        x[:] = np.arange(6.0)
        reference_time = nc.createVariable("forecast_reference_time", "i8")
        reference_time.units = "seconds since 1970-01-01"
        reference_time[...] = 1756807200
        crs = nc.createVariable("crs", "S1")
        crs.grid_mapping_name = "latitude_longitude"
        name = nc.createVariable("name", str, ("y",))
        name.long_name = "name of the row"
        name[:] = np.array(["a", "Zürich", "", "last"], dtype=object)
    return path


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_store_becomes_the_netcdf_file_it_was_made_from(zarrtonc, tmp_path: Path, zarr_format: int):
    source = _write_source(tmp_path / "source.nc")
    store = convert_file(source, str(tmp_path / "stores"), zarr_format=zarr_format).dest
    back = tmp_path / "back.nc"
    zarrtonc.convert(Path(store), back)

    with netCDF4.Dataset(source) as want, netCDF4.Dataset(back) as got:
        want.set_auto_maskandscale(False)
        got.set_auto_maskandscale(False)
        assert got.title == "round trip"
        assert set(got.variables) == set(want.variables)
        for name, expected in want.variables.items():
            actual = got.variables[name]
            assert actual.dimensions == expected.dimensions, name
            assert actual.dtype == expected.dtype, name
            assert actual.chunking() == expected.chunking(), name
            assert actual.filters() == expected.filters(), name
            assert set(actual.ncattrs()) == set(expected.ncattrs()), name
            for key in expected.ncattrs():
                np.testing.assert_equal(actual.getncattr(key), expected.getncattr(key), err_msg=f"{name}:{key}")
            np.testing.assert_array_equal(actual[...], expected[...], err_msg=name)


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_store_compressed_with_zstd_is_refused(zarrtonc, tmp_path: Path, zarr_format: int):
    source = _write_source(tmp_path / "source.nc")
    store = convert_file(source, str(tmp_path / "stores"), compression="zstd", zarr_format=zarr_format).dest
    with pytest.raises(ValueError, match="without a NetCDF equivalent"):
        zarrtonc.convert(Path(store), tmp_path / "back.nc")
    assert not list(tmp_path.glob("back.nc*"))

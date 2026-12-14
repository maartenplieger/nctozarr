"""Files with groups: the groups, their attributes and their variables are kept."""

import importlib.util
from pathlib import Path

import netCDF4
import numpy as np
import pytest
import xarray as xr
import zarr
from helpers import assert_same_values, completed, texts

from nctozar.cli import main
from nctozar.convert import ConversionError, append_file, convert_file

GEO = "PRODUCT/SUPPORT_DATA/GEOLOCATIONS"


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """A file laid out like a satellite product: metadata groups, and data in nested groups."""
    rng = np.random.default_rng(2)
    path = tmp_path / "product.nc"
    with netCDF4.Dataset(path, "w") as nc:
        nc.title = "grouped"
        metadata = nc.createGroup("METADATA")
        metadata.platform = "M02"
        metadata.orbit = np.int32(44750)

        product = nc.createGroup("PRODUCT")
        for name, size in (("time", 1), ("scanline", 4), ("ground_pixel", 6), ("layer", None)):
            product.createDimension(name, size)
        time = product.createVariable("time", "f8", ("time",))
        time.units = "seconds since 1970-01-01"
        time[:] = [1433552575.0]
        ozone = product.createVariable(
            "ozone", "i2", ("time", "scanline", "ground_pixel"), fill_value=-9999, zlib=True, chunksizes=(1, 2, 3)
        )
        ozone.set_auto_maskandscale(False)
        ozone.scale_factor = 0.1
        ozone[:] = rng.integers(0, 500, size=(1, 4, 6)).astype("i2")
        crs = product.createVariable("crs", "S1")
        crs.grid_mapping_name = "latitude_longitude"

        # The dimensions of these variables are those of the group two levels up.
        geolocations = nc.createGroup(GEO)
        latitude = geolocations.createVariable("latitude", "f4", ("scanline", "ground_pixel"))
        latitude.units = "degrees_north"
        latitude[:] = rng.random((4, 6), dtype="f4")
        utc = geolocations.createVariable("utc", str, ("scanline",))
        utc.comment = "UTC time in CCSDS format"
        utc[:] = np.array(["2015-06-06T01:02:55.000", "2015-06-06T01:02:56", "", "später"], dtype=object)
        # A variable along an unlimited dimension that has no values yet.
        geolocations.createVariable("profile", "f4", ("scanline", "layer"))
    return path


def _groups(group: zarr.Group) -> list[str]:
    return sorted(path for path, node in group.members(max_depth=None) if isinstance(node, zarr.Group))


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_groups_and_their_variables_are_kept(source: Path, tmp_path: Path, zarr_format: int):
    store = Path(convert_file(source, str(tmp_path / "out"), zarr_format=zarr_format).dest)
    assert completed(store) == zarr_format

    root = zarr.open_group(str(store), mode="r")
    assert _groups(root) == ["METADATA", "PRODUCT", "PRODUCT/SUPPORT_DATA", GEO]
    assert root.attrs.asdict() == {"title": "grouped"}
    assert root["METADATA"].attrs.asdict() == {"platform": "M02", "orbit": 44750}
    assert sorted(name for name, _ in root["PRODUCT"].arrays()) == ["crs", "ozone", "time"]
    assert sorted(name for name, _ in root[GEO].arrays()) == ["latitude", "profile", "utc"]

    with netCDF4.Dataset(source) as nc:
        nc.set_auto_maskandscale(False)
        for path in ("PRODUCT", GEO):
            for name, var in nc[path].variables.items():
                if name != "crs":
                    assert_same_values(root[path][name][...], var[...], f"{path}/{name}")
    assert root[GEO]["profile"].shape == (4, 0)
    assert root["PRODUCT"]["crs"].attrs["grid_mapping_name"] == "latitude_longitude"

    # Every group opens as a dataset of its own, through the consolidated metadata of the store.
    product = xr.open_zarr(store, group="PRODUCT", consolidated=True, chunks=None)
    assert product["ozone"].dims == ("time", "scanline", "ground_pixel")
    assert product["ozone"].encoding["chunks"] == (1, 2, 3)
    geolocations = xr.open_zarr(store, group=GEO, consolidated=True, decode_cf=False, chunks=None)
    assert geolocations["latitude"].dims == ("scanline", "ground_pixel")
    assert geolocations["latitude"].attrs["units"] == "degrees_north"
    assert texts(geolocations["utc"].values)[3] == "später"


def test_netcdf_c_reads_the_groups(source: Path, tmp_path: Path):
    """With the netcdf-c inside the netCDF4 package."""
    store = convert_file(source, str(tmp_path / "out")).dest
    try:
        got = netCDF4.Dataset(f"file://{store}#mode=zarr,file")
    except OSError:
        pytest.skip("the netcdf-c of the netCDF4 package is built without NCZarr")
    with got, netCDF4.Dataset(source) as want:
        got.set_auto_maskandscale(False)
        want.set_auto_maskandscale(False)
        assert got["METADATA"].platform == "M02"
        assert set(got[GEO].variables) == {"latitude", "profile", "utc"}
        assert_same_values(got["PRODUCT"]["ozone"][...], want["PRODUCT"]["ozone"][...])
        assert_same_values(got[GEO]["latitude"][...], want[GEO]["latitude"][...])
        assert_same_values(got[GEO]["utc"][...], want[GEO]["utc"][...])


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_store_with_groups_goes_back_to_netcdf(source: Path, tmp_path: Path, zarr_format: int):
    spec = importlib.util.spec_from_file_location("zarrtonc", Path(__file__).parent.parent / "scripts" / "zarrtonc.py")
    zarrtonc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(zarrtonc)

    store = convert_file(source, str(tmp_path / "out"), zarr_format=zarr_format).dest
    back = tmp_path / "back.nc"
    zarrtonc.convert(Path(store), back)

    def compare(got, want):
        assert set(got.groups) == set(want.groups), want.path
        assert {k: got.getncattr(k) for k in got.ncattrs()} == {k: want.getncattr(k) for k in want.ncattrs()}
        assert set(got.variables) == set(want.variables), want.path
        for name, expected in want.variables.items():
            actual = got.variables[name]
            assert actual.dimensions == expected.dimensions, name
            assert actual.dtype == expected.dtype, name
            assert_same_values(actual[...], expected[...], name)
            # A float variable without _FillValue gets one of NaN, as in files written by xarray.
            assert set(actual.ncattrs()) - {"_FillValue"} == set(expected.ncattrs()) - {"_FillValue"}, name
        for name in want.groups:
            compare(got.groups[name], want.groups[name])

    with netCDF4.Dataset(back) as got, netCDF4.Dataset(source) as want:
        for dataset in (got, want):
            dataset.set_auto_maskandscale(False)
            dataset.set_auto_chartostring(False)
        compare(got, want)
        assert got["PRODUCT"]["ozone"].chunking() == [1, 2, 3]
        assert got["PRODUCT"]["ozone"].getncattr("_FillValue") == -9999


def test_cli_converts_a_file_with_groups(source: Path, tmp_path: Path):
    out = tmp_path / "out"
    assert main([str(source), str(out), "--compression", "zstd"]) == 0
    root = zarr.open_group(str(out / "product.zarr"), mode="r")
    assert _groups(root) == ["METADATA", "PRODUCT", "PRODUCT/SUPPORT_DATA", GEO]


def test_files_with_groups_are_not_collected_into_one_store(source: Path, tmp_path: Path):
    with pytest.raises(ConversionError, match="contains groups"):
        append_file(source, str(tmp_path / "run.zarr"))
    assert not (tmp_path / "run.zarr").exists()

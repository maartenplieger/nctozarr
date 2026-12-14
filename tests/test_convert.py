import base64
import json
import shutil
import struct
import subprocess
from pathlib import Path

import netCDF4
import numpy as np
import pytest
import xarray as xr
from helpers import assert_same_values, completed, make_incomplete, texts

from nctozar.cli import main
from nctozar.convert import ConversionError, convert_file


def _strict_json(path: Path) -> dict:
    """Parse JSON, rejecting the NaN/Infinity tokens that strict parsers refuse."""

    def reject(token):
        raise AssertionError(f"non-standard JSON token {token} in {path}")

    return json.loads(path.read_text(), parse_constant=reject)


def _write_source(path: Path) -> Path:
    """A small file with the same features as the UWCW soundings files."""
    rng = np.random.default_rng(0)
    with netCDF4.Dataset(path, "w") as nc:
        nc.title = "test dataset"
        for name, size in (("time", 1), ("level", 3), ("y", 5), ("x", 7)):
            nc.createDimension(name, size)

        packed = nc.createVariable(
            "air-temperature-ml",
            "i2",
            ("time", "level", "y", "x"),
            fill_value=-9999,
            zlib=True,
            complevel=1,
            shuffle=True,
            chunksizes=(1, 3, 2, 4),
        )
        packed.set_auto_maskandscale(False)
        packed.scale_factor = 0.1
        packed.grid_mapping = "projection"
        data = rng.integers(-500, 500, size=(1, 3, 5, 7)).astype("i2")
        data[0, :, 0, 0] = -9999
        packed[:] = data

        empty = nc.createVariable("all-missing", "i2", ("y", "x"), fill_value=-9999, zlib=True)
        empty.set_auto_maskandscale(False)
        empty[:] = np.full((5, 7), -9999, dtype="i2")

        # One byte per value: there is nothing to shuffle.
        flags = nc.createVariable("flags", "u1", ("y", "x"), zlib=True, complevel=4)
        flags[:] = rng.integers(0, 4, size=(5, 7)).astype("u1")

        plain = nc.createVariable("plain", "f4", ("y", "x"))
        plain.valid_range = np.array([0.0, 1.0], dtype="f4")
        plain.missing = np.float32("nan")
        plain[:] = rng.random((5, 7), dtype="f4")

        x = nc.createVariable("x", "f8", ("x",), fill_value=np.nan)
        x.units = "degrees"
        x[:] = np.arange(7.0)

        time = nc.createVariable("time", "f8", ("time",))
        time.units = "seconds since 1970-01-01"
        time[:] = [1756807200.0]

        reference_time = nc.createVariable("forecast_reference_time", "i8")
        reference_time.units = "seconds since 1970-01-01"
        reference_time[...] = 1756807200

        projection = nc.createVariable("projection", "i8")
        projection.grid_mapping_name = "rotated_latitude_longitude"
        projection.grid_north_pole_latitude = 35.0

        # Many files hold their projection in the attributes of a char scalar.
        crs = nc.createVariable("crs", "S1")
        crs.grid_mapping_name = "latitude_longitude"

        level_name = nc.createVariable("level_name", str, ("level",))
        level_name.long_name = "name of the level"
        level_name[:] = np.array(["surface", "Zürich", ""], dtype=object)
    return path


@pytest.fixture
def source(tmp_path: Path) -> Path:
    return _write_source(tmp_path / "soundings_20250902T10.nc")


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_values_and_attributes_survive(source: Path, tmp_path: Path, zarr_format: int):
    result = convert_file(source, str(tmp_path / "out"), zarr_format=zarr_format)
    assert completed(Path(result.dest)) == zarr_format
    assert result.dest == str(tmp_path / "out" / "soundings_20250902T10.zarr")

    original = xr.open_dataset(source, decode_cf=False)
    converted = xr.open_zarr(result.dest, decode_cf=False, consolidated=True, chunks=None)
    assert set(converted.variables) == set(original.variables)
    assert converted.attrs == original.attrs
    for name in original.variables:
        expected, actual = original[name], converted[name]
        if name != "level_name":
            assert actual.dtype == expected.dtype, name
        assert_same_values(actual.values, expected.values, name)
        assert actual.attrs.keys() == expected.attrs.keys(), name
        for key, value in expected.attrs.items():
            if name == "plain" and key == "missing":
                assert actual.attrs[key] == "NaN"
            else:
                np.testing.assert_equal(actual.attrs[key], value, err_msg=f"{name}:{key}")


def test_store_layout_is_netcdf_c_compatible(source: Path, tmp_path: Path):
    store = Path(convert_file(source, str(tmp_path / "out")).dest)

    for metadata in [*store.rglob(".z*")]:
        _strict_json(metadata)

    packed = _strict_json(store / "air-temperature-ml" / ".zarray")
    assert packed["zarr_format"] == 2
    assert packed["chunks"] == [1, 3, 2, 4]
    assert packed["dtype"] == "<i2"
    assert packed["fill_value"] == -9999
    assert packed["compressor"] == {"id": "zlib", "level": 1}
    assert packed["filters"] == [{"id": "shuffle", "elementsize": 2}]
    packed_attrs = _strict_json(store / "air-temperature-ml" / ".zattrs")
    assert packed_attrs["_FillValue"] == -9999
    assert packed_attrs["_ARRAY_DIMENSIONS"] == ["time", "level", "y", "x"]

    flags = _strict_json(store / "flags" / ".zarray")
    assert flags["compressor"] == {"id": "zlib", "level": 4} and flags["filters"] is None

    # Scalars are stored as one element on the `_scalar_` dimension.
    scalar = _strict_json(store / "forecast_reference_time" / ".zarray")
    assert scalar["shape"] == [1] and scalar["chunks"] == [1]
    assert _strict_json(store / "forecast_reference_time" / ".zattrs")["_ARRAY_DIMENSIONS"] == ["_scalar_"]

    # So is a char scalar, which keeps its type and its attributes.
    crs = _strict_json(store / "crs" / ".zarray")
    assert crs["dtype"] == "|S1" and crs["shape"] == [1]
    assert _strict_json(store / "crs" / ".zattrs") == {
        "grid_mapping_name": "latitude_longitude",
        "_ARRAY_DIMENSIONS": ["_scalar_"],
    }

    # A string variable is UTF-8 in bytes of a fixed length: that of its longest value.
    level_name = _strict_json(store / "level_name" / ".zarray")
    assert level_name["dtype"] == "|S7" and level_name["filters"] is None
    assert (store / "level_name" / "0").read_bytes() == b"surface" + "Zürich".encode() + bytes(7)

    # Uncompressed source variables stay uncompressed, in a single chunk.
    plain = _strict_json(store / "plain" / ".zarray")
    assert plain["compressor"] is None and plain["filters"] is None
    assert plain["chunks"] == [5, 7]

    # A NaN fill value lives in .zarray only; it has no valid JSON attribute form.
    assert _strict_json(store / "x" / ".zarray")["fill_value"] == "NaN"
    assert "_FillValue" not in _strict_json(store / "x" / ".zattrs")

    # Chunks holding nothing but fill values are still written.
    assert (store / "all-missing" / "0.0").is_file()


BYTES = {"name": "bytes", "configuration": {"endian": "little"}}


def test_zarr_v3_store_layout(source: Path, tmp_path: Path):
    store = Path(convert_file(source, str(tmp_path / "out"), zarr_format=3).dest)

    assert not list(store.rglob(".z*"))
    for metadata in store.rglob("zarr.json"):
        _strict_json(metadata)

    packed = _strict_json(store / "air-temperature-ml" / "zarr.json")
    assert packed["zarr_format"] == 3 and packed["node_type"] == "array"
    assert packed["data_type"] == "int16"
    assert packed["chunk_grid"]["configuration"]["chunk_shape"] == [1, 3, 2, 4]
    assert packed["fill_value"] == -9999
    assert packed["dimension_names"] == ["time", "level", "y", "x"]
    assert packed["attributes"]["_FillValue"] == -9999
    assert "_ARRAY_DIMENSIONS" not in packed["attributes"]
    # Deflate with shuffle is blosc, the Zarr v3 codec that has both.
    blosc = {"typesize": 2, "cname": "zlib", "clevel": 1, "shuffle": "shuffle", "blocksize": 0}
    assert packed["codecs"] == [BYTES, {"name": "blosc", "configuration": blosc}]
    # Deflate alone is gzip.
    flags = _strict_json(store / "flags" / "zarr.json")
    assert flags["codecs"] == [{"name": "bytes"}, {"name": "gzip", "configuration": {"level": 4}}]

    # Scalars are stored as one element on the `_scalar_` dimension, as in Zarr v2.
    scalar = _strict_json(store / "forecast_reference_time" / "zarr.json")
    assert scalar["shape"] == [1] and scalar["dimension_names"] == ["_scalar_"]

    # A string variable has the string type, with values of any length.
    level_name = _strict_json(store / "level_name" / "zarr.json")
    assert level_name["data_type"] == "string"
    assert level_name["codecs"] == [{"name": "vlen-utf8", "configuration": {}}]

    plain = _strict_json(store / "plain" / "zarr.json")
    assert plain["codecs"] == [BYTES]
    assert plain["chunk_grid"]["configuration"]["chunk_shape"] == [5, 7]
    assert "_FillValue" not in plain["attributes"]

    # A floating point _FillValue is stored the way xarray does: as base64 of the float64.
    x = _strict_json(store / "x" / "zarr.json")
    assert x["fill_value"] == "NaN"
    assert np.isnan(struct.unpack("<d", base64.standard_b64decode(x["attributes"]["_FillValue"]))[0])

    # Chunks holding nothing but fill values are still written.
    assert (store / "all-missing" / "c" / "0" / "0").is_file()

    # The consolidated metadata is part of the root zarr.json, and written last.
    root = _strict_json(store / "zarr.json")
    assert root["attributes"] == {"title": "test dataset"}
    assert set(root["consolidated_metadata"]["metadata"]) == set(xr.open_dataset(source).variables)


def test_compression_none(source: Path, tmp_path: Path):
    store = Path(convert_file(source, str(tmp_path / "out"), compression="none").dest)
    packed = _strict_json(store / "air-temperature-ml" / ".zarray")
    assert packed["compressor"] is None and packed["filters"] is None
    assert packed["chunks"] == [1, 3, 2, 4]

    store = Path(convert_file(source, str(tmp_path / "v3"), compression="none", zarr_format=3).dest)
    packed = _strict_json(store / "air-temperature-ml" / "zarr.json")
    assert packed["codecs"] == [BYTES]
    assert packed["chunk_grid"]["configuration"]["chunk_shape"] == [1, 3, 2, 4]


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_compression_zstd(source: Path, tmp_path: Path, zarr_format: int):
    out = tmp_path / "out"
    assert main([str(source), str(out), "--compression", "zstd", "--zarr-format", str(zarr_format)]) == 0
    store = out / "soundings_20250902T10.zarr"

    # Variables that are compressed in the source get zstd, with shuffle if the source has it.
    if zarr_format == 2:
        packed = _strict_json(store / "air-temperature-ml" / ".zarray")
        assert packed["compressor"] == {"id": "zstd", "level": 3}
        assert packed["filters"] == [{"id": "shuffle", "elementsize": 2}]
        flags = _strict_json(store / "flags" / ".zarray")
        assert flags["compressor"] == {"id": "zstd", "level": 3} and flags["filters"] is None
        plain = _strict_json(store / "plain" / ".zarray")
        assert plain["compressor"] is None and plain["filters"] is None
    else:
        packed = _strict_json(store / "air-temperature-ml" / "zarr.json")
        blosc = {"typesize": 2, "cname": "zstd", "clevel": 3, "shuffle": "shuffle", "blocksize": 0}
        assert packed["codecs"] == [BYTES, {"name": "blosc", "configuration": blosc}]
        flags = _strict_json(store / "flags" / "zarr.json")
        zstd = {"name": "zstd", "configuration": {"level": 3, "checksum": False}}
        assert flags["codecs"] == [{"name": "bytes"}, zstd]
        assert _strict_json(store / "plain" / "zarr.json")["codecs"] == [BYTES]

    original = xr.open_dataset(source, decode_cf=False)
    converted = xr.open_zarr(store, decode_cf=False, consolidated=True, chunks=None)
    for name in original.variables:
        assert_same_values(converted[name].values, original[name].values, name)


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_existing_store_is_skipped_unless_overwrite(source: Path, tmp_path: Path, zarr_format: int):
    dest = str(tmp_path / "out")
    store = Path(convert_file(source, dest, zarr_format=zarr_format).dest)
    stale = store / "air-temperature-ml" / "stale-chunk"
    stale.write_bytes(b"x")

    assert convert_file(source, dest, zarr_format=zarr_format).skipped
    assert stale.exists()

    assert not convert_file(source, dest, overwrite=True, zarr_format=zarr_format).skipped
    assert not stale.exists()


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_interrupted_store_is_converted_again(source: Path, tmp_path: Path, zarr_format: int):
    dest = str(tmp_path / "out")
    store = Path(convert_file(source, dest, zarr_format=zarr_format).dest)
    make_incomplete(store)
    shutil.rmtree(store / "plain")
    assert completed(store) is None

    assert not convert_file(source, dest, zarr_format=zarr_format).skipped
    assert completed(store) == zarr_format
    assert (store / "plain" / (".zarray" if zarr_format == 2 else "zarr.json")).is_file()


@pytest.mark.parametrize(("existing", "wanted"), [(2, 3), (3, 2)])
def test_store_in_the_other_format_is_only_replaced_on_request(source: Path, tmp_path: Path, existing: int, wanted: int):
    dest = str(tmp_path / "out")
    store = Path(convert_file(source, dest, zarr_format=existing).dest)

    # Skipping it would leave a store in another format than was asked for.
    with pytest.raises(ConversionError, match=f"Zarr v{existing} store, not v{wanted}.*--overwrite"):
        convert_file(source, dest, zarr_format=wanted)
    assert completed(store) == existing

    assert not convert_file(source, dest, zarr_format=wanted, overwrite=True).skipped
    assert completed(store) == wanted
    # Nothing of the other format is left behind.
    left = ".z*" if wanted == 3 else "zarr.json"
    assert not list(store.rglob(left))

    # An unfinished store is no reason to refuse: it is written again, in the format asked for.
    make_incomplete(store)
    assert not convert_file(source, dest, zarr_format=existing).skipped
    assert completed(store) == existing
    assert not list(store.rglob("zarr.json" if existing == 2 else ".z*"))


def _write_unsupported(path: Path) -> Path:
    """A file with a variable of a compound type, which has no place in a Zarr store."""
    with netCDF4.Dataset(path, "w") as nc:
        nc.createDimension("n", 2)
        pair = nc.createCompoundType(np.dtype([("u", "f4"), ("v", "f4")]), "pair")
        nc.createVariable("wind", pair, ("n",))
    return path


def test_unsupported_variable_type_is_an_error(tmp_path: Path):
    path = _write_unsupported(tmp_path / "compound.nc")
    with pytest.raises(ConversionError, match="'wind' has unsupported type"):
        convert_file(path, str(tmp_path / "out"))


def test_cli_converts_directory_and_reports_failures(source: Path, tmp_path: Path):
    out = tmp_path / "out"
    assert main([str(source.parent), str(out)]) == 0
    assert (out / "soundings_20250902T10.zarr" / ".zmetadata").is_file()

    _write_unsupported(source.parent / "bad.nc")
    # The bad file fails, the good one is skipped: the batch still finishes.
    assert main([str(source.parent), str(out)]) == 1
    assert main([str(tmp_path / "does-not-exist.nc"), str(out)]) == 2


def test_cli_writes_zarr_v3_on_request(source: Path, tmp_path: Path, capsys):
    out = tmp_path / "out"
    assert main([str(source), str(out), "--zarr-format", "3"]) == 0
    assert completed(out / "soundings_20250902T10.zarr") == 3
    assert main([str(source), str(out), "--zarr-format", "3"]) == 0

    # Without the option the format is 2, and the v3 store is in the way.
    assert main([str(source), str(out)]) == 1
    assert completed(out / "soundings_20250902T10.zarr") == 3

    with pytest.raises(SystemExit):
        main([str(source), str(out), "--zarr-format", "4"])
    assert "invalid choice" in capsys.readouterr().err


def _ncdump_reads_zarr() -> bool:
    if not shutil.which("ncdump") or not shutil.which("nc-config"):
        return False
    return subprocess.run(["nc-config", "--has-nczarr"], capture_output=True, text=True).stdout.strip() == "yes"


@pytest.mark.skipif(not _ncdump_reads_zarr(), reason="needs netcdf-c tools built with NCZarr")
def test_netcdf_c_reads_the_store(source: Path, tmp_path: Path):
    # Uncompressed, because a netcdf-c without filter plugins cannot decode zlib chunks.
    store = convert_file(source, str(tmp_path / "out"), compression="none").dest
    dump = subprocess.run(
        ["ncdump", "-v", "air-temperature-ml,forecast_reference_time", f"file://{store}#mode=zarr,file"],
        capture_output=True,
        text=True,
    )
    assert dump.returncode == 0, dump.stderr
    assert "short air-temperature-ml(time, level, y, x)" in dump.stdout
    assert "air-temperature-ml:_FillValue = -9999s" in dump.stdout
    assert "forecast_reference_time = 1756807200 ;" in dump.stdout

    values = dump.stdout.split("air-temperature-ml =", 1)[1].split(";", 1)[0]
    actual = np.array([-9999 if v.strip() == "_" else int(v) for v in values.split(",")], dtype="i2")
    with netCDF4.Dataset(source) as nc:
        nc.set_auto_maskandscale(False)
        np.testing.assert_array_equal(actual, nc["air-temperature-ml"][:].ravel())


@pytest.mark.parametrize("compression", ["source", "zstd"])
def test_netcdf_c_reads_compressed_stores(source: Path, tmp_path: Path, compression: str):
    """With the netcdf-c inside the netCDF4 package, which brings its own filter plugins."""

    def url(store: str) -> str:
        return f"file://{store}#mode=zarr,file"

    try:
        netCDF4.Dataset(url(convert_file(source, str(tmp_path / "plain"), compression="none").dest)).close()
    except OSError:
        pytest.skip("the netcdf-c of the netCDF4 package is built without NCZarr")
    if compression == "zstd" and not netCDF4.__has_zstandard_support__:
        pytest.skip("the netcdf-c of the netCDF4 package is built without zstd")

    store = convert_file(source, str(tmp_path / "out"), compression=compression).dest
    with netCDF4.Dataset(url(store)) as got, netCDF4.Dataset(source) as want:
        got.set_auto_maskandscale(False)
        want.set_auto_maskandscale(False)
        assert set(got.variables) == set(want.variables)
        for name, expected in want.variables.items():
            if expected.dtype == "S1":
                # netcdf-c presents a char array of a store as a string; what matters are its attributes.
                assert got[name].grid_mapping_name == expected.grid_mapping_name
                continue
            assert_same_values(got[name][...], expected[...], name)
        assert got["level_name"].dtype is str and texts(got["level_name"][...]) == ["surface", "Zürich", ""]
        filters = got["air-temperature-ml"].filters()
        assert filters["shuffle"]
        if compression == "zstd":
            assert filters["zstd"] and filters["complevel"] == 3
        else:
            assert filters["zlib"] and filters["complevel"] == 1

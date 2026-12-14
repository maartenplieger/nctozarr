"""Shared by the tests: stores in either Zarr format, complete or not."""

import json
from pathlib import Path

import fsspec
import numpy as np

from nctozar.convert import complete_format


def completed(store: Path) -> int | None:
    """Zarr format of the complete store at `store`; None if it is missing or unfinished."""
    return complete_format(fsspec.filesystem("file"), str(store))


def make_incomplete(store: Path) -> None:
    """Undo the last step of writing `store`, as if the writer stopped just before it."""
    if (store / ".zmetadata").exists():
        (store / ".zmetadata").unlink()
    else:
        root = json.loads((store / "zarr.json").read_text())
        del root["consolidated_metadata"]
        (store / "zarr.json").write_text(json.dumps(root))


def texts(values) -> list[str]:
    """String values as text, however they are held: str, UTF-8 bytes or a numpy string type."""
    return [v.decode() if isinstance(v, bytes) else str(v) for v in np.asarray(values).ravel().tolist()]


def assert_same_values(actual, expected, name: str = "") -> None:
    """Compare the values of a variable in a store with those in its file; strings by their text."""
    actual, expected = np.asarray(actual), np.asarray(expected)
    if expected.dtype.kind in "OUT":
        assert texts(actual) == texts(expected), name
    else:
        np.testing.assert_array_equal(actual.reshape(expected.shape), expected, err_msg=name)

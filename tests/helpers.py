"""Shared by the tests: stores in either Zarr format, complete or not."""

import json
from pathlib import Path

import fsspec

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

"""What a writer hands on: one row per file it wrote, or chose not to write.

A writer's `written` port carries a receipt, so a later step (package_files, assert_rows) can be
wired after it and check what it wrote. The receipt names each file and says whether it was
written or skipped; it holds no size or checksum, which would change with the library that wrote
the file. package_files measures the files itself.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import Final

import polars as pl

WRITTEN_PORT: Final[str] = "written"
WRITTEN: Final[str] = "written"
SKIPPED: Final[str] = "skipped"
#: Not written this run, and last run's file at the same path was removed so it cannot stand in for it.
REMOVED: Final[str] = "removed"
RECEIPT_SCHEMA: Final[dict[str, pl.DataType]] = {"path": pl.String(), "status": pl.String()}


def receipt(files: Sequence[tuple[str | Path, str]]) -> pl.DataFrame:
    """A writer's receipt: each file's path, as the step was given it, and 'written' or 'skipped'."""
    return pl.DataFrame(
        {"path": [str(path) for path, _ in files], "status": [status for _, status in files]},
        schema=RECEIPT_SCHEMA,
    )

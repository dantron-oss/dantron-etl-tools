"""Writing one file per value of a column, shared by write_csv and write_excel.

The step's ``path`` holds one ``*``, such as ``out/partners/*.xlsx``, and each value of the column in
``file_name_from`` takes its place. Everything that could stop the write is checked before any file is
written or removed: each value as a file name, two values naming one file, each file's rows, and the
files already in the folder.

Why: docs/design/tools.md#one-file-per-value
"""

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Final

import polars as pl

from ..authoring import ConfigError, DataError, require_columns
from ._files import LOCK_FILE_START

FILE_NAME_FROM: Final[str] = "file_name_from"
CLEAR_MATCHING_FILES: Final[str] = "clear_matching_files"

#: Characters no file name may hold on the computers a file is sent to: folder separators, the ones
#: Windows refuses, and control characters.
_UNSAFE: Final[re.Pattern[str]] = re.compile(r'[/\\<>:"|?*\x00-\x1f]')
#: Names Windows keeps for devices, whatever ending follows them.
_DEVICE_NAMES: Final[frozenset[str]] = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}
)
#: The longest name a value may give, leaving room for the folder and ending on any computer.
MAX_NAME: Final[int] = 200


def check_path(tool: str, path: str, column: str | None) -> None:
    """Refuse a ``path`` and ``file_name_from`` that do not belong together, before anything is read.

    With a column, the file name in ``path`` must hold exactly one ``*`` and no other wildcard, and the
    folder none. Without one, ``path`` must hold no ``*``.
    """
    name = Path(path).name
    if column is None:
        if "*" in path:
            raise ConfigError(
                f"{tool}'s path '{path}' holds a '*', which stands for each value of a column. Name the "
                f"column in '{FILE_NAME_FROM}', or write the path without a '*'"
            )
        return
    if not column.strip():
        raise ConfigError(f"config field '{FILE_NAME_FROM}' names no column")
    if name.count("*") != 1 or "*" in str(Path(path).parent) or any(mark in path for mark in "?["):
        raise ConfigError(
            f"with '{FILE_NAME_FROM}', {tool}'s path must hold one '*' in the file name, standing for each "
            f"value of column {column!r}, such as 'out/partners/*.xlsx'; got '{path}'"
        )


def target(path: str, value: str) -> Path:
    """The file one value is written to: ``path`` with the value in place of its ``*``."""
    return Path(path).with_name(Path(path).name.replace("*", value))


def split(tool: str, frame: pl.DataFrame, column: str, path: str, port: str) -> list[tuple[str, Path, pl.DataFrame]]:
    """Each value of ``column`` with its file and its rows, in the order the values first appear.

    The rows keep their order, and leave ``column`` behind: it names the file and is not written into
    it. Refuses a missing or non-text column, a value that cannot be a file name, and two values that
    name the same file once capitals are ignored, as some computers ignore them.
    """
    require_columns(frame, [column], FILE_NAME_FROM, port)
    dtype = frame.schema[column]
    if dtype != pl.String:
        raise ConfigError(
            f"config field '{FILE_NAME_FROM}' names column {column!r}, which holds {dtype}, but a file name is "
            f"text. Make the name with a formula, for example concat([partner], '_', [period])"
        )
    _refuse_names_no_file_can_have(tool, frame, column)
    values = frame[column].unique(maintain_order=True).to_list()
    _refuse_names_that_differ_only_in_capitals(tool, values, column)
    parts = frame.partition_by(column, maintain_order=True, as_dict=True)
    return [(value, target(path, value), parts[(value,)].drop(column)) for value in values]


def _refuse_names_no_file_can_have(tool: str, frame: pl.DataFrame, column: str) -> None:
    """Refuse every row whose value cannot be a file name, saying why for the first of them."""
    reasons: list[tuple[str, pl.Expr]] = [
        ("is blank", pl.col(column).is_null() | (pl.col(column).str.strip_chars() == "")),
        ("holds '/', '\\', '<', '>', ':', '\"', '|', '?', '*' or a control character", pl.col(column).str.contains(_UNSAFE.pattern)),
        ("holds '..'", pl.col(column).str.contains("..", literal=True)),
        ("starts or ends with a space, or ends with a full stop", pl.col(column).str.contains(r"^\s|\s$|\.$")),
        (f"starts with '{LOCK_FILE_START}', as a spreadsheet's lock file does", pl.col(column).str.starts_with(LOCK_FILE_START)),
        ("is a name Windows keeps for a device, such as CON or LPT1", pl.col(column).str.to_lowercase().is_in(sorted(_DEVICE_NAMES))),
        (f"is longer than {MAX_NAME} characters", pl.col(column).str.len_chars() > MAX_NAME),
    ]
    for reason, test in reasons:
        offending = frame.filter(test.fill_null(False))
        if offending.height:
            shown = offending[column][0]
            raise DataError(
                f"{tool} refuses column {column!r} as file names: {shown!r} {reason}, so it cannot name a file "
                f"safely. Make the names in a step before this one",
                offending=offending,
                total=frame.height,
            )


def _refuse_names_that_differ_only_in_capitals(tool: str, values: Sequence[str], column: str) -> None:
    """Refuse two values that differ only in capitals: on Windows and macOS they are one file."""
    seen: dict[str, str] = {}
    for value in values:
        folded = value.casefold()
        if folded in seen:
            raise DataError(
                f"{tool} refuses column {column!r} as file names: {seen[folded]!r} and {value!r} differ only in "
                f"capitals, and on Windows and macOS they name one file, so the second would overwrite the "
                f"first. Make the names differ in a step before this one",
                offending=pl.DataFrame({column: [seen[folded], value]}),
                total=len(values),
            )
        seen[folded] = value


def check_folder(tool: str, path: str, written: Sequence[Path], overwrite: bool, clear: bool) -> None:
    """Refuse the files already in the folder that this run would leave behind or replace unasked.

    A file matching the path's pattern that this run does not write would sit beside this run's files
    as if it were one of them, so it is refused unless ``clear`` says to remove every matching file
    first. A file this run writes again needs ``overwrite`` (or ``clear``). A spreadsheet's lock file
    is always refused: someone has that workbook open.
    """
    folder = Path(path).parent
    if not folder.is_dir():
        raise ConfigError(
            f"{tool} cannot write to '{path}': the folder '{folder}' does not exist. Create the folder first, "
            f"or change config field 'path'"
        )
    present = matching(path)
    locked = sorted(found.name for found in present if found.name.startswith(LOCK_FILE_START))
    if locked:
        raise ConfigError(
            f"{tool} found {', '.join(map(repr, locked))} in '{folder}': a spreadsheet program leaves that "
            f"lock file while someone has the workbook open. Close it and run again"
        )
    if clear:
        return
    names = {found.name for found in written}
    leftover = sorted(found.name for found in present if found.name not in names)
    if leftover:
        shown = ", ".join(map(repr, leftover[:5])) + (f" and {len(leftover) - 5} more" if len(leftover) > 5 else "")
        raise ConfigError(
            f"{tool} refuses to write beside {shown} in '{folder}': they match '{Path(path).name}' but this run "
            f"does not write them, so they would look like part of this run. Move them, write to a new "
            f"folder, or add '{CLEAR_MATCHING_FILES}: true' to remove every matching file first"
        )
    again = sorted(found.name for found in present if found.name in names)
    if again and not overwrite:
        raise ConfigError(
            f"{tool} refuses to overwrite {', '.join(map(repr, again[:5]))} in '{folder}'. A flow that runs again "
            f"writes the same files again, so to replace them on every run, add 'overwrite: true'"
        )


def fits(path: str, file: str) -> bool:
    """Whether ``file`` is in the path's folder and its name fits the path's pattern."""
    before, after = Path(path).name.split("*", 1)
    name = Path(file).name
    return (
        Path(file).resolve().parent == Path(path).resolve().parent
        and name.startswith(before)
        and name.endswith(after)
        and len(name) > len(before) + len(after)
    )


def matching(path: str) -> list[Path]:
    """The files in the path's folder whose names fit its pattern, the ``*`` standing for any text."""
    folder = Path(path).parent
    if not folder.is_dir():
        return []
    return sorted(found for found in folder.iterdir() if found.is_file() and fits(path, str(found)))


def clear(path: str) -> None:
    """Remove every file matching the path's pattern. Called only after every check has passed."""
    for found in matching(path):
        found.unlink()

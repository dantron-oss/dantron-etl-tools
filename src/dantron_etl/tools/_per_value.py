"""Writing one file per value of a column, shared by write_csv and write_excel.

The step's ``path`` holds one ``*``, such as ``out/regions/*.xlsx``, and each value of the column in
``file_name_from`` takes its place. Everything that could stop the write is checked before any file is
written or removed: each value as a file name, two values naming one file, each file's rows, and the
files already in the folder.

Why: docs/design/tools.md#one-file-per-value
"""

import posixpath
import re
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, DataError, require_columns
from ._files import LOCK_FILE_START
from ._storage import delete_objects, is_remote, objects_in_folder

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
            f"value of column {column!r}, such as 'out/regions/*.xlsx'; got '{path}'"
        )


def target(path: str, value: str) -> Path:
    """The file one value is written to: ``path`` with the value in place of its ``*``."""
    return Path(named(path, value))


def named(path: str, value: str) -> str:
    """``path`` as the step was given it, with the value in place of its one ``*``, which is in the file
    name. Spelled as given, not as the computer spells it, so a receipt reads the same on every system."""
    return path.replace("*", value)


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
            f"text. Make the name with a formula, for example concat([region], '_', [period])"
        )
    _refuse_names_no_file_can_have(tool, frame, column)
    values = frame[column].unique(maintain_order=True).to_list()
    _refuse_names_that_differ_only_in_capitals(tool, values, column)
    parts = frame.partition_by(column, maintain_order=True, as_dict=True)
    return [(value, target(path, value), parts[(value,)].drop(column)) for value in values]


def refuse_unsafe_file_names(tool: str, frame: pl.DataFrame, column: str) -> None:
    """Refuse a value of ``column`` that cannot be a file name, and two that name one file once capitals are ignored.

    The same checks 'file_name_from' makes, for another tool that names files from a column.
    """
    _refuse_names_no_file_can_have(tool, frame, column)
    _refuse_names_that_differ_only_in_capitals(tool, frame[column].to_list(), column)


def _refuse_names_no_file_can_have(tool: str, frame: pl.DataFrame, column: str) -> None:
    """Refuse every row whose value cannot be a file name, saying why for the first of them."""
    reasons: list[tuple[str, pl.Expr]] = [
        ("is blank", pl.col(column).is_null() | (pl.col(column).str.strip_chars() == "")),
        ("holds '/', '\\', '<', '>', ':', '\"', '|', '?', '*' or a control character", pl.col(column).str.contains(_UNSAFE.pattern)),
        ("holds '..'", pl.col(column).str.contains("..", literal=True)),
        ("starts or ends with a space, or ends with a full stop", pl.col(column).str.contains(r"^\s|\s$|\.$")),
        ("starts with a full stop, which hides the file and keeps a pattern read from finding it", pl.col(column).str.starts_with(".")),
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
        folded = name_key(value)
        if folded in seen:
            raise DataError(
                f"{tool} refuses column {column!r} as file names: {seen[folded]!r} and {value!r} differ only in "
                f"capitals or in how an accent is written, and on Windows and macOS they name one file, so the "
                f"second would overwrite the first. Make the names differ in a step before this one",
                offending=pl.DataFrame({column: [seen[folded], value]}),
                total=len(values),
            )
        seen[folded] = value


def name_key(name: str) -> str:
    """A file name as a computer that ignores capitals and accent forms compares it."""
    return unicodedata.normalize("NFC", name).casefold()


def check_folder(
    tool: str, path: str, written: Sequence[Path], overwrite: bool, clear: bool, config: Mapping[str, Any] | None = None
) -> None:
    """Refuse what is already in the folder that this run would leave behind, replace unasked, or trip on.

    Names are compared as Windows and macOS compare them, ignoring capitals and accent forms. A file
    fitting the path's pattern that this run does not write would sit beside this run's files as if it
    were one of them, so it is refused unless ``clear`` says to remove every matching file first. A file
    this run writes again, with exactly its name, needs ``overwrite`` (or ``clear``). Refused always: a
    folder or a link where a file would be, which the write would fail on or follow out of the folder
    after other files were already written, and a spreadsheet's lock file, left while someone has a
    workbook open. In storage such as S3, ``config`` holds the sign-in, and the same rules hold for the
    objects directly in the address's folder.
    """
    if is_remote(path):
        _check_stored_folder(tool, path, [found.name for found in written], overwrite, clear, config or {})
        return
    folder = Path(path).parent
    if not folder.is_dir():
        raise ConfigError(
            f"{tool} cannot write to '{path}': the folder '{folder}' does not exist. Create the folder first, "
            f"or change config field 'path'"
        )
    present = matching(path)
    odd = sorted(found.name for found in present if found.is_symlink() or not found.is_file())
    if odd:
        raise ConfigError(
            f"{tool} found {', '.join(map(repr, odd))} in '{folder}', fitting '{Path(path).name}', which is a folder "
            f"or a link rather than a file. Nothing was written; move it out of the folder"
        )
    locked = _lock_files(folder, [found.name for found in present] + [found.name for found in written])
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


def _check_stored_folder(tool: str, path: str, written: Sequence[str], overwrite: bool, clear: bool, config: Mapping[str, Any]) -> None:
    """check_folder for an address in storage: the same refusals, in the same words, for the objects in its folder."""
    folder, pattern = posixpath.split(path)
    stored = [posixpath.basename(found.key) for found in objects_in_folder(tool, path, config)]
    present = [name for name in stored if _name_fits(pattern, name)]
    wanted = {name_key(LOCK_FILE_START + name) for name in [*present, *written]}
    wanted |= {name_key(LOCK_FILE_START + name[2:]) for name in [*present, *written]}
    locked = sorted(name for name in stored if name.startswith(LOCK_FILE_START) and name_key(name) in wanted)
    if locked:
        raise ConfigError(
            f"{tool} found {', '.join(map(repr, locked))} in '{folder}': a spreadsheet program leaves that "
            f"lock file while someone has the workbook open. Close it and run again"
        )
    if clear:
        return
    names = set(written)
    leftover = sorted(name for name in present if name not in names)
    if leftover:
        shown = ", ".join(map(repr, leftover[:5])) + (f" and {len(leftover) - 5} more" if len(leftover) > 5 else "")
        raise ConfigError(
            f"{tool} refuses to write beside {shown} in '{folder}': they match '{pattern}' but this run "
            f"does not write them, so they would look like part of this run. Move them, write to a new "
            f"folder, or add '{CLEAR_MATCHING_FILES}: true' to remove every matching file first"
        )
    again = sorted(name for name in present if name in names)
    if again and not overwrite:
        raise ConfigError(
            f"{tool} refuses to overwrite {', '.join(map(repr, again[:5]))} in '{folder}'. A flow that runs again "
            f"writes the same files again, so to replace them on every run, add 'overwrite: true'"
        )


def _name_fits(pattern: str, name: str) -> bool:
    """Whether a file name fits the one '*' in a path's file name, ignoring capitals."""
    before, after = (name_key(part) for part in pattern.split("*", 1))
    folded = name_key(name)
    return folded.startswith(before) and folded.endswith(after) and len(folded) > len(before) + len(after)


def _lock_files(folder: Path, names: Sequence[str]) -> list[str]:
    """The lock files in ``folder`` for any of ``names``: '~$' and the name, or the name less its first two letters."""
    wanted = {name_key(LOCK_FILE_START + name) for name in names} | {name_key(LOCK_FILE_START + name[2:]) for name in names}
    return sorted(
        found.name
        for found in folder.iterdir()
        if found.name.startswith(LOCK_FILE_START) and (name_key(found.name) in wanted)
    )


def fits(path: str, file: str) -> bool:
    """Whether ``file`` is in the path's folder and its name fits the path's pattern, ignoring capitals."""
    if is_remote(path) or is_remote(file):
        same_folder = posixpath.dirname(path) == posixpath.dirname(file)
        return same_folder and _name_fits(posixpath.basename(path), posixpath.basename(file))
    before, after = (name_key(part) for part in Path(path).name.split("*", 1))
    name = name_key(Path(file).name)
    return (
        Path(file).parent.resolve() == Path(path).parent.resolve()
        and name.startswith(before)
        and name.endswith(after)
        and len(name) > len(before) + len(after)
    )


def matching(path: str) -> list[Path]:
    """Everything in the path's folder whose name fits its pattern: files, and any folder or link to refuse."""
    folder = Path(path).parent
    if not folder.is_dir():
        return []
    return sorted(found for found in folder.iterdir() if fits(path, str(found)))


def clear(path: str, config: Mapping[str, Any] | None = None, tool: str = "the step") -> None:
    """Remove every file matching the path's pattern. Called only after every check has passed.

    In storage such as S3, ``config`` holds the sign-in, and every matching object in the folder is removed.
    """
    if is_remote(path):
        pattern = posixpath.basename(path)
        stored = objects_in_folder(tool, path, config or {})
        delete_objects(tool, path, [found.key for found in stored if _name_fits(pattern, posixpath.basename(found.key))], config or {})
        return
    for found in matching(path):
        if found.is_file() and not found.is_symlink():
            found.unlink()

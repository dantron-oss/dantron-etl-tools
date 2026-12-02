"""Writing one file per value of a column, shared by write_csv, write_excel and write_pdf.

The step's ``path`` holds one ``*``, such as ``out/regions/*.xlsx``, and each value of the column in
``file_name_from`` takes its place. Everything that could stop the write is checked before any file is
written or removed: each value as a file name, two values naming one file, each file's rows, and the
files already in the folder.

With ``file_name_port`` the column is read from that port alone, which must hold one row, and the step
writes one file named by its value. The other ports are written whole, and need not carry the column.

Why: docs/design/tools.md#one-file-per-value
"""

import posixpath
import re
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField, DataError, require_columns
from ._files import LOCK_FILE_START, MAKE_FOLDERS, refuse_a_file_in_the_way
from ._storage import delete_objects, is_remote, objects_in_folder

FILE_NAME_FROM: Final[str] = "file_name_from"
FILE_NAME_PORT: Final[str] = "file_name_port"
CLEAR_MATCHING_FILES: Final[str] = "clear_matching_files"
EXCEPT_MATCHING: Final[str] = "except_matching"

#: The note each writer's help gives 'except_matching'.
EXCEPT_MATCHING_NOTE: Final[str] = (
    "except_matching lists file names in the folder that fit 'path' but belong to someone else, such as "
    "['report_*_backup.xlsx'] beside 'out/report_*.xlsx'. They are never counted as left over and never "
    "removed by clear_matching_files. A value that would give such a name is refused before anything is "
    "written. Each entry is a file name with no folder and at most one '*', compared ignoring capitals."
)
#: The field help each writer gives 'except_matching'.
EXCEPT_MATCHING_HELP: Final[str] = (
    "Set it when another step, or a person, keeps files in the same folder whose names fit 'path', such "
    "as backups: path 'out/report_*.xlsx' with except_matching ['report_*_backup.xlsx']."
)

#: Characters no file name may hold on the computers a file is sent to: folder separators, the ones
#: Windows refuses, and control characters.
_UNSAFE: Final[re.Pattern[str]] = re.compile(r'[/\\<>:"|?*\x00-\x1f]')
#: Names Windows keeps for devices, whatever ending follows them.
_DEVICE_NAMES: Final[frozenset[str]] = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))}
)
#: The longest name a value may give, leaving room for the folder and ending on any computer.
MAX_NAME: Final[int] = 200


#: The note each writer's help gives 'file_name_port'.
FILE_NAME_PORT_NOTE: Final[str] = (
    "file_name_port names a port holding exactly one row, such as a period's one row; its 'file_name_from' "
    "column names the one file the step writes, in place of the '*' in 'path'. The other ports are written "
    "whole and need not carry that column. Zero rows or several are refused before anything is written. The "
    "name is checked as each name of file_name_from is, and the folder too: except_matching, "
    "clear_matching_files, a matching file this run does not write, and overwrite."
)
#: The field help each writer gives 'file_name_port'.
FILE_NAME_PORT_HELP: Final[str] = (
    "Set it to name one file after a value the rows do not carry, such as path 'out/ledger_*.csv' with "
    "file_name_from 'file_name' and file_name_port 'period', a port of one row."
)


def file_name_port_field() -> ConfigField:
    """The 'file_name_port' setting, the same on every writer that takes 'file_name_from'."""
    return ConfigField(
        type="string",
        description="With 'file_name_from': a port of exactly one row whose 'file_name_from' column names the one "
        "file this step writes. The other ports need not carry the column. Left out, the column is read from the "
        "rows written, one file per value.",
        non_empty=True,
    )


def check_file_name_port(tool: str, config: Mapping[str, Any], written_ports: Sequence[str] | None = None) -> None:
    """Refuse 'file_name_port' without 'file_name_from', and, where ``written_ports`` is given, one of them.

    write_csv and write_pdf read the name from a port of its own, so it may not be a port they write.
    write_excel may write the naming port as a tab too, so it passes None.
    """
    port = config.get(FILE_NAME_PORT)
    if port is None:
        return
    if config.get(FILE_NAME_FROM) is None:
        raise ConfigError(
            f"config field '{FILE_NAME_PORT}' names port {port!r}, but '{FILE_NAME_FROM}' names no column. Give the "
            f"column of {port!r} whose one value names the file, such as '{FILE_NAME_FROM}: file_name'"
        )
    if written_ports is not None and port in written_ports:
        raise ConfigError(
            f"config field '{FILE_NAME_PORT}' names port {port!r}, which {tool} also writes. The name comes from a "
            f"port of one row of its own; connect it to a port such as 'file_name'"
        )


def one_file_name(tool: str, frame: pl.DataFrame, column: str, port: str) -> str:
    """The value of ``column`` in the one row of ``port``, checked as a file name.

    Refuses a missing or non-text column, zero rows or several, and a value that cannot name a file.
    """
    require_columns(frame, [column], FILE_NAME_FROM, port)
    dtype = frame.schema[column]
    if dtype != pl.String:
        raise ConfigError(
            f"config field '{FILE_NAME_FROM}' names column {column!r} of port {port!r}, which holds {dtype}, but a "
            f"file name is text. Make the name with a formula, for example concat('ledger_', [period])"
        )
    if frame.height != 1:
        raise DataError(
            f"{tool} refuses port {port!r} in '{FILE_NAME_PORT}': it holds {frame.height:,} rows, and the file's name "
            f"is taken from exactly one. Nothing was written. Make it one row in a step before this one",
            offending=frame.head(5),
            total=frame.height,
        )
    _refuse_names_no_file_can_have(tool, frame, column)
    return frame[column][0]


def name_from_port(tool: str, frames: Mapping[str, pl.DataFrame], config: Mapping[str, Any]) -> str | None:
    """The one file name 'file_name_port' gives, or None when the step does not name one."""
    port = config.get(FILE_NAME_PORT)
    if port is None:
        return None
    return one_file_name(tool, frames[port], config[FILE_NAME_FROM], port)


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


def except_matching_field() -> ConfigField:
    """The 'except_matching' setting, the same on every writer that writes one file per value."""
    return ConfigField(
        type="array",
        description="With 'file_name_from': file names that fit 'path' but are not this step's, such as "
        "['report_*_backup.xlsx']. They are never counted as left over and never removed. Left out, every "
        "file that fits 'path' is this step's.",
        items=ConfigField(type="string", description="A file name, with at most one '*'.", non_empty=True),
    )


def check_except_matching(tool: str, path: str, config: Mapping[str, Any]) -> None:
    """Refuse 'except_matching' entries that cannot work, from the settings alone.

    Each entry is a file name with no folder and at most one '*'. It must fit some name the path's
    pattern fits, or it would leave out nothing, and it must not fit every one, or the step could
    write nothing. Without 'file_name_from' the path holds no '*', so there is nothing to leave out.
    """
    entries = config.get(EXCEPT_MATCHING)
    if entries is None:
        return
    if config.get(FILE_NAME_FROM) is None:
        raise ConfigError(
            f"config field '{EXCEPT_MATCHING}' is only used with '{FILE_NAME_FROM}': it names files that fit the "
            f"'*' in 'path' but are not this step's, and {tool}'s path '{path}' holds no '*'"
        )
    pattern = _pattern_of(path)
    before, after = (name_key(part) for part in pattern.split("*", 1))
    for entry in entries:
        if not entry.strip():
            raise ConfigError(f"config field '{EXCEPT_MATCHING}' holds a blank entry; give a file name such as 'report_*_backup.xlsx'")
        if "/" in entry or "\\" in entry:
            raise ConfigError(
                f"config field '{EXCEPT_MATCHING}' holds '{entry}', which names a folder. Give a file name only: "
                f"the files it leaves out are in the folder of 'path'"
            )
        if entry.count("*") > 1 or any(mark in entry for mark in "?["):
            raise ConfigError(
                f"config field '{EXCEPT_MATCHING}' holds '{entry}'; an entry may hold at most one '*' and no other "
                f"wildcard, such as 'report_*_backup.xlsx'"
            )
        if "*" not in entry:
            if not _name_fits(pattern, entry):
                raise ConfigError(
                    f"config field '{EXCEPT_MATCHING}' holds '{entry}', which does not fit '{pattern}', the files "
                    f"{tool} writes, so it would leave out nothing. Give a name that fits '{pattern}'"
                )
            continue
        first, last = (name_key(part) for part in entry.split("*", 1))
        overlaps = (before.startswith(first) or first.startswith(before)) and (after.endswith(last) or last.endswith(after))
        if not overlaps:
            raise ConfigError(
                f"config field '{EXCEPT_MATCHING}' holds '{entry}', which no name fitting '{pattern}', the files "
                f"{tool} writes, can fit, so it would leave out nothing. Give a pattern that fits some of them, "
                f"such as '{pattern.replace('*', '*_backup', 1)}'"
            )
        if before.startswith(first) and after.endswith(last):
            raise ConfigError(
                f"config field '{EXCEPT_MATCHING}' holds '{entry}', which every name fitting '{pattern}' fits, so "
                f"{tool} could write no file at all. Give a narrower pattern, or change 'path'"
            )


def excepted(entries: Sequence[str] | None, name: str) -> str | None:
    """The first 'except_matching' entry a file name fits, ignoring capitals, or None."""
    for entry in entries or ():
        if "*" in entry:
            if _name_fits(entry, name):
                return entry
        elif name_key(entry) == name_key(name):
            return entry
    return None


def _pattern_of(path: str) -> str:
    """The file name part of ``path``, the part that holds the '*'."""
    return posixpath.basename(path) if is_remote(path) else Path(path).name


def _refuse_names_said_not_to_be_ours(tool: str, path: str, written: Sequence[str], config: Mapping[str, Any]) -> None:
    """Refuse a value whose file name fits an 'except_matching' entry: the step said such a file is not its own."""
    entries = config.get(EXCEPT_MATCHING)
    if not entries:
        return
    before, after = _pattern_of(path).split("*", 1)
    clashing = [(name, entry) for name in written if (entry := excepted(entries, name)) is not None]
    if not clashing:
        return
    name, entry = clashing[0]
    value = name[len(before) : len(name) - len(after)]
    column = config.get(FILE_NAME_FROM) or FILE_NAME_FROM
    raise DataError(
        f"{tool} refuses value {value!r} of column {column!r}: it names the file '{name}', which fits '{entry}' in "
        f"'{EXCEPT_MATCHING}', so this step would write a file it said is not its own. Nothing was written. Change "
        f"the value in a step before this one, or the entry in '{EXCEPT_MATCHING}'",
        offending=pl.DataFrame({column: [name[len(before) : len(name) - len(after)] for name, _ in clashing]}),
        total=len(written),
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

    A file fitting an entry of 'except_matching' in ``config`` is not this step's: it is never counted,
    and a value that would write one is refused first.
    """
    config = config or {}
    _refuse_names_said_not_to_be_ours(tool, path, [found.name for found in written], config)
    if is_remote(path):
        _check_stored_folder(tool, path, [found.name for found in written], overwrite, clear, config)
        return
    folder = Path(path).parent
    if not folder.is_dir():
        if config.get(MAKE_FOLDERS):
            # Made just before the first write; nothing can be in a folder that is not there yet.
            refuse_a_file_in_the_way(tool, "path", path, folder)
            return
        raise ConfigError(
            f"{tool} cannot write to '{path}': the folder '{folder}' does not exist. Create the folder first, "
            f"or change config field 'path', or add '{MAKE_FOLDERS}: true' to make it"
        )
    present = matching(path, config.get(EXCEPT_MATCHING))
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
    entries = config.get(EXCEPT_MATCHING)
    present = [name for name in stored if _name_fits(pattern, name) and excepted(entries, name) is None]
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


def fits(path: str, file: str, entries: Sequence[str] | None = None) -> bool:
    """Whether ``file`` is in the path's folder and its name fits the path's pattern, ignoring capitals.

    A name fitting one of ``entries``, the step's 'except_matching', does not count: it is not the step's.
    """
    if is_remote(path) or is_remote(file):
        same_folder = posixpath.dirname(path) == posixpath.dirname(file)
        shown = posixpath.basename(file)
        return same_folder and _name_fits(posixpath.basename(path), shown) and excepted(entries, shown) is None
    before, after = (name_key(part) for part in Path(path).name.split("*", 1))
    name = name_key(Path(file).name)
    return (
        excepted(entries, Path(file).name) is None
        and Path(file).parent.resolve() == Path(path).parent.resolve()
        and name.startswith(before)
        and name.endswith(after)
        and len(name) > len(before) + len(after)
    )


def matching(path: str, entries: Sequence[str] | None = None) -> list[Path]:
    """Everything in the path's folder whose name fits its pattern: files, and any folder or link to refuse.

    A name fitting one of ``entries``, the step's 'except_matching', is left out: it is not the step's.
    """
    folder = Path(path).parent
    if not folder.is_dir():
        return []
    return sorted(found for found in folder.iterdir() if fits(path, str(found), entries))


def clear(path: str, config: Mapping[str, Any] | None = None, tool: str = "the step") -> None:
    """Remove every file matching the path's pattern. Called only after every check has passed.

    In storage such as S3, ``config`` holds the sign-in, and every matching object in the folder is removed.
    A file fitting an entry of 'except_matching' is left where it is.
    """
    entries = (config or {}).get(EXCEPT_MATCHING)
    if is_remote(path):
        pattern = posixpath.basename(path)
        stored = objects_in_folder(tool, path, config or {})
        ours = [
            found.key
            for found in stored
            if _name_fits(pattern, posixpath.basename(found.key)) and excepted(entries, posixpath.basename(found.key)) is None
        ]
        delete_objects(tool, path, ours, config or {})
        return
    for found in matching(path, entries):
        if found.is_file() and not found.is_symlink():
            found.unlink()

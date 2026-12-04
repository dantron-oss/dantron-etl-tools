"""The files a reader reads, taken from the rows of a port: the 'paths_from' setting.

'paths_from: {port: paths, column: path}' reads the file each row of port 'paths' names in its column
'path', in the rows' order, and stacks them as a pattern read does. Each value is one path, written as
list_files writes it: a file on this computer, an 's3://' address, or a file inside a zip archive
('in/2026-03.zip!ledger.xlsx'). So list_files, then filter, then a reader picks files by any rule. A
path is read as written, from the folder the run started in, as list_files lists it.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField, DataError, Ports, require_columns
from ._archives import check_archive_path, entry_bytes, entry_size, in_archive, split_archive
from ._files import LOCK_FILE_START
from ._reads_under import check_reads_under
from ._storage import address, is_remote, read_bytes, require_object

PATHS_FROM: Final[str] = "paths_from"


def paths_from_field() -> ConfigField:
    """The 'paths_from' setting: a port, and its text column holding one path per row."""
    return ConfigField(
        type="object",
        description="The files to read, one per row of an input port, such as the rows list_files gives after "
        "a filter. Every file is read, in the rows' order, and the rows are stacked. Give this, 'path' or "
        "'paths_matching'.",
        fields={
            "port": ConfigField(type="string", description="The input port.", required=True, non_empty=True),
            "column": ConfigField(
                type="string", description="The text column holding each file's path.", required=True, non_empty=True
            ),
        },
    )


#: What each reader's help says of 'paths_from'.
PATHS_FROM_FIELD_HELP: Final[str] = (
    "For example {port: paths, column: path}, with that port wired to list_files' rows after a filter."
)


def paths_from_notes(what: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    """The help notes on 'paths_from', for a reader whose files are ``what``, such as 'file' or 'workbook'.

    ``allow_empty`` says the reader has that setting, so a port with no rows may read no file.
    """
    no_rows = (
        (
            "A port with no rows is refused unless allow_empty: true. Then no file is read, and the table has no "
            "rows: the columns column_types lists, then file_column, typed as an empty file gives them. A note on "
            "the step says no file was read, as on a first run with nothing saved yet.",
        )
        if allow_empty
        else ()
    )
    return (
        f"paths_from reads the {what} each row of a port names, such as list_files' rows after a filter that "
        f"picks them by name. Each row holds one path, never a pattern: a {what} here, an s3:// address, or a "
        f"{what} inside a zip archive, as list_files writes them. They are read in the rows' order, each exactly "
        f"as naming it in 'path' would, and stacked as paths_matching stacks them.",
        f"With paths_from, file_column holds each path as the row wrote it. A path is read from the folder the run "
        f"started in, as list_files lists it. {'A' if allow_empty else 'No rows, a'} blank path, a path given twice "
        f"and a {what} that is not there are refused, naming them.",
        *no_rows,
    )


def no_files_note(config: Mapping[str, Any]) -> str:
    """The note on a step whose 'paths_from' port had no rows under allow_empty, so it read no file."""
    return (
        f"read no file: port {config[PATHS_FROM]['port']!r}, named in '{PATHS_FROM}', has no rows, and allow_empty: "
        "true gives a table with no rows"
    )


def paths_from_port(config: Mapping[str, Any]) -> tuple[str, ...]:
    """The port 'paths_from' names, for input_ports_for; none when it is left out or malformed."""
    setting = config.get(PATHS_FROM)
    port = setting.get("port") if isinstance(setting, Mapping) else None
    return (port,) if isinstance(port, str) and port else ()


def listed_paths(
    tool: str, inputs: Ports, config: Mapping[str, Any], endings: Sequence[str], *, allow_empty: bool | None = None
) -> list[str]:
    """The paths in the port 'paths_from' names, in row order, refusing any that cannot name one file to read.

    ``allow_empty`` is the reader's 'allow_empty' setting, or None for a reader without one. With it
    true, a port with no rows gives no paths; otherwise no rows is refused, and the refusal names
    allow_empty when the reader has it.

    Refused: a column that is missing or not text; no rows; a null or blank path; a path given twice;
    a pattern; a path that does not end as this tool's files do; a spreadsheet's lock file; a path
    inside an archive or in storage that cannot name one file; a path under none of the folders
    'reads_under' lists. Whether each file is there is asked
    later, by ``check_listed_files``.
    """
    setting = config[PATHS_FROM]
    port, column = setting["port"], setting["column"]
    frame = inputs[port]
    require_columns(frame, [column], f"{PATHS_FROM}.column", port)
    dtype = frame.schema[column]
    if dtype != pl.String:
        raise ConfigError(
            f"{tool} config field '{PATHS_FROM}' names column {column!r} of port {port!r}, which holds {dtype}, not "
            f"text; each row must hold a path, such as 'in/sales.xlsx'"
        )
    if frame.height == 0:
        if allow_empty:
            return []
        advice = (
            ", or set allow_empty: true where no file to read is a correct answer, such as a first run with nothing "
            "saved yet"
            if allow_empty is not None
            else ""
        )
        raise ConfigError(
            f"{tool} config field '{PATHS_FROM}' names port {port!r}, which has no rows, so there is no file to read. "
            f"A reader that reads nothing is refused, never read as no rows; check the step before it{advice}"
        )
    values = pl.col(column)
    blank = frame.filter(values.is_null() | (values.str.strip_chars() == ""))
    if blank.height:
        raise DataError(
            f"{tool} config field '{PATHS_FROM}' names column {column!r} of port {port!r}, which is null or blank on "
            f"{blank.height} row(s); a missing path cannot say which file to read. Drop those rows before this step",
            offending=blank,
            total=frame.height,
        )
    twice = frame.filter(values.is_duplicated())
    if twice.height:
        raise DataError(
            f"{tool} config field '{PATHS_FROM}' names column {column!r} of port {port!r}, which gives "
            f"{twice[column][0]!r} on more than one row. Reading a file twice would count its rows twice; drop the "
            f"repeats before this step, such as with remove_duplicates",
            offending=twice,
            total=frame.height,
        )
    paths: list[str] = frame[column].to_list()
    for path in paths:
        _check_one(tool, port, column, path, endings)
    check_reads_under(tool, config, PATHS_FROM, paths, port)
    return paths


def _check_one(tool: str, port: str, column: str, path: str, endings: Sequence[str]) -> None:
    """Refuse one path that cannot name one file this tool reads."""
    said = f"{tool} config field '{PATHS_FROM}' names column {column!r} of port {port!r}, which holds '{path}'"
    if "*" in path or "?" in path:
        raise ConfigError(
            f"{said}, a pattern. Each row names one file; list the files a pattern matches with list_files first, "
            f"or use 'paths_matching'"
        )
    check_archive_path(tool, PATHS_FROM, path)
    inside = split_archive(path)
    if is_remote(path if inside is None else inside[0]):
        address(tool, PATHS_FROM, path if inside is None else inside[0])
    named = inside[1] if inside is not None else path
    if not named.lower().endswith(tuple(endings)):
        raise ConfigError(f"{said}; {tool} reads only {' or '.join(endings)} files")
    name = named.replace("\\", "/").rsplit("/", 1)[-1]
    if name.startswith(LOCK_FILE_START):
        raise ConfigError(
            f"{said}. A name starting '{LOCK_FILE_START}' is the lock file a spreadsheet program leaves while someone "
            f"has the workbook open, not data. Close the workbook, and drop that row before this step"
        )


def check_listed_files(tool: str, paths: Sequence[str], config: Mapping[str, Any], *, refuse_empty: bool) -> None:
    """Refuse a listed file that is not there, and, with ``refuse_empty``, one holding no bytes.

    A file on this computer also is refused when a spreadsheet's lock file sits beside it.
    """
    for path in paths:
        if in_archive(path):
            size = entry_size(tool, PATHS_FROM, path, config)
        elif is_remote(path):
            size = require_object(tool, PATHS_FROM, path, config)
        else:
            found = Path(path)
            if not found.is_file():
                raise ConfigError(
                    f"{tool} found no file at '{path}', named in config field '{PATHS_FROM}'. Each row must name a "
                    f"file that is there"
                )
            for lock in (LOCK_FILE_START + found.name, LOCK_FILE_START + found.name[2:]):
                if (found.parent / lock).exists():
                    raise ConfigError(
                        f"{tool} found '{lock}' beside '{path}', named in config field '{PATHS_FROM}'. A name starting "
                        f"'{LOCK_FILE_START}' is the lock file a spreadsheet program leaves while someone has the "
                        f"workbook open. Close the workbook and run again"
                    )
            size = found.stat().st_size
        if refuse_empty and size == 0:
            raise ConfigError(f"{tool} found no bytes in '{path}', named in config field '{PATHS_FROM}'")


def path_bytes(tool: str, path: str, config: Mapping[str, Any]) -> bytes:
    """The bytes of the one file ``path`` names: inside an archive, in storage, or on this computer."""
    if in_archive(path):
        return entry_bytes(tool, PATHS_FROM, path, config)
    if is_remote(path):
        return read_bytes(tool, PATHS_FROM, path, config)
    return Path(path).read_bytes()

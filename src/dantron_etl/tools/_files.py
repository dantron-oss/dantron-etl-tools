"""Checks about files on disk, shared by the tools that read and write them."""

import glob
import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePath
from typing import Final

import polars as pl

from ..authoring import SCRATCH_TOKEN, ConfigError, ConfigField, DataError, FileRead, check_output_column
from ._storage import is_remote

_QUOTE_CHAR: Final[str] = '"'
_FORBIDDEN_DELIMITERS: Final[frozenset[str]] = frozenset({_QUOTE_CHAR, "\n", "\r"})


def validate_delimiter(delimiter: str) -> None:
    """Refuse a delimiter that is not exactly one character, or that is the quote or a line ending."""
    if len(delimiter) != 1:
        raise ConfigError(f"config field 'delimiter' must be exactly one character, got {delimiter!r}")
    if delimiter in _FORBIDDEN_DELIMITERS:
        raise ConfigError(
            f"config field 'delimiter' may not be {delimiter!r}: it is the quote character or a line ending"
        )


def require_file_to_read(tool: str, path: str) -> None:
    """Refuse a path with no file at it, naming the path."""
    if not Path(path).is_file():
        raise ConfigError(f"{tool} found no file at '{path}'")


#: The setting that makes a writer's missing folder, and any folder above it, just before it writes.
MAKE_FOLDERS: Final[str] = "make_folders"

#: The field help each writer gives 'make_folders'.
MAKE_FOLDERS_HELP: Final[str] = (
    "Set it when the folder changes from run to run, such as 'out/2026-01/', so no script has to make it first."
)


def make_folders_field(field: str = "path") -> ConfigField:
    """The 'make_folders' setting of a step that writes into the folder of ``field``."""
    return ConfigField(
        type="boolean",
        description=f"Set true to make the folder '{field}' goes in, and any folder above it, when it is missing. "
        "It is made only after every check has passed, just before the first file is written. Left out, a "
        "missing folder stops the run.",
        default=False,
    )


def require_output_folder(tool: str, path: str, make: bool = False) -> None:
    """Refuse a path whose folder is not there, so the run does not fail at its last step.

    With ``make`` (the step's 'make_folders'), a missing folder is made later, just before the first
    write; only a file standing where a folder must go is refused now.

    A path still holding the ``{scratch}`` token names the folder the catalog checker opens for a
    worked example. That folder does not exist until the example runs, so it is not checked here.
    Storage such as S3 has no folders to make, so an address there is not checked either.
    """
    if SCRATCH_TOKEN in path or is_remote(path):
        return
    folder = Path(path).parent
    if folder.is_dir():
        return
    if make:
        refuse_a_file_in_the_way(tool, "path", path, folder)
        return
    raise ConfigError(
        f"{tool} cannot write to '{path}': the folder '{folder}' does not exist. Create the "
        f"folder first, or change config field 'path', or add '{MAKE_FOLDERS}: true' to make it"
    )


def refuse_a_file_in_the_way(tool: str, field: str, value: str, folder: Path) -> None:
    """Refuse a folder that cannot be made because a file stands where it, or a folder above it, must go."""
    for place in (folder, *folder.parents):
        if place.is_dir():
            return
        if place.exists() or place.is_symlink():
            raise ConfigError(
                f"{tool} cannot make the folder '{folder}' for config field '{field}' ('{value}'): '{place}' is a "
                f"file, not a folder. Move that file, or change '{field}'"
            )


def make_output_folder(path: str, config: Mapping[str, object]) -> None:
    """Make the folder ``path`` goes in, and any folder above it, when the step says 'make_folders'.

    Called just before a file is written, so a step refused for any reason leaves no folder behind.
    An address in storage needs no folder, so nothing is made for it.
    """
    if config.get(MAKE_FOLDERS) and not is_remote(path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)


def refuse_to_overwrite(tool: str, path: str, field: str, allowed: bool) -> None:
    """Refuse a file already at ``path`` unless the step says, in ``field``, that it may be replaced.

    An address in storage is asked about later, in validate_inputs, by refuse_to_overwrite_object:
    the settings are checked without reaching the network.
    """
    if not is_remote(path) and Path(path).exists() and not allowed:
        raise ConfigError(
            f"{tool} refuses to overwrite the file already at '{path}'. A flow that runs again "
            f"writes the same file again, so to replace it on every run, add '{field}: true' to "
            f"this step's config"
        )


# ---------------------------------------------------------------------------
# Several files read by a pattern
# ---------------------------------------------------------------------------

#: The characters that make a path a pattern.
_WILDCARDS: Final[frozenset[str]] = frozenset("*?[")
#: The start of the lock file a spreadsheet program leaves beside a workbook someone has open.
LOCK_FILE_START: Final[str] = "~$"


def is_pattern(path: str) -> bool:
    """Whether ``path`` holds a wildcard, so it names files by a pattern."""
    return any(character in _WILDCARDS for character in path)


def check_pattern(tool: str, field: str, pattern: str, endings: Sequence[str]) -> None:
    """Refuse a pattern with no wildcard, or one whose files cannot end as this tool reads them."""
    if not is_pattern(pattern):
        raise ConfigError(
            f"config field '{field}' is '{pattern}', which has no '*' or '?', so it names one file. Use "
            f"'path' for one file, or put a '*' where the names differ, as in 'in/sales_*.xlsx'"
        )
    if not pattern.lower().endswith(tuple(endings)):
        raise ConfigError(
            f"{tool} reads only {' or '.join(endings)} files, so config field '{field}' must end in one of "
            f"those; got '{pattern}'"
        )


def matching_files(tool: str, field: str, pattern: str, *, recursive: bool = False) -> list[tuple[str, Path]]:
    """The files ``pattern`` matches, each with the name it is shown by, in name order. Refuses none.

    The name is the file's path from the pattern's fixed folder, so ``in/*.csv`` shows ``june.csv`` and
    ``in/*/report.csv`` shows ``june/report.csv``. Names are put in order character by character, so the
    order is the same on every computer. A spreadsheet's lock file (``~$name.xlsx``), left beside a
    workbook someone has open, is refused: it is not data, and reading round it would hide that the
    workbook may be mid-edit. With ``recursive``, ``**`` takes in any number of folders; a file it
    reaches twice is listed once. The readers leave it off.
    """
    hits = dict.fromkeys(glob.glob(pattern, recursive=recursive))
    found = sorted(
        (_shown(pattern, Path(hit)), Path(hit)) for hit in hits if Path(hit).is_file()
    )
    if not found:
        raise ConfigError(
            f"{tool} found no file matching config field '{field}' pattern '{pattern}'. A pattern that "
            f"matches nothing is refused, never read as no rows"
        )
    locked = [name for name, path in found if path.name.startswith(LOCK_FILE_START)]
    # The lock file of an open workbook is '~$' and its name, or its name less the first two letters.
    for name, path in found:
        for lock in (LOCK_FILE_START + path.name, LOCK_FILE_START + path.name[2:]):
            if (path.parent / lock).exists() and lock not in locked:
                locked.append(lock)
    if locked:
        raise ConfigError(
            f"{tool} found {', '.join(repr(name) for name in locked)} beside the files '{pattern}' matches. A name "
            f"starting '{LOCK_FILE_START}' is the lock file a spreadsheet program leaves while someone has the "
            f"workbook open. Close the workbook and run again"
        )
    return found


def _shown(pattern: str, path: Path) -> str:
    """``path`` from the pattern's fixed folder: the folders before the first part holding a wildcard."""
    parts = PurePath(pattern).parts
    fixed = next((index for index, part in enumerate(parts) if is_pattern(part)), len(parts) - 1)
    return path.relative_to(Path(*parts[:fixed])).as_posix() if fixed else path.as_posix()


def file_read(name: str, data: bytes, rows: int) -> FileRead:
    """What a saved run records about one file read: its name, the SHA-256 of its bytes, and its rows."""
    return FileRead(name=name, sha256=hashlib.sha256(data).hexdigest(), rows=rows)


def stacked_files(tool: str, frames: Sequence[tuple[str, pl.DataFrame]], column: str) -> pl.DataFrame:
    """The frames read from several files, one under the other in the order given, with ``column`` naming each file.

    Every file must have the same columns as the first; a file that differs is refused, naming it and
    the columns. A column takes one type: a file where it is empty takes the others' type, whole and
    decimal figures become decimal, and any other difference is refused, naming the two files.
    """
    first_name, first = frames[0]
    for name, frame in frames[1:]:
        missing = [item for item in first.columns if item not in frame.columns]
        extra = [item for item in frame.columns if item not in first.columns]
        if missing or extra:
            said = "; ".join(
                part
                for part in (
                    f"it lacks {', '.join(map(repr, missing))}" if missing else "",
                    f"it has {', '.join(map(repr, extra))} as well" if extra else "",
                )
                if part
            )
            raise DataError(
                f"{tool} refuses file {name!r}: its columns differ from those of {first_name!r}, the first file "
                f"matched; {said}. Files read by one pattern must all have the same columns",
                offending=pl.DataFrame({"file": [first_name, name], "columns": [", ".join(first.columns), ", ".join(frame.columns)]}),
                total=len(frames),
            )
    types = {item: stacked_type(tool, item, frames, "file") for item in first.columns}
    for item, dtype in types.items():
        if dtype.is_float():
            _refuse_whole_numbers_a_float_would_change(tool, item, frames)
    return pl.concat(
        [
            frame.select(*[pl.col(item).cast(types[item]) for item in first.columns], pl.lit(name, dtype=pl.String).alias(column))
            for name, frame in frames
        ],
        how="vertical",
    )


def stacked_type(tool: str, column: str, frames: Sequence[tuple[str, pl.DataFrame]], what: str) -> pl.DataType:
    """The one type ``column`` takes once every frame is stacked, or a refusal naming two that disagree.

    ``what`` says what each frame is read from, "sheet" or "file". A frame where the column holds no
    values says nothing about its type, so it is left out. Whole and fractional figures together become
    fractional figures. Anything else that differs is refused.
    """
    present = [(name, frame[column]) for name, frame in frames if column in frame.columns]
    typed = [(name, values.dtype) for name, values in present if values.null_count() < values.len()]
    if not typed:
        return present[0][1].dtype
    first_name, first_type = typed[0]
    if all(dtype == first_type for _, dtype in typed):
        return first_type
    if all(dtype.is_numeric() and not isinstance(dtype, pl.Decimal) for _, dtype in typed):
        return pl.Float64 if any(dtype.is_float() for _, dtype in typed) else pl.Int64
    other_name, other_type = next((name, dtype) for name, dtype in typed if dtype != first_type)
    raise ConfigError(
        f"{tool} cannot stack column {column!r}: {what} {first_name!r} holds it as {first_type} and "
        f"{what} {other_name!r} holds it as {other_type}; converting one to the other would change what "
        f"every later step compares it with"
    )


def _refuse_whole_numbers_a_float_would_change(tool: str, column: str, frames: Sequence[tuple[str, pl.DataFrame]]) -> None:
    """Refuse stacking whole numbers with decimals when a whole number is past what a float holds exactly."""
    for name, frame in frames:
        values = frame[column]
        if not values.dtype.is_integer():
            continue
        past = frame.filter(values.abs() > 2**53)
        if past.height:
            raise DataError(
                f"{tool} refuses column {column!r}: it holds whole numbers in file {name!r} and decimals in "
                f"another, so it would become decimal, and {past[column][0]} is too large for a decimal to "
                f"hold exactly. Read the column as String or Decimal with column_types",
                offending=past,
                total=frame.height,
            )


#: The settings that say which file or files a reader reads. A step gives exactly one.
SOURCE_FIELDS: Final[tuple[str, ...]] = ("path", "paths_matching", "paths_from")


def check_source_fields(tool: str, config: Mapping[str, object], endings: Sequence[str]) -> str:
    """Refuse a reader's settings that give none or several of SOURCE_FIELDS, or a misplaced 'file_column'.

    Returns the one given. 'file_column' is required with 'paths_matching' or 'paths_from', which
    read several files, and refused with 'path'.
    """
    given = [field for field in SOURCE_FIELDS if config.get(field) is not None]
    column = config.get("file_column")
    if len(given) != 1:
        said = f"{' and '.join(repr(field) for field in given)} were" if given else "none was"
        raise ConfigError(
            f"{tool} needs exactly one of config fields 'path', 'paths_matching' and 'paths_from', but {said} given"
        )
    if given[0] == "path":
        if column is not None:
            raise ConfigError(
                f"config field 'file_column' names {column!r}, but it is only used with 'paths_matching' or "
                f"'paths_from'; one file needs no column saying which file it is"
            )
        return "path"
    if given[0] == "paths_matching":
        check_pattern(tool, "paths_matching", str(config["paths_matching"]), endings)
    if column is None:
        raise ConfigError(
            f"config field 'file_column' is required with '{given[0]}': without it, rows from different "
            "files cannot be told apart"
        )
    check_output_column(pl.DataFrame(), str(column), "file_column", replace=None)
    return given[0]

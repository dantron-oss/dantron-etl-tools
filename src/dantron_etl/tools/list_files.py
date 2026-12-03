"""ListFiles: make a table of the files a pattern matches, one row each, without reading them.

It starts a table, like read_csv, but from a folder listing: each file's path, name, folder, size
and when it was last changed. A later step can check the list, pick from it, or name the files.
The patterns can also come from a port, one per row, and a pattern that matched nothing is listed
on the `unmatched` port.
"""

import glob
import io
import os
import posixpath
import zipfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import (
    REGISTRY,
    ConfigError,
    ConfigField,
    DataError,
    Ports,
    ToolHelp,
    WorkedExample,
    require_columns,
    scratch_path,
)
from ._archives import (
    archive_of,
    check_archive_settings,
    entries_matching,
    in_archive,
    matching_entries,
    split_archive,
)
from ._files import matching_files
from ._reads_under import READS_UNDER, READS_UNDER_FIELD_HELP, check_reads_under, check_reads_under_setting, reads_under_field, reads_under_note
from ._storage import (
    STORAGE_NOTES,
    check_addresses,
    is_remote,
    matching_objects,
    objects_matching,
    storage_field_help,
    storage_settings,
)

_SCHEMA: Final[dict[str, pl.DataType]] = {
    "path": pl.String(),
    "name": pl.String(),
    "folder": pl.String(),
    "bytes": pl.Int64(),
    "modified": pl.Datetime("us", "UTC"),
}
_WILDCARDS: Final[str] = "*?["
#: The column of the patterns port that holds each pattern.
PATTERN_COLUMN: Final[str] = "pattern"


class ListFiles:
    """Make the `rows` port from the files the patterns match: one row per file, in name order.

    The pattern is `paths_matching`, or each row of the port `patterns_from` names. `unmatched` holds
    the patterns that matched no file.
    """

    name = "list_files"
    description = "Make a table of the files a pattern matches: path, name, folder, size and when each changed."
    # It starts a table, like the read tools; with 'patterns_from' it reads its patterns from a port.
    category = "input"
    input_ports = ()
    output_ports = ("rows", "unmatched")

    def input_ports_for(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        """The port 'patterns_from' names, or none when the pattern is 'paths_matching'."""
        port = config.get("patterns_from")
        return (port,) if isinstance(port, str) and port else ()

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "paths_matching": ConfigField(
                type="string",
                description="The files to list, as a pattern where '*' stands for any characters, such as "
                "'out/2026-11/*.xlsx' or 'inbox/*/statement.pdf'. '**' crosses folders. Give this or "
                "'patterns_from'.",
                required=False,
                non_empty=True,
            ),
            "patterns_from": ConfigField(
                type="string",
                description="The name of an input port whose rows each hold a pattern, in a text column "
                "'pattern'. Every other column of a row is copied onto each file it matches. Give this "
                "or 'paths_matching'.",
                required=False,
                non_empty=True,
            ),
            READS_UNDER: reads_under_field("patterns_from"),
            "allow_empty": ConfigField(
                type="boolean",
                description="Set true to give no rows when nothing matches. Left out, that stops the run.",
                default=False,
            ),
            **storage_settings(writes=False),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use list_files to see which files are in a folder before a step relies on them: to check "
                "that every partner's statement was made, to count them, or to feed their paths to "
                "package_files. `rows` has one row per file the pattern matches, in name order: 'path' "
                "(the pattern's folder as written, then the file), 'name', 'folder' (the folder under the "
                "pattern's own, or empty for a file directly in it), 'bytes' and 'modified'. No file is "
                "read. With 'patterns_from', each row of that port is a pattern, and its other columns "
                "follow on each file it matches. `unmatched` lists the patterns that matched no file."
            ),
            examples=(_listing_example(), _patterns_example(), _archive_example()),
            notes=(
                "A pattern that matches nothing stops the run unless allow_empty: true, because an empty "
                "list looks like a quiet month even when a step upstream failed.",
                "Folders are not listed, only files. The order is by name, character by character, so it "
                "is the same on every computer.",
                "'modified' is when the file last changed, in UTC, to the second. It comes from the disk, "
                "not the data, so the same flow run twice can list different times. Compare it, or leave "
                "it out with select_columns before a report.",
                "A spreadsheet's lock file ('~$' and a name) beside the files stops the run, as it does "
                "for a read: the workbook may be open and half-edited.",
                "Only '*', '?' and '[...]' are wildcards. '*' does not cross into other folders; write "
                "'in/*/report.csv' to look one folder down. '**' as a whole part of the path takes in "
                "any number of folders, none included: 'out/**/*.pdf' lists every PDF under 'out'. "
                "'folder' then holds the folders under the pattern's own, such as 'A/2026'.",
                "Give exactly one of 'paths_matching' and 'patterns_from'.",
                "With 'patterns_from', the port must have a text column 'pattern'. Its other columns "
                "follow each file, after the file's own; one named like a file column, such as 'path', "
                "is refused. Files come in the order of the pattern rows, and in name order within one. "
                "A file two patterns match is listed once for each.",
                "With 'patterns_from', a pattern that matches nothing is not an error: its row goes to "
                "`unmatched`, all its columns kept, and the run goes on. Only when no pattern matches "
                "any file does the run stop, unless allow_empty: true. A pattern that is null or blank "
                "stops the run.",
                reads_under_note("patterns_from", "patterns"),
                "With 'paths_matching', `unmatched` is empty when the pattern matches, and holds the "
                "pattern in a column 'pattern' when it matches nothing under allow_empty: true.",
                "A pattern in S3, such as 's3://bucket/out/*/2026-11.pdf', lists the objects under it the same "
                "way: '*' stays within one folder of the key and '**' crosses folders. 'modified' is when the "
                "object was last stored. A pattern in 'patterns_from' may be an 's3://' address too.",
                "A pattern can look inside zip archives: 'sent/*.zip!*.xlsx' lists each .xlsx file in each archive, "
                "without unpacking. 'path' is the archive, '!', and the path inside; 'folder' is the archive (and the "
                "folder inside it); 'bytes' is the unpacked size; 'modified' is the date the archive stores, read as UTC.",
                *STORAGE_NOTES,
            ),
            field_help={
                "paths_matching": "For example 'out/${rules.period}/*.pdf' for this period's documents.",
                "patterns_from": "For example 'patterns', with that port wired to a table of patterns and "
                "the partner each one belongs to.",
                READS_UNDER: READS_UNDER_FIELD_HELP,
                "allow_empty": "Set true where no file is a normal outcome, such as an inbox with nothing new.",
                **storage_field_help(writes=False),
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse a step that names neither or both of 'paths_matching' and 'patterns_from'."""
        given = [name for name in ("paths_matching", "patterns_from") if config.get(name) is not None]
        if len(given) != 1:
            said = "both were" if given else "neither was"
            raise ConfigError(f"list_files needs exactly one of config fields 'paths_matching' and 'patterns_from', but {said} given")
        check_reads_under_setting("list_files", config, "patterns_from", config.get("patterns_from") is not None)
        # A pattern on the port may be an address, so a sign-in setting is not refused as unused there.
        check_addresses("list_files", config, ("paths_matching",), any_address=config.get("patterns_from") is not None)
        check_archive_settings("list_files", config, reads=("paths_matching",))

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        if config.get("patterns_from") is not None:
            _check_patterns_port(inputs[config["patterns_from"]], config["patterns_from"])
        _listing(inputs, config)

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        rows, unmatched = _listing(inputs, config)
        return Ports({"rows": rows, "unmatched": unmatched})


def _check_patterns_port(patterns: pl.DataFrame, port: str) -> None:
    """Refuse a patterns port with no text column 'pattern', or with a column that would hide a file column."""
    require_columns(patterns, [PATTERN_COLUMN], "patterns_from", port)
    dtype = patterns.schema[PATTERN_COLUMN]
    if dtype != pl.String:
        raise ConfigError(
            f"config field 'patterns_from' names port {port!r}, whose column {PATTERN_COLUMN!r} holds {dtype}, "
            f"not text; each pattern is a path such as 'out/*.pdf'"
        )
    clash = [column for column in patterns.columns if column in _SCHEMA]
    if clash:
        raise ConfigError(
            f"config field 'patterns_from' names port {port!r}, which has a column {clash[0]!r}; its columns are "
            f"copied onto each file row, which has a column {clash[0]!r} of its own. Rename it before this step"
        )


def _listing(inputs: Ports, config: Mapping[str, Any]) -> tuple[pl.DataFrame, pl.DataFrame]:
    """The files the patterns match, and the patterns that matched none, or a refusal when none matched."""
    if config.get("patterns_from") is None:
        pattern = config["paths_matching"]
        found = _files(pattern, "paths_matching", config)
        if not found and not config["allow_empty"]:
            # Refuses, naming the pattern.
            if in_archive(pattern):
                matching_entries("list_files", "paths_matching", pattern, config, recursive=True)
            if is_remote(pattern):
                matching_objects("list_files", "paths_matching", pattern, config, recursive=True)
            matching_files("list_files", "paths_matching", pattern, recursive=True)
        unmatched = pl.DataFrame({PATTERN_COLUMN: [] if found else [pattern]}, schema={PATTERN_COLUMN: pl.String})
        return _file_rows(pattern, found, "paths_matching"), unmatched

    port = config["patterns_from"]
    patterns = inputs[port]
    blank = patterns.filter(pl.col(PATTERN_COLUMN).is_null() | (pl.col(PATTERN_COLUMN).str.strip_chars() == ""))
    if blank.height:
        raise DataError(
            f"config field 'patterns_from' names port {port!r}, and column {PATTERN_COLUMN!r} is null or blank on "
            f"some rows; a missing pattern cannot say which files to list. Fill or drop those rows before this step",
            offending=blank,
            total=patterns.height,
        )
    # Before any folder is listed: every pattern must lie under a folder 'reads_under' lists.
    check_reads_under("list_files", config, "patterns_from", patterns[PATTERN_COLUMN].to_list(), port)
    carried = [column for column in patterns.columns if column != PATTERN_COLUMN]
    pieces, matched = [], []
    for index, pattern in enumerate(patterns[PATTERN_COLUMN].to_list()):
        found = _files(pattern, "patterns_from", config)
        matched.append(bool(found))
        if found:
            files = _file_rows(pattern, found, "patterns_from")
            # The pattern row's other columns, repeated for each file it matched.
            copied = patterns.select(pl.col(carried).gather([index] * files.height))
            pieces.append(pl.concat([files, copied], how="horizontal"))
    if not any(matched) and not config["allow_empty"]:
        shown = ", ".join(repr(one) for one in patterns[PATTERN_COLUMN].head(3).to_list()) or "none"
        raise ConfigError(
            f"list_files found no file matching any of the {patterns.height} patterns on port {port!r} (config field "
            f"'patterns_from'); the first are: {shown}. Nothing matching at all is refused, never read as no rows. "
            f"Set allow_empty: true where that is a normal outcome"
        )
    empty = pl.DataFrame(schema={**_SCHEMA, **patterns.select(carried).schema})
    rows = pl.concat(pieces, how="vertical") if pieces else empty
    unmatched = patterns.filter(~pl.Series(matched, dtype=pl.Boolean)) if patterns.height else patterns
    return rows, unmatched


def _files(pattern: str, field: str, config: Mapping[str, Any]) -> list[tuple[str, str, int, datetime | None]]:
    """The files one pattern matches, or none; '**' crosses folders.

    Each is the name it is shown by from the pattern's folder, its own name, its size, and when it
    last changed, in UTC to the second. A file on this computer is found as matching_files finds it,
    an object in storage as objects_matching finds it, and a file inside an archive as entries_matching
    finds it: its name is the archive's, '!', then its path inside the archive.
    """
    _fixed_folder(archive_of(pattern), field)
    if in_archive(pattern):
        return [
            (one.shown, one.name, one.size, one.modified)
            for one in entries_matching("list_files", field, pattern, config, recursive=True)
        ]
    if is_remote(pattern):
        return [
            (shown, posixpath.basename(one.key), one.size, one.modified)
            for shown, one in objects_matching("list_files", field, pattern, config, recursive=True)
        ]
    if not any(Path(hit).is_file() for hit in glob.glob(pattern, recursive=True)):
        return []
    found = []
    for shown, path in matching_files("list_files", field, pattern, recursive=True):
        status = path.stat()
        found.append((shown, path.name, status.st_size, datetime.fromtimestamp(int(status.st_mtime), tz=timezone.utc)))
    return found


def _file_rows(pattern: str, found: list[tuple[str, str, int, datetime | None]], field: str) -> pl.DataFrame:
    """One row per file found, in the order given: its path as written, name, folder, size and time."""
    prefix = _fixed_folder(archive_of(pattern), field)
    rows = []
    for shown, name, size, modified in found:
        folder = posixpath.dirname(shown)
        inside = split_archive(shown)
        if inside is not None:
            # The archive holds the file as a folder would: '2026-01.zip', or '2026-01.zip!reports' below its top.
            archive, entry = inside
            folder = f"{archive}!{posixpath.dirname(entry)}" if "/" in entry else archive
        rows.append(
            {
                "path": f"{prefix}/{shown}" if prefix else shown,
                "name": name,
                "folder": folder or None,
                "bytes": size,
                "modified": modified,
            }
        )
    return pl.DataFrame(rows, schema=_SCHEMA, orient="row") if rows else pl.DataFrame(schema=_SCHEMA)


def _fixed_folder(pattern: str, field: str) -> str:
    """The pattern's folder as written, up to the separator before its first wildcard; '' if it has none.

    Kept as written, not as the computer spells it, so a listing reads the same on every system.
    """
    first = min((pattern.find(mark) for mark in _WILDCARDS if mark in pattern), default=len(pattern))
    cut = max(pattern.rfind("/", 0, first), pattern.rfind("\\", 0, first))
    if cut < 0:
        return ""
    if cut == 0:
        raise ConfigError(f"list_files refuses '{field}' pattern {pattern!r}, which lists the top of the disk; name a folder")
    return pattern[:cut]


_EXAMPLE_FILES: Final[tuple[tuple[str, bytes], ...]] = (
    ("statements/A/2026-11.pdf", b"%PDF-1.4 a"),
    ("statements/B/2026-11.pdf", b"%PDF-1.4 bb"),
    ("statements/B/notes.txt", b"not a statement"),
)
#: 2026-12-01 09:30:00 UTC, as seconds since 1970.
_EXAMPLE_TIME: Final[int] = 1796117400


@contextmanager
def _example_files() -> Iterator[None]:
    """Write the example's files into its scratch folder, each marked as changed at one fixed time."""
    for name, data in _EXAMPLE_FILES:
        target = scratch_path(f"{{scratch}}/{name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        os.utime(target, (_EXAMPLE_TIME, _EXAMPLE_TIME))
    yield


def _listing_example() -> WorkedExample:
    when = datetime.fromtimestamp(_EXAMPLE_TIME, tz=timezone.utc)
    outputs = Ports(
        {
            "rows": pl.DataFrame(
                {
                    "path": ["{scratch}/statements/A/2026-11.pdf", "{scratch}/statements/B/2026-11.pdf"],
                    "name": ["2026-11.pdf", "2026-11.pdf"],
                    "folder": ["A", "B"],
                    "bytes": [10, 11],
                    "modified": [when, when],
                },
                schema=_SCHEMA,
            ),
            "unmatched": pl.DataFrame(schema={"pattern": pl.String}),
        }
    )
    return WorkedExample(
        scenario="list this month's statement in each partner's folder",
        configuration={"paths_matching": "{scratch}/statements/*/2026-11.pdf"},
        explanation="Each partner has a folder, and the '*' takes in each one. The notes file does not match the "
        "pattern, so it is not listed. 'folder' names the partner's folder.",
        inputs=Ports({}),
        outputs=outputs,
        check_row_order=True,
        setup=_example_files,
    )


_PATTERN_FILES: Final[tuple[tuple[str, bytes], ...]] = (
    ("out/2026-11/Extracts_A/ledger.csv", b"a,b"),
    ("out/2026-11/Extracts_A/detail/lines.csv", b"a,b,c"),
    ("out/2026-11/Extracts_B/ledger.csv", b"a"),
)


@contextmanager
def _pattern_files() -> Iterator[None]:
    """Write the patterns example's files into its scratch folder, each changed at one fixed time."""
    for name, data in _PATTERN_FILES:
        target = scratch_path(f"{{scratch}}/{name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        os.utime(target, (_EXAMPLE_TIME, _EXAMPLE_TIME))
    yield


def _patterns_example() -> WorkedExample:
    when = datetime.fromtimestamp(_EXAMPLE_TIME, tz=timezone.utc)
    patterns = pl.DataFrame(
        {
            "pattern": ["{scratch}/out/2026-11/Extracts_*/**", "{scratch}/out/2026-11/Late_*.pdf"],
            "item": ["extracts", "late notices"],
        }
    )
    rows = pl.DataFrame(
        {
            "path": [
                "{scratch}/out/2026-11/Extracts_A/detail/lines.csv",
                "{scratch}/out/2026-11/Extracts_A/ledger.csv",
                "{scratch}/out/2026-11/Extracts_B/ledger.csv",
            ],
            "name": ["lines.csv", "ledger.csv", "ledger.csv"],
            "folder": ["Extracts_A/detail", "Extracts_A", "Extracts_B"],
            "bytes": [5, 3, 1],
            "modified": [when, when, when],
            "item": ["extracts", "extracts", "extracts"],
        },
        schema={**_SCHEMA, "item": pl.String()},
    )
    return WorkedExample(
        scenario="check every expected file of the month, with the patterns in a table",
        configuration={"patterns_from": "patterns", "reads_under": ["{scratch}/out"]},
        explanation="The first pattern's '**' takes in every folder under each Extracts_ folder, so it lists three "
        "files, each carrying its row's 'item'. No late notice was made, so the second pattern goes to "
        "`unmatched` and the run goes on. Both patterns lie under 'out', the folder reads_under names; a row "
        "pointing anywhere else would stop the run before anything is listed.",
        inputs=Ports({"patterns": patterns}),
        outputs=Ports({"rows": rows, "unmatched": patterns.slice(1, 1)}),
        check_row_order=True,
        setup=_pattern_files,
    )


#: Two months' deliveries, each a zip archive: one with the ledger at its top, one in a folder inside it.
_ARCHIVES: Final[tuple[tuple[str, tuple[tuple[str, bytes], ...]], ...]] = (
    ("sent/2026-01.zip", (("ledger.csv", b"account,amount\n4000,1234.56\n"), ("notes.txt", b"sent by Partner A"))),
    ("sent/2026-02.zip", (("reports/", b""), ("reports/ledger.csv", b"account,amount\n"))),
)


@contextmanager
def _archive_files() -> Iterator[None]:
    """Write the archive example's zip files into its scratch folder, each file inside dated at one fixed time."""
    stamp = datetime.fromtimestamp(_EXAMPLE_TIME, tz=timezone.utc).timetuple()[:6]
    for name, members in _ARCHIVES:
        packed = io.BytesIO()
        with zipfile.ZipFile(packed, "w") as archive:
            for member, data in members:
                archive.writestr(zipfile.ZipInfo(member, date_time=stamp), data)
        target = scratch_path(f"{{scratch}}/{name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(packed.getvalue())
    yield


def _archive_example() -> WorkedExample:
    when = datetime.fromtimestamp(_EXAMPLE_TIME, tz=timezone.utc)
    rows = pl.DataFrame(
        {
            "path": ["{scratch}/sent/2026-01.zip!ledger.csv", "{scratch}/sent/2026-02.zip!reports/ledger.csv"],
            "name": ["ledger.csv", "ledger.csv"],
            "folder": ["2026-01.zip", "2026-02.zip!reports"],
            "bytes": [28, 15],
            "modified": [when, when],
        },
        schema=_SCHEMA,
    )
    return WorkedExample(
        scenario="list the ledger inside each month's zip archive, without unpacking it",
        configuration={"paths_matching": "{scratch}/sent/*.zip!**/ledger.csv"},
        explanation="The part before '!' matches the archives; the part after matches the files inside each. '**' "
        "takes in any folder inside, none included, so the ledger at the top of one archive and the one in "
        "'reports' are both listed. The notes file and the folder entry are not.",
        inputs=Ports({}),
        outputs=Ports({"rows": rows, "unmatched": pl.DataFrame(schema={"pattern": pl.String})}),
        check_row_order=True,
        setup=_archive_files,
    )


REGISTRY.register(ListFiles())

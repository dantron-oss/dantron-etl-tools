"""ReadCsv: read a delimited text file into one frame, working out each column's type.

Types are worked out from the whole file and corrected per column with `column_types`. A value that
will not convert, or a line with the wrong number of fields, stops the run. A blank field is null.
An exact `Decimal` is never worked out; it is read only where `column_types` names it.

Why: docs/design/tools.md#read_csv
"""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..column_types import DECLARED_TYPES
from ..authoring import (
    REGISTRY,
    SCRATCH_TOKEN,
    ConfigError,
    ConfigField,
    FileRead,
    Ports,
    ToolHelp,
    WorkedExample,
    check_output_column,
    scratch_path,
)
from ._archives import archive_note, check_archive_settings, entry_bytes, entry_size, in_archive, matching_entries
from ._csv_text import csv_frame
from ._declared_types import validate_column_types
from ._storage import (
    STORAGE_NOTES,
    check_addresses,
    storage_field_help,
    is_remote,
    matching_objects,
    object_address,
    read_bytes,
    require_object,
    storage_settings,
)
from ._files import (
    check_source_fields,
    file_read,
    matching_files,
    require_file_to_read,
    stacked_files,
    validate_delimiter,
)
from ._reads_under import READS_UNDER, READS_UNDER_FIELD_HELP, check_reads_under_setting, reads_under_field, reads_under_note
from ._paths_from import (
    PATHS_FROM,
    PATHS_FROM_FIELD_HELP,
    check_listed_files,
    listed_paths,
    path_bytes,
    paths_from_field,
    paths_from_notes,
    paths_from_port,
)
from ._picked_columns import (
    COLUMNS,
    MISSING_COLUMNS,
    MISSING_EVERYWHERE,
    Picked,
    check_columns_settings,
    columns_field,
    columns_notes,
    filled,
    kept,
    missing_columns_field,
    missing_everywhere_field,
    missing_everywhere_note,
)

_ACCEPTED_EXTENSIONS: Final[tuple[str, ...]] = (".csv", ".tsv")

# The encodings accepted. A closed list, so a typo is refused at load, not as a decoding failure.
_DECLARED_ENCODINGS: Final[tuple[str, ...]] = (
    "utf8",
    "utf-8",
    "utf-8-sig",
    "latin1",
    "latin-1",
    "iso-8859-1",
    "cp1252",
    "windows-1252",
    "ascii",
    "utf-16",
    "utf-16-le",
    "utf-16-be",
)

_EXAMPLE_PATH: Final[str] = f"{SCRATCH_TOKEN}/rows.csv"


class ReadCsv:
    """Read one delimited text file onto the `rows` port, types worked out then corrected."""

    name = "read_csv"
    description = "Read a CSV or other delimited text file into a table."
    category = "input"
    # Empty: with 'paths_from' the port holding the paths is named in the settings, through input_ports_for.
    input_ports = ()
    output_ports = ("rows",)

    def input_ports_for(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        """The port 'paths_from' names, or none."""
        return paths_from_port(config)

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "path": ConfigField(
                type="string",
                description="The file to read. It must end in .csv or .tsv. Give this, 'paths_matching' or "
                "'paths_from'.",
                required=False,
                default=None,
                non_empty=True,
                file_path=True,
            ),
            "paths_matching": ConfigField(
                type="string",
                description="A pattern instead of one file, such as 'in/bank_*.csv': every file it matches "
                "is read, in name order, and the rows are stacked.",
                required=False,
                default=None,
                non_empty=True,
                file_path=True,
            ),
            PATHS_FROM: paths_from_field(),
            READS_UNDER: reads_under_field(PATHS_FROM),
            "file_column": ConfigField(
                type="string",
                description="With 'paths_matching' or 'paths_from': the name of a column saying which file each row "
                "came from.",
                required=False,
                default=None,
            ),
            COLUMNS: columns_field("file"),
            MISSING_COLUMNS: missing_columns_field(),
            MISSING_EVERYWHERE: missing_everywhere_field(),
            "delimiter": ConfigField(
                type="string",
                description="The character between fields. Left out, a comma.",
                default=",",
            ),
            "encoding": ConfigField(
                type="string",
                description="The text encoding the file was saved in. Left out, UTF-8.",
                default="utf8",
                enum=_DECLARED_ENCODINGS,
            ),
            "has_header": ConfigField(
                type="boolean",
                description="Whether the first line (after skip_rows) holds the column names.",
                default=True,
            ),
            "skip_rows": ConfigField(
                type="integer",
                description="How many lines to skip before the header, or before the data without one.",
                default=0,
            ),
            "column_types": ConfigField(
                type="array",
                description="Columns whose worked-out type is wrong, with the type they should be.",
                required=False,
                items=ConfigField(
                    type="object",
                    description="One column: its name, its type, and for dates how it is written.",
                    fields={
                        "column": ConfigField(
                            type="string",
                            description="The column name from the header, such as 'zip'.",
                            required=True,
                            non_empty=True,
                        ),
                        "type": ConfigField(
                            type="string",
                            description="The type, such as 'String', 'Int64', 'Float64', 'Decimal' or 'Date'.",
                            required=True,
                            enum=DECLARED_TYPES,
                        ),
                        "places": ConfigField(
                            type="integer",
                            description="Only with type 'Decimal', and required there: the digits "
                            "after the point, from 0 to 38, such as 2.",
                        ),
                        "format": ConfigField(
                            type="string",
                            description="For a date or time: how it is written, such as '%d/%m/%Y'. Left out, a Date reads "
                            "2026-11-30; a Datetime 2026-11-30, 2026-11-30 14:05 or 2026-11-30T14:05:09.5; a Time "
                            "14:05 or 14:05:09.5.",
                            required=False,
                            non_empty=True,
                        ),
                    },
                ),
            ),
            **storage_settings(writes=False),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use read_csv to start a flow from a .csv or .tsv file. The whole file is read to work "
                "out each column's type: whole numbers, decimals, true/false, or text. Dates stay text, "
                "because a file cannot say which order its digits are in; name them in 'column_types' "
                "with their format. The rows go to `rows`."
            ),
            examples=(_reads_a_file_example(),),
            notes=(
                "Types are worked out from the whole file, not a sample, so a column's type does not "
                "depend on where an odd value sits.",
                "'column_types' corrects only the columns you list; every other column is read as it "
                "would be without it. A column listed twice is refused, and so is one not in the header.",
                "A value that will not convert to its listed type stops the run, naming the column, the "
                "value and the type. It never becomes a silent null.",
                "With no 'format', a Datetime reads 2026-11-30 (its midnight), or that date then 'T' or a "
                "space and 14:05, 14:05:09 or 14:05:09.5; a Time reads 14:05, 14:05:09 or 14:05:09.5. A "
                "fraction is cut to six digits. Text with a time zone, such as 'Z' or '+02:00', stops the "
                "run. cast_columns reads exactly the same text.",
                "A column that would be read as numbers stops the run when a number would change a "
                "value: a leading zero (02134) or a whole number too big for 64 bits.",
                "Settle that in 'column_types': String keeps it as written, Int64 or Float64 reads it "
                "as a number anyway.",
                "A column is read as an exact Decimal only when 'column_types' says so, with its "
                "'places'; figures are otherwise Float64. Each value must be written as plain digits, "
                "with an optional point and minus sign, and fit the places: 1.005 does not fit 2 places "
                "and stops the run. A blank field is null.",
                "A line with more or fewer fields than the header stops the run, naming the line. It is "
                "never padded or cut.",
                "A blank field is null, never empty text. A blank line is a row of nulls, not skipped, "
                "because write_csv writes a row of nulls that way.",
                "A header with a blank or repeated name is refused. Without a header, columns are named "
                "column_1, column_2 and so on.",
                "The encoding is a fact about the file. A byte order mark is accepted and dropped. Bytes "
                "that are invalid in the stated encoding are refused, never read lossily.",
                "An empty file, or one with nothing left after 'skip_rows', is refused.",
                "paths_matching reads every file a pattern matches, such as 'in/bank_*.csv'. '*' stands "
                "for any characters in a name, '?' for one. Each file is read exactly as naming it in "
                "'path' would, with the same settings.",
                "A pattern that matches no file is refused, never read as no rows. Files are read in "
                "name order, character by character, so the order is the same on every computer.",
                "Every file must have the same columns, in any order; a file that differs is refused, "
                "naming it. A column empty in one file takes the others' type, whole numbers and "
                "decimals together become decimals, and any other difference is refused.",
                "file_column holds each file's name from the pattern's folder, such as 'bank_june.csv'. "
                "The saved run records each file's name, rows and SHA-256 hash, so it says exactly "
                "which version of each file the figures came from.",
                "A name starting '~$', the lock file a spreadsheet program leaves while a file is open, "
                "is refused rather than skipped.",
                *columns_notes("file"),
                missing_everywhere_note("file"),
                "With 'columns', column_types may name only listed columns. A file lacking a column column_types "
                "names is filled with blanks of that type under fill_blank.",
                *paths_from_notes("file"),
                reads_under_note(PATHS_FROM, "paths"),
                archive_note(".csv"),
                *STORAGE_NOTES,
            ),
            field_help={
                "path": "For example 'data/orders.csv' or 's3://example-bucket/in/orders.csv'. It must end in .csv or .tsv.",
                "paths_matching": "For example 'inbox/bank_*.csv'. It must end in .csv or .tsv.",
                PATHS_FROM: PATHS_FROM_FIELD_HELP,
                READS_UNDER: READS_UNDER_FIELD_HELP,
                "file_column": "For example 'file'. It is added after the other columns.",
                COLUMNS: "For example [invoice, amount], to read those two columns from files that hold more.",
                MISSING_COLUMNS: "For example fill_blank, when a file made by hand may lack a column the others have.",
                "delimiter": "For example ';' or a tab. One character.",
                MISSING_EVERYWHERE: "For example fill_blank, when every file read may predate a column added later.",
                "encoding": "For example 'cp1252' for a file saved by older Windows programs.",
                "column_types": "For example [{column: zip, type: String}, {column: price, type: Decimal, "
                "places: 2}, {column: ordered_on, type: Date, format: '%d/%m/%Y'}].",
                "skip_rows": "For example 2, to skip two title lines above the header. Not negative.",
                **storage_field_help(writes=False),
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse the wrong extension, a bad delimiter, a negative skip, and a bad column_types list."""
        # A path on the port may be an address, so a sign-in setting is not refused as unused there.
        check_addresses("read_csv", config, ("path", "paths_matching"), any_address=config.get(PATHS_FROM) is not None)
        check_archive_settings("read_csv", config, reads=("path", "paths_matching"))
        check_reads_under_setting("read_csv", config, PATHS_FROM, config.get(PATHS_FROM) is not None)
        if check_source_fields("read_csv", config, _ACCEPTED_EXTENSIONS) == "path":
            path = config["path"]
            if not path.lower().endswith(_ACCEPTED_EXTENSIONS):
                raise ConfigError(f"read_csv only reads {' or '.join(_ACCEPTED_EXTENSIONS)} files; got path '{path}'")
        validate_delimiter(config["delimiter"])
        if config["skip_rows"] < 0:
            raise ConfigError(f"config field 'skip_rows' must not be negative, got {config['skip_rows']}")
        validate_column_types("read_csv", config["column_types"] or [])
        check_columns_settings("read_csv", config, added=("file_column",))

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse a file that is missing or empty, or a pattern matching none, before the run starts."""
        if config.get(PATHS_FROM) is not None:
            paths = listed_paths("read_csv", inputs, config, _ACCEPTED_EXTENSIONS)
            check_listed_files("read_csv", paths, config, refuse_empty=True)
            return
        pattern = config.get("paths_matching")
        if in_archive(pattern):
            for one in matching_entries("read_csv", "paths_matching", pattern, config):
                if one.size == 0:
                    raise ConfigError(f"read_csv found no bytes in '{one.shown}', matched by '{pattern}'")
            return
        if in_archive(config.get("path")):
            if entry_size("read_csv", "path", config["path"], config) == 0:
                raise ConfigError(f"read_csv found no bytes in '{config['path']}'")
            return
        if is_remote(pattern):
            for name, found in matching_objects("read_csv", "paths_matching", pattern, config):
                if found.size == 0:
                    raise ConfigError(f"read_csv found no bytes in '{name}', matched by '{pattern}'")
            return
        if is_remote(config.get("path")):
            if require_object("read_csv", "path", config["path"], config) == 0:
                raise ConfigError(f"read_csv found no bytes in '{config['path']}'")
            return
        if config.get("paths_matching") is not None:
            for name, path in matching_files("read_csv", "paths_matching", config["paths_matching"]):
                if path.stat().st_size == 0:
                    raise ConfigError(f"read_csv found no bytes in '{name}', matched by '{config['paths_matching']}'")
            return
        require_file_to_read("read_csv", config["path"])
        path = Path(config["path"])
        if path.stat().st_size == 0:
            raise ConfigError(f"read_csv found no bytes in '{config['path']}'")

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        wanted = config.get(COLUMNS)
        if config.get("path") is not None:
            path = config["path"]
            data = _bytes(path, config)
            ((_, rows),) = filled("read_csv", [(path, *kept(csv_frame("read_csv", data, path, config), wanted))], wanted, config)
            return Ports({"rows": rows})
        picked: list[Picked] = []
        files: list[FileRead] = []
        for name, source in _sources(inputs, config):
            data = source()
            frame, lacking = kept(csv_frame("read_csv", data, name, config), wanted)
            check_output_column(frame, config["file_column"], "file_column", replace=None)
            picked.append((name, frame, lacking))
            files.append(file_read(name, data, frame.height))
        frames = filled("read_csv", picked, wanted, config)
        return Ports({"rows": stacked_files("read_csv", frames, config["file_column"])}, files_read=files)


def _sources(inputs: Ports, config: Mapping[str, Any]) -> list[tuple[str, Callable[[], bytes]]]:
    """Each file to read, by the name it is shown by, with a way to read its bytes.

    The files the pattern in 'paths_matching' matches, in name order, or the files 'paths_from' names,
    in row order, each shown by its path as the row wrote it.
    """
    if config.get(PATHS_FROM) is not None:
        return [
            (path, lambda path=path: path_bytes("read_csv", path, config))
            for path in listed_paths("read_csv", inputs, config, _ACCEPTED_EXTENSIONS)
        ]
    pattern = config["paths_matching"]
    if in_archive(pattern):
        return [(one.shown, one.read) for one in matching_entries("read_csv", "paths_matching", pattern, config)]
    if is_remote(pattern):
        found = matching_objects("read_csv", "paths_matching", pattern, config)
        return [
            (name, lambda key=one.key: read_bytes("read_csv", "paths_matching", object_address(pattern, key), config))
            for name, one in found
        ]
    return [(name, path.read_bytes) for name, path in matching_files("read_csv", "paths_matching", pattern)]


def _bytes(path: str, config: Mapping[str, Any]) -> bytes:
    """The bytes of the one file at 'path': inside an archive, in storage, or on this computer."""
    if in_archive(path):
        return entry_bytes("read_csv", "path", path, config)
    return read_bytes("read_csv", "path", path, config) if is_remote(path) else Path(path).read_bytes()


@contextmanager
def _example_file_setup() -> Iterator[None]:
    """Write the small file the example reads into the example's scratch folder."""
    target = scratch_path(_EXAMPLE_PATH)
    target.write_bytes(b"key,label\n1,first\n2,second\n")
    yield


def _reads_a_file_example() -> WorkedExample:
    outputs = Ports({"rows": pl.DataFrame({"key": [1, 2], "label": ["first", "second"]})})
    return WorkedExample(
        scenario="read a small file",
        configuration={"path": _EXAMPLE_PATH},
        explanation="Each column's type is worked out from the whole file: 'key' is a whole number and 'label' is "
        "text.",
        inputs=Ports({}),
        outputs=outputs,
        check_row_order=True,
        setup=_example_file_setup,
    )


REGISTRY.register(ReadCsv())

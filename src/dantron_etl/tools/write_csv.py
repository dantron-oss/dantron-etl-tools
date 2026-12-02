"""WriteCsv: write one frame to one delimited text file, and pass the same rows on.

UTF-8, line feeds, a header row. A null and empty text are both written as an empty field. An empty
frame stops the run unless `allow_empty`. A file already at `path` needs `overwrite`. With
`file_name_from` it writes one file per value, or, with `file_name_port`, one file named from a port of
one row. `make_folders` makes a missing folder just before writing.

Why: docs/design/tools.md#write_csv
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import (
    REGISTRY,
    SCRATCH_TOKEN,
    ConfigError,
    ConfigField,
    DataError,
    Ports,
    ToolHelp,
    WorkedExample,
    scratch_path,
)
from ._archives import check_archive_settings
from ._file_access import OWNER_ONLY_NOTE, PERMISSIONS, opened_for_writing, permissions_field, refuse_owner_only_on_windows
from ._files import MAKE_FOLDERS, MAKE_FOLDERS_HELP, make_folders_field, refuse_to_overwrite, require_output_folder, validate_delimiter
from ._receipts import WRITTEN, WRITTEN_PORT, receipt
from ._per_value import (
    CLEAR_MATCHING_FILES,
    EXCEPT_MATCHING,
    EXCEPT_MATCHING_HELP,
    EXCEPT_MATCHING_NOTE,
    FILE_NAME_FROM,
    FILE_NAME_PORT,
    FILE_NAME_PORT_HELP,
    FILE_NAME_PORT_NOTE,
    check_except_matching,
    check_file_name_port,
    check_folder,
    check_path,
    clear,
    except_matching_field,
    file_name_port_field,
    name_from_port,
    named,
    split,
    target,
)
from ._storage import (
    STORAGE_WRITE_NOTES,
    check_addresses,
    is_remote,
    refuse_to_overwrite_object,
    storage_field_help,
    storage_settings,
)

_ACCEPTED_EXTENSIONS: Final[tuple[str, ...]] = (".csv", ".tsv")

_PLAIN_PATH: Final[str] = f"{SCRATCH_TOKEN}/plain.csv"
_OVERWRITE_PATH: Final[str] = f"{SCRATCH_TOKEN}/overwrite.csv"
_PER_REGION_PATH: Final[str] = f"{SCRATCH_TOKEN}/report_*.csv"
_NAMED_BY_PORT_PATH: Final[str] = f"{SCRATCH_TOKEN}/2026-01/ledger_*.csv"


class WriteCsv:
    """Write `rows` to one delimited text file, and pass the same rows on."""

    name = "write_csv"
    description = "Write a table to a CSV file."
    category = "output"
    # Empty: 'rows', and the port 'file_name_port' names, through input_ports_for.
    input_ports = ()
    output_ports = ("rows", WRITTEN_PORT)

    def input_ports_for(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        """'rows', then the port 'file_name_port' names, if any. A malformed one is skipped; the config check refuses it."""
        port = config.get(FILE_NAME_PORT)
        return ("rows", port) if isinstance(port, str) and port and port != "rows" else ("rows",)

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "path": ConfigField(
                type="string",
                description="The file to write. It must end in .csv or .tsv.",
                required=True,
                non_empty=True,
                file_path=True,
            ),
            "delimiter": ConfigField(
                type="string",
                description="The character between fields. Left out, a comma.",
                default=",",
                non_empty=True,
            ),
            "overwrite": ConfigField(
                type="boolean",
                description="Set true to allow replacing a file already at 'path'.",
                default=False,
            ),
            PERMISSIONS: permissions_field("each file"),
            "allow_empty": ConfigField(
                type="boolean",
                description="Set true to write a table with no rows as a file with only the header.",
                default=False,
            ),
            FILE_NAME_FROM: ConfigField(
                type="string",
                description="Write one file per value of this column: each value takes the place of the "
                "'*' in 'path'. Left out, one file.",
                required=False,
                default=None,
            ),
            CLEAR_MATCHING_FILES: ConfigField(
                type="boolean",
                description="With 'file_name_from': remove every file matching 'path' before writing. Left "
                "out, a matching file this run does not write stops the run.",
                default=False,
            ),
            FILE_NAME_PORT: file_name_port_field(),
            EXCEPT_MATCHING: except_matching_field(),
            MAKE_FOLDERS: make_folders_field(),
            **storage_settings(writes=True),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use write_csv to deliver a table as a CSV file: a header row, then every row of data. "
                "The same rows also pass on through `rows`, so the flow can continue after it."
            ),
            examples=(_plain_write_example(), _overwrite_example(), _one_file_per_report_example(), _named_by_port_example()),
            notes=(
                OWNER_ONLY_NOTE,
                "A file already at 'path' is refused unless 'overwrite' is true. 'overwrite: true' with "
                "no file there is fine.",
                "The file is UTF-8 with no byte order mark, and lines end with a line feed. Neither can "
                "be changed: unlike reading, writing chooses rather than discovers.",
                "A null and empty text are both written as an empty field, and read_csv reads both back "
                "as null. That difference is lost.",
                "A value containing the delimiter, a quote or a line break is wrapped in quotes, with "
                "inner quotes doubled. Other values are not quoted.",
                "Whole numbers and Decimal values are written digit for digit, a Decimal with every "
                "place it holds (58.899000 at 6 places); text has no limit to round them to. Read "
                "back, the column is Float64 unless read_csv's column_types says Decimal.",
                "A List, Struct or Duration column is refused rather than turned into text.",
                "A table with no rows stops the run unless 'allow_empty' is true, because an empty file "
                "caused by a failure upstream looks like a quiet month.",
                "Allowed, an empty table is written as a header-only file, so the delivery is visibly "
                "empty, not missing.",
                "The folder must already exist, unless make_folders is true: then it, and any folder above "
                "it, is made after every check has passed, just before the file is opened. All checks "
                "happen first, so a refusal leaves no half-written file and no new folder.",
                "file_name_from writes one file per value of a text column, the value taking the place "
                "of the '*' in 'path': 'out/reports/*.csv' and the value 'Acme_2026-06' give "
                "'out/reports/Acme_2026-06.csv'. The column names the file and is not written into it.",
                "Each file holds its value's rows in the order they arrived. A value that cannot name a "
                "file safely is refused before anything is written: a blank, '/', '\\', '..', a "
                "character Windows refuses, a space at either end or a full stop at the end, a device "
                "name such as CON, or more than 200 characters.",
                "Two values that differ only in capitals are refused: on Windows and macOS they are one "
                "file, and the second would overwrite the first.",
                "A file in the folder matching 'path' that this run does not write stops the run, since it "
                "would look like part of this run. clear_matching_files: true removes every matching "
                "file first. A file this run writes again needs overwrite: true.",
                EXCEPT_MATCHING_NOTE,
                "With file_name_from, a table with no rows writes no file, and needs allow_empty.",
                FILE_NAME_PORT_NOTE,
                "With file_name_port, 'rows' is written whole, any 'file_name_from' column in it included, "
                "and a table with no rows, allowed, is a header-only file under that name.",
                *STORAGE_WRITE_NOTES,
            ),
            field_help={
                "path": "For example 'output/orders.csv', or 's3://example-bucket/out/orders.csv' in S3.",
                "allow_empty": "Set it when a file may legitimately be empty, such as no refunds this month.",
                "overwrite": "Set it to true for a flow that runs again and again: without it, the "
                "second run is refused because the file is already there.",
                FILE_NAME_FROM: "For example 'file_name', a column made in a formula step, with 'path' "
                "set to 'output/regions/*.csv'.",
                CLEAR_MATCHING_FILES: "Set it when the folder is reused from run to run and a value can "
                "drop out, such as a region with nothing this week.",
                FILE_NAME_PORT: FILE_NAME_PORT_HELP,
                EXCEPT_MATCHING: EXCEPT_MATCHING_HELP,
                MAKE_FOLDERS: MAKE_FOLDERS_HELP,
                **storage_field_help(writes=True),
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse the wrong extension, a bad delimiter, a missing folder (unless made), an overwrite not
        allowed, and owner-only permissions on Windows."""
        refuse_owner_only_on_windows("write_csv", config)
        check_addresses("write_csv", config, ("path",), written=("path",))
        check_archive_settings("write_csv", config, writes=("path",))
        path = config["path"]
        if not path.lower().endswith(_ACCEPTED_EXTENSIONS):
            raise ConfigError(f"write_csv only writes {' or '.join(_ACCEPTED_EXTENSIONS)} files; got path '{path}'")

        validate_delimiter(config["delimiter"])

        check_file_name_port("write_csv", config, ("rows",))
        check_path("write_csv", path, config.get(FILE_NAME_FROM))
        check_except_matching("write_csv", path, config)
        require_output_folder("write_csv", path, make=bool(config.get(MAKE_FOLDERS)))
        if config.get(FILE_NAME_FROM) is not None:
            return
        if config.get(CLEAR_MATCHING_FILES):
            raise ConfigError(f"config field '{CLEAR_MATCHING_FILES}' is only used with '{FILE_NAME_FROM}'")
        refuse_to_overwrite("write_csv", path, "overwrite", config["overwrite"])

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse an empty frame without `allow_empty`, and a column text cannot hold, before writing."""
        frame = inputs["rows"]
        if frame.height == 0 and not config["allow_empty"]:
            raise DataError(
                f"write_csv refuses to write {config['path']!r} from a frame with no rows: an empty file "
                f"looks like a quiet month even when something upstream failed; set allow_empty: true "
                f"if this file may be empty",
                offending=frame,
                total=0,
            )
        for name, dtype in frame.schema.items():
            reason = _unsupported_dtype_reason(dtype)
            if reason is not None:
                raise ConfigError(
                    f"write_csv cannot write column {name!r} of dtype {dtype}: {reason}; format it "
                    "into something a line of text can hold, one step upstream"
                )
        column = config.get(FILE_NAME_FROM)
        if column is not None:
            written = [file for _, file, _ in _files(inputs, config)]
            check_folder("write_csv", config["path"], written, config["overwrite"], config[CLEAR_MATCHING_FILES], config)
        elif is_remote(config["path"]):
            refuse_to_overwrite_object("write_csv", config["path"], "overwrite", config["overwrite"], config)

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        frame = inputs["rows"]
        column = config.get(FILE_NAME_FROM)
        if column is None:
            _write_csv(frame, config["path"], config)
            return Ports({"rows": frame, WRITTEN_PORT: receipt([(config["path"], WRITTEN)])})
        files = _files(inputs, config)
        if config[CLEAR_MATCHING_FILES]:
            clear(config["path"], config, "write_csv")
        for value, _, rows in files:
            # Spelled as the step gave it, so an address in storage keeps its '//'.
            _write_csv(rows, named(config["path"], value), config)
        return Ports({"rows": frame, WRITTEN_PORT: receipt([(named(config["path"], value), WRITTEN) for value, _, _ in files])})


def _files(inputs: Ports, config: Mapping[str, Any]) -> list[tuple[str, Path, pl.DataFrame]]:
    """Each file with file_name_from: its value, its path and its rows. With file_name_port, one file of every row."""
    value = name_from_port("write_csv", inputs, config)
    if value is not None:
        return [(value, target(config["path"], value), inputs["rows"])]
    return split("write_csv", inputs["rows"], config[FILE_NAME_FROM], config["path"], "rows")


def _write_csv(frame: pl.DataFrame, path: str, config: Mapping[str, Any]) -> None:
    """Write `frame` to `path`, with empty text written exactly like a null.

    polars quotes an empty string to tell it from a null; this format does not keep that difference, so a
    copy with empty text turned to null is written. The input frame is not touched.
    """
    string_columns = [name for name, dtype in frame.schema.items() if dtype == pl.String]
    to_write = frame
    if string_columns:
        to_write = frame.with_columns(
            pl.when(pl.col(name) == "").then(None).otherwise(pl.col(name)).alias(name) for name in string_columns
        )
    with opened_for_writing(path, config, "write_csv") as out:
        to_write.write_csv(out, separator=config["delimiter"])


def _unsupported_dtype_reason(dtype: pl.DataType) -> str | None:
    """Why a column of `dtype` cannot be written as text faithfully, or None if it can."""
    if isinstance(dtype, pl.List):
        return "a line of text holds one value, not a list; it would arrive as punctuation"
    if isinstance(dtype, pl.Struct):
        return "a line of text holds one value, not a nested record"
    if isinstance(dtype, pl.Duration):
        return "a length of time has no agreed spelling as text; it would arrive as a bare count"
    return None


@contextmanager
def _overwrite_setup() -> Iterator[None]:
    """Put a file at the example's path, standing in for last month's extract."""
    target = scratch_path(_OVERWRITE_PATH)
    target.write_bytes(b"last month's extract")
    yield


def _plain_write_example() -> WorkedExample:
    frame = pl.DataFrame({"key": ["r1", "r2"], "amount": [10.25, -5.5]})
    return WorkedExample(
        scenario="write a table to a new CSV file",
        configuration={"path": _PLAIN_PATH},
        explanation="No file is at the path yet, so 'overwrite' is not needed. The same two rows pass on through "
        "'rows', and 'written' names the file written.",
        inputs=Ports({"rows": frame}),
        outputs=Ports({"rows": frame, WRITTEN_PORT: receipt([(_PLAIN_PATH, WRITTEN)])}),
        check_row_order=True,
    )


def _overwrite_example() -> WorkedExample:
    frame = pl.DataFrame({"key": ["r1", "r2"], "amount": [10.25, -5.5]})
    return WorkedExample(
        scenario="replace a file that is already there",
        configuration={"path": _OVERWRITE_PATH, "overwrite": True},
        explanation="A file is already at the path, so 'overwrite: true' is needed to replace it. The same two "
        "rows pass on through 'rows'.",
        inputs=Ports({"rows": frame}),
        outputs=Ports({"rows": frame, WRITTEN_PORT: receipt([(_OVERWRITE_PATH, WRITTEN)])}),
        check_row_order=True,
        setup=_overwrite_setup,
    )


def _one_file_per_report_example() -> WorkedExample:
    frame = pl.DataFrame(
        {"file": ["Acme_2026-06", "Birch_2026-06", "Acme_2026-06"], "key": ["r1", "r2", "r3"], "amount": [10.25, 4.0, -5.5]}
    )
    return WorkedExample(
        scenario="write one file per region, named from a column",
        configuration={"path": _PER_REGION_PATH, FILE_NAME_FROM: "file"},
        explanation="Two values in 'file' give two files: report_Acme_2026-06.csv with rows r1 and r3, and "
        "report_Birch_2026-06.csv with row r2. The 'file' column names each file and is not written into "
        "it. All the rows pass on through 'rows'; 'written' names both files.",
        inputs=Ports({"rows": frame}),
        outputs=Ports(
            {
                "rows": frame,
                WRITTEN_PORT: receipt(
                    [(_PER_REGION_PATH.replace("*", "Acme_2026-06"), WRITTEN), (_PER_REGION_PATH.replace("*", "Birch_2026-06"), WRITTEN)]
                ),
            }
        ),
        check_row_order=True,
    )


def _named_by_port_example() -> WorkedExample:
    frame = pl.DataFrame({"key": ["r1", "r2"], "amount": [1234.56, -5.5]})
    period = pl.DataFrame({"period": ["2026-01"], "file": ["2026-01"]})
    written = _NAMED_BY_PORT_PATH.replace("*", "2026-01")
    return WorkedExample(
        scenario="write one file named from a port of one row, into a folder made for it",
        configuration={"path": _NAMED_BY_PORT_PATH, FILE_NAME_FROM: "file", FILE_NAME_PORT: "period", MAKE_FOLDERS: True},
        explanation="'period' has one row, so its 'file' column names the one file: ledger_2026-01.csv. The rows "
        "do not carry that column and are written whole. The folder 2026-01 is not there yet, so make_folders "
        "makes it just before the file is written.",
        inputs=Ports({"rows": frame, "period": period}),
        outputs=Ports({"rows": frame, WRITTEN_PORT: receipt([(written, WRITTEN)])}),
        check_row_order=True,
    )


REGISTRY.register(WriteCsv())

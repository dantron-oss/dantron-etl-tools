"""ReadExcel: read one named sheet of an Excel workbook (.xlsx or .xls), or stack the sheets matching a pattern.

The sheet is always named, never picked by position. Each column's type comes from its first 100
rows, and a cell that would read as null is refused. A bad header is refused, not repaired.

Why: docs/design/tools.md#read_excel
"""

import datetime as dt
import io
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Final

import polars as pl

from ..authoring import (
    REGISTRY,
    SCRATCH_TOKEN,
    ConfigError,
    ConfigField,
    DataError,
    FileRead,
    Ports,
    ToolHelp,
    WorkedExample,
    check_output_column,
    scratch_path,
)
from ._storage import (
    STORAGE_NOTES,
    check_addresses,
    storage_field_help,
    is_remote,
    local_copy,
    matching_objects,
    object_address,
    require_object,
    storage_settings,
)
from ._archives import archive_note, check_archive_settings, entry_bytes, entry_size, in_archive, matching_entries
from ._excel_errors import ERROR_CELLS, Found, error_cells_field, handle_error_cells, refuse_on_xls
from ._files import (
    check_source_fields,
    file_read,
    matching_files,
    require_file_to_read,
    stacked_files,
    stacked_type,
)

_EXAMPLE_PATH: Final[str] = f"{SCRATCH_TOKEN}/rows.xlsx"
_MONTHS_EXAMPLE_PATH: Final[str] = f"{SCRATCH_TOKEN}/months.xlsx"
_TEXT_EXAMPLE_PATH: Final[str] = f"{SCRATCH_TOKEN}/mixed.xlsx"
_TITLED_EXAMPLE_PATH: Final[str] = f"{SCRATCH_TOKEN}/titled.xlsx"
_ERRORS_EXAMPLE_PATH: Final[str] = f"{SCRATCH_TOKEN}/lookups.xlsx"
_ARCHIVE_EXAMPLE_PATH: Final[str] = f"{SCRATCH_TOKEN}/sent/2026-03.zip"

AS_TEXT: Final[str] = "as_text"
HEADER_ROW_CONTAINING: Final[str] = "header_row_containing"

#: The endings of the files this tool reads: Excel's workbook and its older format.
_FORMATS: Final[tuple[str, ...]] = (".xlsx", ".xls")
#: The first bytes of each kind of workbook: an .xlsx is a zip file, an .xls an OLE file.
_ZIP_START: Final[bytes] = b"PK\x03\x04"
_OLE_START: Final[bytes] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

# Below this, every whole figure a float holds is exact and fits a 64-bit integer, so it can be
# written without a decimal point. Above it, the shortest round-trip spelling ("1e+20") is used.
_EXACT_WHOLE_LIMIT: Final[float] = float(2**53)


class ReadExcel:
    """Read one named sheet, or every sheet whose name matches a pattern, onto the `rows` port."""

    name = "read_excel"
    description = "Read a sheet of an Excel workbook into a table, or stack several matching sheets."
    category = "input"
    input_ports = ()
    output_ports = ("rows",)

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "path": ConfigField(
                type="string",
                description="The workbook to read. It must end in .xlsx or .xls. Give this or 'paths_matching'.",
                required=False,
                default=None,
                non_empty=True,
                file_path=True,
            ),
            "paths_matching": ConfigField(
                type="string",
                description="A pattern instead of one workbook, such as 'in/sales_*.xlsx': every "
                "workbook it matches is read, in name order, and the rows are stacked.",
                required=False,
                default=None,
                non_empty=True,
                file_path=True,
            ),
            "file_column": ConfigField(
                type="string",
                description="With 'paths_matching': the name of a column saying which workbook each row came from.",
                required=False,
                default=None,
            ),
            "sheet": ConfigField(
                type="string",
                description="The name of the one sheet to read, such as 'Sales'. Give this or "
                "'sheets_matching'.",
                required=False,
                default=None,
                non_empty=True,
            ),
            "sheets_matching": ConfigField(
                type="string",
                description="A pattern instead of a name: every sheet whose name matches is read, and "
                "the sheets are stacked in workbook order.",
                required=False,
                default=None,
                non_empty=True,
            ),
            "sheet_column": ConfigField(
                type="string",
                description="With 'sheets_matching': the name of a column saying which sheet each row "
                "came from.",
                required=False,
                default=None,
            ),
            "has_header": ConfigField(
                type="boolean",
                description="Whether the first row (after skip_rows) holds the column names.",
                default=True,
            ),
            "skip_rows": ConfigField(
                type="integer",
                description="How many rows to skip before the header, such as a title block above the table.",
                default=0,
            ),
            HEADER_ROW_CONTAINING: ConfigField(
                type="array",
                description="Find the header instead of counting rows to it: the header is the first row "
                "holding every one of these headings, in any column.",
                required=False,
                default=None,
                non_empty=True,
                items=ConfigField(type="string", description="One heading, exactly as the sheet shows it.", non_empty=True),
            ),
            AS_TEXT: ConfigField(
                type="boolean",
                description="Set true to read every cell as text, then convert columns with cast_columns.",
                default=False,
            ),
            ERROR_CELLS: error_cells_field(),
            **storage_settings(writes=False),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use read_excel to start a flow from an Excel workbook. Name the sheet in 'sheet', or "
                "give a pattern in 'sheets_matching' to read and stack several sheets, such as one per "
                "month. The rows go to `rows` with the types the sheet holds: whole figures come back "
                "whole, and blank cells come back null. A row blank in every column is dropped."
            ),
            examples=(
                _reads_a_sheet_example(),
                _reads_matching_sheets_example(),
                _reads_as_text_example(),
                _finds_the_header_example(),
                _reads_error_text_example(),
                _reads_from_an_archive_example(),
            ),
            notes=(
                "A sheet is always named or matched, never picked by position, so a cover sheet added "
                "in front does not change what is read.",
                "An .xls workbook, Excel's older format, is read exactly as an .xlsx holding the same "
                "cells, whichever day its dates are counted from. Other formats, such as .xlsm, .xlsb "
                "and .ods, are refused: save them as .xlsx.",
                "Some systems export a web page or a delimited file with an .xls name. It is refused, "
                "saying it holds text; read a delimited file with read_csv.",
                "A sheet name not in the workbook is refused, listing the names that are. A name that "
                "differs only in case or a trailing space is a different name.",
                "Each column's type is decided from its first 100 rows. A cell that holds something "
                "but would read as null is refused, naming the column and the row.",
                "That catches text further down a column of figures, and words read as missing, such "
                "as n/a, #N/A or null, anywhere in a column. Set as_text to read them.",
                "A cell holding an error value, such as #N/A or #DIV/0! left by a formula, reads as "
                "null and is not refused, and the step's note says how many, in which columns. Only the same words "
                "typed as text are refused.",
                "'error_cells: text' reads each error cell as its error text, such as '#N/A', in a text column or with "
                "as_text; in a column read as figures, dates or true/false it is refused, naming the cell. "
                "'error_cells: refuse' stops the run, naming the sheet, the first error cell and how many there are. "
                "Only the rows read count: an error in a title block above the header does not.",
                "Error cells are found in an .xlsx workbook only. With an .xls workbook, 'error_cells: text' or "
                "'refuse' is refused, and an error cell reads as null with no note.",
                "A cell of only spaces reads as null.",
                "The header row is refused, not repaired, if a heading is blank or repeated. The "
                "number 2026 and the text '2026' count as repeated.",
                "A heading that is a date or true/false is refused, because it cannot name a column.",
                "There is no cell range. skip_rows reaches a header below a title block; to narrow "
                "columns or rows, use select_columns or filter afterwards.",
                "When the title block above the header is a different height from file to file, use "
                "header_row_containing instead of skip_rows. The header is the first row that holds "
                "every heading listed, in any column and any order. Rows above it are never read.",
                "A heading in header_row_containing must match a cell exactly, capitals and spaces "
                "included. A sheet with no such row is refused; if a row holds the headings once "
                "capitals and spaces are ignored, the refusal names it.",
                "Rows below the header are all read, a total row included. Drop one with filter, for "
                "example on a column the total row leaves blank.",
                "sheets_matching reads every sheet whose name contains a match, the same test as "
                "regex_match(); anchor with ^ and $ for whole names. Matching is case sensitive.",
                "A pattern that matches no sheet is refused, listing the sheets. Each matched sheet is "
                "read exactly as naming it in 'sheet' would, and unmatched sheets are never read.",
                "Stacked sheets are lined up by column name. A column a sheet lacks is null on that "
                "sheet's rows, and columns come in the order they first appear.",
                "When stacking, whole and decimal figures become decimals, and a sheet where a column "
                "is empty takes the others' type. Any other difference, such as text on one sheet and "
                "figures on another, is refused, naming the column and the sheets.",
                "as_text makes every column text, each cell as what it stores, not as Excel displays "
                "it: 12, never 12.0; other figures as the shortest text that converts back exactly.",
                "With as_text, a date reads YYYY-MM-DD, a date with a time YYYY-MM-DDTHH:MM:SS, "
                "true/false as true or false, and a blank as null. In a mixed column, each cell keeps "
                "its own text.",
                "Excel stores dates and times as one number, so with as_text a time of exactly midnight "
                "reads as a date, and a cell holding only a time reads as that time on 31 December 1899 "
                "(14:05 reads 1899-12-31T14:05:00), or on 1 January 1904 in a workbook whose dates are "
                "counted from 1904.",
                "paths_matching reads every workbook a pattern matches, such as 'in/sales_*.xlsx', "
                "each exactly as naming it in 'path' would: the same sheet or sheets, the same header.",
                "A pattern that matches no workbook is refused. So is a lock file ('~$name.xlsx'), which "
                "a spreadsheet program leaves while someone has the workbook open. Workbooks are read in "
                "name order, character by character.",
                "Every workbook must give the same columns, in any order; one that differs is refused, "
                "naming it. file_column holds each workbook's name, and the saved run records each "
                "one's name, rows and SHA-256 hash.",
                "as_text reads the sheet four times (as text, figures, true/false and dates) and takes "
                "each cell from the right reading, so a large sheet takes a few times longer.",
                "The text reading alone would be quicker, but it rounds figures: 99999999999.99 comes "
                "back 99999999999.990005493.",
                archive_note(".xlsx"),
                *STORAGE_NOTES,
            ),
            field_help={
                "path": "For example 'data/sales.xlsx', 'data/sales.xls' or 's3://example-bucket/in/sales.xlsx'.",
                "paths_matching": "For example 'inbox/sales_*.xlsx'.",
                "file_column": "For example 'file'. It is added after the other columns.",
                "sheet": "For example 'Sales'. It must match exactly.",
                "skip_rows": "For example 3, to skip a title block. Not negative.",
                HEADER_ROW_CONTAINING: "For example ['Store Name', 'Sales Total']. Two or three "
                "headings that only the header row holds are enough.",
                "sheets_matching": "For example '^[A-Z][a-z]{2} \\d{4}$' for sheets named like 'Jan 2026'.",
                "sheet_column": "For example 'sheet'. It is added after the other columns and holds the "
                "sheet's name.",
                AS_TEXT: "Use it when a column mixes figures and text, then say what each column is with "
                "cast_columns.",
                ERROR_CELLS: "For example text, to see '#N/A' where a lookup in the workbook found nothing.",
                **storage_field_help(writes=False),
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse a path that is not .xlsx or .xls, a negative skip, and a sheet setting that is missing, doubled or misplaced."""
        check_addresses("read_excel", config, ("path", "paths_matching"))
        check_archive_settings("read_excel", config, reads=("path", "paths_matching"))
        if check_source_fields("read_excel", config, _FORMATS) is None:
            path = config["path"]
            if not path.lower().endswith(_FORMATS):
                raise ConfigError(
                    f"read_excel reads only .xlsx and .xls workbooks; got path '{path}'. Read a delimited "
                    f"text file with read_csv, or save another kind of workbook as .xlsx"
                )
        if not isinstance(config.get(AS_TEXT, False), bool):
            raise ConfigError(f"config field '{AS_TEXT}' must be true or false, got {config[AS_TEXT]!r}")
        if config["skip_rows"] < 0:
            raise ConfigError(f"config field 'skip_rows' must not be negative, got {config['skip_rows']}")
        _check_header_row_containing(config)
        refuse_on_xls(config)

        sheet = config.get("sheet")
        pattern = config.get("sheets_matching")
        column = config.get("sheet_column")
        if (sheet is None) == (pattern is None):
            given = "both" if sheet is not None else "neither"
            raise ConfigError(
                f"read_excel needs exactly one of config fields 'sheet' and 'sheets_matching', but "
                f"{given} was given; the sheet to read is never guessed"
            )
        if sheet is not None:
            if column is not None:
                raise ConfigError(
                    f"config field 'sheet_column' names {column!r}, but it is only used with "
                    f"'sheets_matching'; one named sheet needs no column saying which sheet it is"
                )
            return
        if column is None:
            raise ConfigError(
                "config field 'sheet_column' is required with 'sheets_matching': without it, rows "
                "from different sheets cannot be told apart"
            )
        check_output_column(pl.DataFrame(), column, "sheet_column", replace=None)
        try:
            pl.Series([], dtype=pl.String).str.contains(pattern)
        except pl.exceptions.PolarsError as error:
            raise ConfigError(
                f"config field 'sheets_matching' is not a pattern the engine accepts: {error}, in pattern: `{pattern}`"
            ) from error

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse a workbook that is not there, or a pattern matching none, before the run starts."""
        pattern = config.get("paths_matching")
        if in_archive(pattern):
            matching_entries("read_excel", "paths_matching", pattern, config)
            return
        if in_archive(config.get("path")):
            entry_size("read_excel", "path", config["path"], config)
            return
        if is_remote(pattern):
            matching_objects("read_excel", "paths_matching", pattern, config)
            return
        if pattern is not None:
            matching_files("read_excel", "paths_matching", pattern)
            return
        if is_remote(config["path"]):
            require_object("read_excel", "path", config["path"], config)
            return
        require_file_to_read("read_excel", config["path"])

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        pattern = config.get("paths_matching")
        found = Found()
        if pattern is None and in_archive(config["path"]):
            data = entry_bytes("read_excel", "path", config["path"], config)
            return Ports({"rows": _read_workbook(data, config, found, shown=config["path"])}, notes=_notes(found))
        if pattern is None and is_remote(config["path"]):
            with local_copy("read_excel", "path", config["path"], config) as copy:
                rows = _read_workbook(copy, config, found, shown=config["path"])
            return Ports({"rows": rows}, notes=_notes(found))
        if pattern is None:
            return Ports({"rows": _read_workbook(config["path"], config, found)}, notes=_notes(found))
        frames: list[tuple[str, pl.DataFrame]] = []
        files: list[FileRead] = []
        for name, data, frame in _workbooks(pattern, config, found):
            check_output_column(frame, config["file_column"], "file_column", replace=None)
            frames.append((name, frame))
            files.append(file_read(name, data, frame.height))
        return Ports({"rows": stacked_files("read_excel", frames, config["file_column"])}, files_read=files, notes=_notes(found))


def _notes(found: Found) -> list[str]:
    """The step's notes: how many error cells were read as empty, if any were."""
    note = found.note()
    return [] if note is None else [note]


def _workbooks(pattern: str, config: Mapping[str, Any], found: Found) -> Iterator[tuple[str, bytes, pl.DataFrame]]:
    """Each workbook the pattern matches, in name order: the name it is shown by, its bytes, and its rows."""
    if in_archive(pattern):
        for one in matching_entries("read_excel", "paths_matching", pattern, config):
            data = one.read()
            yield one.shown, data, _read_workbook(data, config, found, shown=one.path)
        return
    if not is_remote(pattern):
        for name, path in matching_files("read_excel", "paths_matching", pattern):
            yield name, path.read_bytes(), _read_workbook(str(path), config, found)
        return
    for name, stored in matching_objects("read_excel", "paths_matching", pattern, config):
        where = object_address(pattern, stored.key)
        with local_copy("read_excel", "paths_matching", where, config) as copy:
            with open(copy, "rb") as handle:
                data = handle.read()
            yield name, data, _read_workbook(copy, config, found, shown=where)


def _read_workbook(path: str | bytes, config: Mapping[str, Any], found: Found, shown: str | None = None) -> pl.DataFrame:
    """One workbook read as the settings say: its one sheet, or its matching sheets stacked.

    ``path`` is the file read, or the workbook's bytes, as for one inside an archive; ``shown`` is how
    a refusal names it, when that differs, as for a copy fetched from storage. Error cells read as
    empty are counted in ``found``.
    """
    if isinstance(path, bytes):
        assert shown is not None, "a workbook read from its bytes is named by the path it came from"
    shown = shown or str(path)
    sheet = config.get("sheet")
    has_header = config["has_header"]
    skip_rows = config["skip_rows"]

    fastexcel = _import_fastexcel()
    try:
        reader = fastexcel.read_excel(path)
    except Exception as error:
        mismatch = _what_the_file_holds(path, shown)
        reason = mismatch if mismatch is not None else str(error)
        raise ConfigError(f"read_excel could not open '{shown}' as an Excel workbook: {reason}") from error

    sheet_names = reader.sheet_names
    if sheet is None:
        return _read_matching(reader, path, config, shown, found)
    if sheet not in sheet_names:
        raise ConfigError(
            f"read_excel found no sheet named {sheet!r} in '{shown}'; the sheets present are: "
            f"{', '.join(sheet_names)}"
        )
    if config[HEADER_ROW_CONTAINING] is not None:
        skip_rows = _header_row(reader, shown, sheet, config[HEADER_ROW_CONTAINING])
    return _read_sheet(reader, path, sheet, has_header, skip_rows, config[AS_TEXT], shown=shown, errors=(config.get(ERROR_CELLS, "empty"), found))


def _import_fastexcel() -> Any:
    """The workbook reader, imported only when a sheet is read, or a refusal naming the package."""
    try:
        import fastexcel
    except ImportError as error:
        raise ConfigError(
            "read_excel needs fastexcel, which this environment does not have installed; "
            "install 'fastexcel' to read a workbook"
        ) from error
    return fastexcel


def _what_the_file_holds(path: str | bytes, shown: str) -> str | None:
    """Why a file that would not open is not the workbook its name says, or None if that is not why.

    Many systems export a web page or a delimited file and give it an .xls name. A workbook can
    also be renamed to the other format's ending. The engine picks its reader by the ending, so
    both fail to open with a message about the file's internals.
    """
    if isinstance(path, bytes):
        start = path[:512]
    else:
        try:
            with open(path, "rb") as handle:
                start = handle.read(512)
        except OSError:
            return None
    named_xls = shown.lower().endswith(".xls")
    if start.startswith(_ZIP_START) and named_xls:
        return "the file is an .xlsx workbook with an .xls name. Rename it to end in .xlsx"
    if start.startswith(_OLE_START) and not named_xls:
        return "the file is an .xls workbook with an .xlsx name. Rename it to end in .xls"
    if start and not start.startswith((_ZIP_START, _OLE_START)) and b"\x00" not in start:
        return (
            "the file holds text, not a workbook; some systems save a web page or a delimited file "
            "with an Excel name. Read a delimited file with read_csv, or open the file in Excel and "
            "save it as .xlsx"
        )
    return None


def _xlsxwriter() -> Any:
    """The workbook writer the worked examples build their files with, imported when one runs."""
    try:
        import xlsxwriter
    except ImportError as error:
        raise ConfigError(
            "read_excel's examples need xlsxwriter, which this environment does not have installed; "
            "install 'xlsxwriter' to run them"
        ) from error
    return xlsxwriter


def _read_matching(reader: Any, path: str | bytes, config: Mapping[str, Any], shown: str, found: Found) -> pl.DataFrame:
    """Every sheet whose name matches ``sheets_matching``, read one by one and stacked in workbook order."""
    pattern = config["sheets_matching"]
    column = config["sheet_column"]
    sheet_names: list[str] = list(reader.sheet_names)
    hits = pl.Series(sheet_names, dtype=pl.String).str.contains(pattern).to_list()
    matched = [name for name, hit in zip(sheet_names, hits, strict=True) if hit]
    if not matched:
        raise ConfigError(
            f"config field 'sheets_matching' pattern `{pattern}` matches no sheet in '{shown}'; the "
            f"sheets present are: {', '.join(sheet_names)}"
        )

    frames: list[tuple[str, pl.DataFrame]] = []
    for name in matched:
        skip_rows = config["skip_rows"]
        if config[HEADER_ROW_CONTAINING] is not None:
            skip_rows = _header_row(reader, shown, name, config[HEADER_ROW_CONTAINING])
        frame = _read_sheet(
            reader, path, name, config["has_header"], skip_rows, config[AS_TEXT], shown=shown, errors=(config.get(ERROR_CELLS, "empty"), found)
        )
        check_output_column(frame, column, "sheet_column", replace=None)
        frames.append((name, frame))

    order: list[str] = []
    for _, frame in frames:
        order.extend(item for item in frame.columns if item not in order)
    types = {item: stacked_type("read_excel", item, frames, "sheet") for item in order}

    stacked = [
        frame.select(
            *[
                pl.col(item).cast(types[item]) if item in frame.columns else pl.lit(None, dtype=types[item]).alias(item)
                for item in order
            ],
            pl.lit(name, dtype=pl.String).alias(column),
        )
        for name, frame in frames
    ]
    return pl.concat(stacked, how="vertical")


def _check_header_row_containing(config: Mapping[str, Any]) -> None:
    """Refuse header_row_containing beside another way of placing the header, or a heading listed twice."""
    wanted = config.get(HEADER_ROW_CONTAINING)
    if wanted is None:
        return
    if config["skip_rows"]:
        raise ConfigError(
            f"config fields '{HEADER_ROW_CONTAINING}' and 'skip_rows' both say where the header is; give "
            f"one. '{HEADER_ROW_CONTAINING}' finds the header wherever the title block ends"
        )
    if not config["has_header"]:
        raise ConfigError(
            f"config field '{HEADER_ROW_CONTAINING}' finds the header row, but 'has_header' is false; "
            f"leave 'has_header' out, or leave '{HEADER_ROW_CONTAINING}' out"
        )
    repeated = sorted({heading for heading in wanted if wanted.count(heading) > 1})
    if repeated:
        raise ConfigError(
            f"config field '{HEADER_ROW_CONTAINING}' lists {', '.join(map(repr, repeated))} more than once; "
            f"list each heading once"
        )


def _header_row(reader: Any, path: str, sheet: str, wanted: Sequence[str]) -> int:
    """The row the header is on, counted from the top of the sheet from 0: the first row holding every heading.

    The sheet is read as text with ``skip_rows=0``. Without it, the engine starts at the first row that
    holds anything, and its rows would no longer line up with the ``skip_rows`` the read then uses.
    """
    try:
        grid = reader.load_sheet_by_name(sheet, header_row=None, skip_rows=0, dtypes="string").to_polars()
    except Exception as error:
        raise ConfigError(f"read_excel could not read sheet {sheet!r} in '{path}': {error}") from error
    listed = ", ".join(repr(heading) for heading in wanted)
    if grid.width == 0:
        raise ConfigError(f"read_excel found nothing on sheet {sheet!r} in '{path}', so no row holds {listed}")

    holds_every_heading = pl.all_horizontal(
        [pl.any_horizontal([pl.col(column) == heading for column in grid.columns]) for heading in wanted]
    )
    found = grid.select(holds_every_heading.fill_null(False).alias("found"))["found"].arg_true()
    if found.len():
        return int(found[0])
    loose = grid.select(
        pl.all_horizontal(
            [
                pl.any_horizontal(
                    [pl.col(column).str.strip_chars().str.to_lowercase() == heading.strip().lower() for column in grid.columns]
                )
                for heading in wanted
            ]
        )
        .fill_null(False)
        .alias("found")
    )["found"].arg_true()
    near = (
        f" Row {int(loose[0]) + 1} holds them once capitals and spaces are ignored: "
        f"{', '.join(repr(cell) for cell in grid.row(int(loose[0])) if cell is not None)}. Write each heading "
        f"exactly as the sheet shows it."
        if loose.len()
        else ""
    )
    raise ConfigError(
        f"read_excel found no row on sheet {sheet!r} in '{path}' holding every one of {listed}, so it cannot "
        f"tell where the header is. Each heading must match a cell exactly, capitals and spaces included.{near}"
    )


def _read_sheet(
    reader: Any,
    path: str | bytes,
    sheet: str,
    has_header: bool,
    skip_rows: int,
    as_text: bool = False,
    shown: str | None = None,
    errors: tuple[str, Found] | None = None,
) -> pl.DataFrame:
    """One sheet, read exactly as naming it in ``sheet`` reads it. ``shown`` names the file in a refusal.

    ``errors`` is what 'error_cells' says, and where error cells read as empty are counted."""
    shown = shown or str(path)
    try:
        raw_header = reader.load_sheet_by_name(sheet, header_row=None, skip_rows=skip_rows, n_rows=1).to_polars()
        header_text = reader.load_sheet_by_name(
            sheet, header_row=None, skip_rows=skip_rows, n_rows=1, dtypes="string"
        ).to_polars()
    except Exception as error:
        raise ConfigError(f"read_excel could not read sheet {sheet!r} in '{shown}': {error}") from error

    if raw_header.height == 0:
        raise ConfigError(f"read_excel found nothing on sheet {sheet!r} in '{shown}'")

    if has_header:
        _validate_header_row(raw_header.row(0), sheet)
        _refuse_headings_the_reader_would_rename(raw_header.row(0), header_text.row(0), sheet)

    read_options: dict[str, Any] = {"header_row": skip_rows if has_header else None}
    if not has_header:
        read_options["skip_rows"] = skip_rows

    def read(options: Mapping[str, Any]) -> pl.DataFrame:
        return pl.read_excel(
            path,
            sheet_name=sheet,
            has_header=has_header,
            read_options=dict(options),
            drop_empty_rows=False,
            drop_empty_cols=False,
            raise_if_empty=False,
        )

    try:
        if as_text:
            frame = _read_sheet_as_text(path, sheet, has_header, read_options)
        else:
            frame = read(read_options)
            text = read({**read_options, "dtypes": "string"})
    except Exception as error:
        raise ConfigError(f"read_excel could not read sheet {sheet!r} in '{shown}': {error}") from error

    if not as_text:
        _refuse_text_the_typed_read_lost(frame, text, sheet, has_header)
    if errors is not None:
        # Before blank rows are dropped, so the rows still line up with the sheet's.
        frame = handle_error_cells(frame, path, sheet, has_header, read_options, errors[0], shown, errors[1])
    if frame.width == 0:
        return frame
    # A row blank in every column is layout, dropped after the check above so a lost value is still seen.
    return frame.filter(~pl.all_horizontal(pl.all().is_null()))


def _refuse_text_the_typed_read_lost(frame: pl.DataFrame, text: pl.DataFrame, sheet: str, has_header: bool) -> None:
    """Refuse a cell that holds something but reads as null, naming the first one.

    The engine decides a column's type from its first 100 rows and forces every cell into it. Text
    further down a column of figures then reads as null. So do a few words it treats as missing
    (``n/a``, ``#N/A``, ``null``), wherever they sit. ``text`` is the same sheet read as text, row
    for row, so a cell present there and null in ``frame`` was lost. A cell of nothing but spaces
    loses nothing and is let through.
    """
    lost = [
        frame.get_column(name).is_null() & text.get_column(name).str.strip_chars().str.len_chars().gt(0)
        for name in frame.columns
    ]
    if not lost or not any(mask.any() for mask in lost):
        return
    where = pl.DataFrame({name: mask for name, mask in zip(frame.columns, lost, strict=True)})
    offending_rows = where.select(pl.any_horizontal(pl.all())).to_series()
    first_row = offending_rows.arg_true()[0]
    column = next(name for name in frame.columns if where[name][first_row])
    written = text[column][first_row]
    position = f"row {first_row + 1} under the heading" if has_header else f"row {first_row + 1} read"
    raise DataError(
        f"read_excel refuses sheet {sheet!r}: column {column!r} holds {written!r} on {position}, but "
        f"the column reads as {frame.schema[column]}, so that cell would arrive as null. Set "
        f"as_text: true to read every cell as the text it holds, then convert the columns with "
        f"cast_columns",
        offending=text.filter(offending_rows),
        total=text.height,
    )


def _read_sheet_as_text(path: str | bytes, sheet: str, has_header: bool, read_options: Mapping[str, Any]) -> pl.DataFrame:
    """Every cell of one sheet as the text of what it stores.

    The engine reads a whole column as one type and forces every cell into it. So the sheet is read
    four times: as text, as figures, as truth values and as dates. Each cell then takes its text
    from the reading that suits what it holds (see ``_cell_as_text``). Empty rows are kept in all
    four readings so their rows line up. The caller drops a row blank in every column, as the
    default read drops it.
    """

    def read_as(dtype: str) -> pl.DataFrame:
        return pl.read_excel(
            path,
            sheet_name=sheet,
            has_header=has_header,
            read_options={**read_options, "dtypes": dtype},
            drop_empty_rows=False,
            drop_empty_cols=False,
            raise_if_empty=False,
        )

    text, figure, truth, date = (read_as(dtype) for dtype in ("string", "float", "boolean", "datetime"))

    cell = _cell_as_text()
    columns = [
        pl.DataFrame(
            {
                "text": text[name].cast(pl.String),
                "figure": figure[name].cast(pl.Float64),
                "truth": truth[name].cast(pl.Boolean),
                "date": date[name].cast(pl.Datetime("ms")),
            }
        )
        .select(cell.alias(name))
        .to_series()
        for name in text.columns
    ]

    return pl.DataFrame(columns, schema={name: pl.String for name in text.columns})


def _cell_as_text() -> pl.Expr:
    """One cell's text, picked from its four readings in columns ``text``, ``figure``, ``truth``, ``date``.

    What each reading gives, by what the cell holds. Measured on the engine; the tests in
    ``TestEveryCellReadAsText`` fail if it changes.

        cell holds      text reading            figure    truth          date
        a figure        the figure, rounded     exact     true or false  a day counted from 1900
        a truth value   "true" or "false"       1 or 0    exact          none
        a date or time  "2026-01-31 14:05:00"   none      none           exact
        text            as typed                a figure if it looks like one; none otherwise
        blank           none                    none      none           none

    So the rule, in order:

    1. No text reading: the cell is blank. It reads as null.
    2. A truth reading, and the text reading is "true" or "false": a truth value. Keep the text.
    3. Any other truth reading: a figure. Spell it from the figure reading, since the text reading
       rounds it.
    4. No truth reading, but a date reading: a date or time. Spell it from the date reading.
    5. Anything else is text. Keep it as typed.

    The figure reading cannot decide on its own: a text cell holding "1" has one.
    """
    figure = pl.col("figure")
    # A whole figure is written without a point. Below 2**53 the conversion to a whole number is
    # exact. -0.0 counts as whole, so it reads "0".
    whole = (figure == figure.floor()) & (figure.abs() < _EXACT_WHOLE_LIMIT)
    figure_text = (
        pl.when(whole).then(figure.cast(pl.Int64, strict=False).cast(pl.String)).otherwise(figure.cast(pl.String))
    )

    date = pl.col("date")
    # A cell cannot say whether midnight was meant, so a time of exactly midnight reads as a date.
    date_text = (
        pl.when(date == date.dt.truncate("1d"))
        .then(date.dt.strftime("%Y-%m-%d"))
        .otherwise(date.dt.strftime("%Y-%m-%dT%H:%M:%S%.f"))
    )

    text = pl.col("text")
    has_truth = pl.col("truth").is_not_null()
    return (
        pl.when(text.is_null())
        .then(pl.lit(None, dtype=pl.String))
        .when(has_truth & text.is_in(["true", "false"]))
        .then(text)
        .when(has_truth)
        .then(figure_text)
        .when(date.is_not_null())
        .then(date_text)
        .otherwise(text)
    )


def _validate_header_row(raw_header: Sequence[Any], sheet: str) -> None:
    """Refuse a blank or repeated heading, rather than repair it.

    fastexcel would rename them `key_1` or `__UNNAMED__1`, names that then leak into the flow.
    """
    seen: set[Any] = set()
    for index, value in enumerate(raw_header, start=1):
        if value is None or (isinstance(value, str) and value.strip() == ""):
            raise ConfigError(
                f"read_excel refuses sheet {sheet!r}: header cell {index} is blank, and a header cannot be guessed"
            )
        if value in seen:
            raise ConfigError(
                f"read_excel refuses sheet {sheet!r}: header names {value!r} more than once, and a "
                "duplicate cannot be told apart by guessing"
            )
        seen.add(value)


def _refuse_headings_the_reader_would_rename(raw_header: Sequence[Any], header_text: Sequence[Any], sheet: str) -> None:
    """Refuse a heading that cannot name its column as the sheet shows it.

    A heading must be text or a number. The engine cannot name a column after a date, a time or a
    truth value, and invents a name instead. And two headings that read the same, such as the
    number 2026 and the text "2026", would have the second one renamed. Both are refused here,
    before any name is invented.
    """
    seen: dict[str, int] = {}
    for index, (value, text) in enumerate(zip(raw_header, header_text, strict=True), start=1):
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            raise ConfigError(
                f"read_excel refuses sheet {sheet!r}: header cell {index} holds {text!r}, which is "
                f"not text or a number and cannot name a column. Type the heading as text in the "
                f"sheet, or set has_header: false and name the columns with rename_columns"
            )
        if text in seen:
            raise ConfigError(
                f"read_excel refuses sheet {sheet!r}: header cells {seen[text]} and {index} both "
                f"read {text!r}, and a duplicate cannot be told apart by guessing. Make the two "
                f"headings differ in the sheet, or set has_header: false"
            )
        seen[text] = index


@contextmanager
def _example_workbook() -> Iterator[None]:
    """Write the small workbook the example reads into the example's scratch folder."""
    target = scratch_path(_EXAMPLE_PATH)
    with _xlsxwriter().Workbook(str(target)) as workbook:
        worksheet = workbook.add_worksheet("Sample")
        worksheet.write_row(0, 0, ["key", "label"])
        worksheet.write_row(1, 0, [1, "first"])
        worksheet.write_row(2, 0, [2, "second"])
    yield


def _reads_a_sheet_example() -> WorkedExample:
    outputs = Ports({"rows": pl.DataFrame({"key": [1, 2], "label": ["first", "second"]})})
    return WorkedExample(
        scenario="read one sheet by name",
        configuration={"path": _EXAMPLE_PATH, "sheet": "Sample"},
        explanation="'sheet' names the tab to read. The columns and their types come through as the sheet holds "
        "them.",
        inputs=Ports({}),
        outputs=outputs,
        setup=_example_workbook,
    )


@contextmanager
def _months_workbook() -> Iterator[None]:
    """A workbook of a cover sheet and two month sheets, for the stacking example."""
    target = scratch_path(_MONTHS_EXAMPLE_PATH)
    with _xlsxwriter().Workbook(str(target)) as workbook:
        workbook.add_worksheet("Cover").write_row(0, 0, ["Monthly report"])
        for name, rows in {"Feb 2026": [["f1", 2.5]], "Jan 2026": [["j1", 10.25], ["j2", 4.0]]}.items():
            worksheet = workbook.add_worksheet(name)
            worksheet.write_row(0, 0, ["key", "amount"])
            for index, row in enumerate(rows, start=1):
                worksheet.write_row(index, 0, row)
    yield


def _reads_matching_sheets_example() -> WorkedExample:
    outputs = Ports(
        {
            "rows": pl.DataFrame(
                {
                    "key": ["f1", "j1", "j2"],
                    "amount": [2.5, 10.25, 4.0],
                    "sheet": ["Feb 2026", "Jan 2026", "Jan 2026"],
                }
            )
        }
    )
    return WorkedExample(
        scenario="read every month sheet of a report into one table",
        configuration={
            "path": _MONTHS_EXAMPLE_PATH,
            "sheets_matching": r"^[A-Z][a-z]{2} \d{4}$",
            "sheet_column": "sheet",
        },
        explanation="Both month sheets match the pattern and the cover sheet does not. They are stacked in "
        "workbook order, and 'sheet' says which sheet each row came from.",
        inputs=Ports({}),
        outputs=outputs,
        setup=_months_workbook,
        check_row_order=True,
    )


@contextmanager
def _mixed_workbook() -> Iterator[None]:
    """A workbook whose one column mixes a figure, text and a date, for the as_text example."""
    target = scratch_path(_TEXT_EXAMPLE_PATH)
    with _xlsxwriter().Workbook(str(target)) as workbook:
        worksheet = workbook.add_worksheet("Sample")
        date_format = workbook.add_format({"num_format": "yyyy-mm-dd"})
        worksheet.write_row(0, 0, ["key", "amount"])
        worksheet.write_row(1, 0, ["a", 10.25])
        worksheet.write_row(2, 0, ["b", 12])
        worksheet.write_string(3, 0, "c")
        worksheet.write_string(3, 1, "n/a")
        worksheet.write_string(4, 0, "d")
        worksheet.write_datetime(4, 1, dt.date(2026, 1, 31), date_format)
    yield


def _reads_as_text_example() -> WorkedExample:
    outputs = Ports(
        {
            "rows": pl.DataFrame(
                {"key": ["a", "b", "c", "d"], "amount": ["10.25", "12", "n/a", "2026-01-31"]},
            )
        }
    )
    return WorkedExample(
        scenario="read a sheet whose column mixes figures, text and a date",
        configuration={"path": _TEXT_EXAMPLE_PATH, "sheet": "Sample", AS_TEXT: True},
        explanation="Every column comes in as text, each cell as the text of what it stores: the whole figure "
        "without a point, the date as YYYY-MM-DD. Use cast_columns afterwards to say what each column "
        "is.",
        inputs=Ports({}),
        outputs=outputs,
        setup=_mixed_workbook,
    )


@contextmanager
def _titled_workbook() -> Iterator[None]:
    """A report with a title block above its header, and a total row under its figures."""
    target = scratch_path(_TITLED_EXAMPLE_PATH)
    with _xlsxwriter().Workbook(str(target)) as workbook:
        worksheet = workbook.add_worksheet("Report")
        worksheet.write(0, 0, "SALES REPORT")
        worksheet.write(2, 0, "Sales from 1 June to 30 June")
        worksheet.write_row(4, 0, ["Store ID", "Store Name", "Amount"])
        worksheet.write_row(5, 0, ["C001", "First client", 120])
        worksheet.write_row(6, 0, ["C002", "Second client", 290])
        worksheet.write(8, 2, 410)
    yield


def _finds_the_header_example() -> WorkedExample:
    outputs = Ports(
        {
            "rows": pl.DataFrame(
                {
                    "Store ID": ["C001", "C002", None],
                    "Store Name": ["First client", "Second client", None],
                    "Amount": [120, 290, 410],
                }
            )
        }
    )
    return WorkedExample(
        scenario="find the header under a title block whose height changes from file to file",
        configuration={
            "path": _TITLED_EXAMPLE_PATH,
            "sheet": "Report",
            HEADER_ROW_CONTAINING: ["Store Name", "Amount"],
        },
        explanation="Row 5 is the first row holding both headings, so it is the header and the title rows "
        "above it are never read. The total row under the figures comes through with blank names: a "
        "filter on 'Store Name' drops it.",
        inputs=Ports({}),
        outputs=outputs,
        setup=_titled_workbook,
        check_row_order=True,
    )


@contextmanager
def _lookups_workbook() -> Iterator[None]:
    """A workbook whose region column holds a lookup's #N/A, saved as a spreadsheet saves it, for the error_cells example."""
    target = scratch_path(_ERRORS_EXAMPLE_PATH)
    with _xlsxwriter().Workbook(str(target)) as workbook:
        worksheet = workbook.add_worksheet("Partners")
        worksheet.write_row(0, 0, ["partner", "region"])
        worksheet.write_row(1, 0, ["Partner A", "North"])
        worksheet.write_string(2, 0, "Partner B")
        worksheet.write_formula(2, 1, "=NA()", None, "#N/A")
    yield


def _reads_error_text_example() -> WorkedExample:
    return WorkedExample(
        scenario="see where a lookup in the workbook found nothing, rather than an empty cell",
        configuration={"path": _ERRORS_EXAMPLE_PATH, "sheet": "Partners", ERROR_CELLS: "text"},
        explanation="Partner B's region cell holds the error #N/A, left by a lookup. With 'error_cells: text' it "
        "reads as the text '#N/A', so a filter can find it. Left out, it would read as empty, and the step's note "
        "would count it.",
        inputs=Ports({}),
        outputs=Ports({"rows": pl.DataFrame({"partner": ["Partner A", "Partner B"], "region": ["North", "#N/A"]})}),
        setup=_lookups_workbook,
        check_row_order=True,
    )


@contextmanager
def _archived_workbook() -> Iterator[None]:
    """A zip archive holding one workbook in a folder inside it, for the archive example."""
    packed = io.BytesIO()
    with _xlsxwriter().Workbook(packed, {"in_memory": True}) as workbook:
        worksheet = workbook.add_worksheet("Ledger")
        worksheet.write_row(0, 0, ["account", "amount"])
        worksheet.write_row(1, 0, [4000, 1234.56])
        worksheet.write_row(2, 0, [1000, -1234.56])
    target = scratch_path(_ARCHIVE_EXAMPLE_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("reports/ledger.xlsx", packed.getvalue())
    yield


def _reads_from_an_archive_example() -> WorkedExample:
    outputs = Ports({"rows": pl.DataFrame({"account": [4000, 1000], "amount": [1234.56, -1234.56]})})
    return WorkedExample(
        scenario="read a workbook inside a zip archive, as it was delivered",
        configuration={"path": f"{_ARCHIVE_EXAMPLE_PATH}!reports/ledger.xlsx", "sheet": "Ledger"},
        explanation="The path is the archive, '!', then the workbook's path inside it. The workbook is read from the "
        "archive in memory; nothing is unpacked to disk.",
        inputs=Ports({}),
        outputs=outputs,
        check_row_order=True,
        setup=_archived_workbook,
    )


REGISTRY.register(ReadExcel())

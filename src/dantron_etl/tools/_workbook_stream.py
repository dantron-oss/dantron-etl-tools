"""write_excel: write a large plain tab a slice of rows at a time ('streaming: true').

A streamed workbook is written with openpyxl's write-only mode: each row goes to the file as it is
made, so memory stays flat however many rows there are. It gives the same cells as the normal
writer. 'streaming: true' on one sheet entry streams that tab alone: the other tabs are built in
memory as usual, and the streamed tab is a write-only sheet placed among them in the same workbook.
The look of a data row depends only on its 'when' columns, so each different set of them is styled
once, by the normal writer's own code on a scratch tab, and every row with that set takes
its look. 'overflow' carries rows past the most a tab holds onto new tabs.

Why: docs/design/tools.md#write_excel
"""

import re
import shutil
import tempfile
import warnings
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import SCRATCH_TOKEN, ConfigError, ConfigField, DataError, Ports, WorkedExample
from ._file_access import opened_for_writing
from ._receipts import WRITTEN, WRITTEN_PORT, receipt
from ._workbook_cells import _as_text_if_formula_like
from ._workbook_checks import table_name, validate_tab_name
from ._workbook_columns import hide_columns, without_dropped
from ._workbook_file import _CORE_PROPERTIES, _CREATED, _FIXED_TIME, _FORMULA_CELL, _MODIFIED, _created_in, _with_saved_values, sheet_parts
from ._workbook_formulas import _KINDS, Placement, formula_cells
from ._workbook_layout import _add_table, _set_widths
from ._workbook_place import Placed, place_tables
from ._workbook_plan import Book, Tab, tab_name_problem
from ._workbook_style import when_columns, written_columns
from ._workbook_tabs import text_styles, write_planned_tab

STREAMING: Final[str] = "streaming"
OVERFLOW: Final[str] = "overflow"
#: How many rows are made into cells at once.
_SLICE_ROWS: Final[int] = 10_000
#: The number of the first new tab when 'overflow' does not give 'start'.
_FIRST_CONTINUATION: Final[int] = 2
#: Sheet-entry settings a streamed tab cannot have: each needs the whole tab in memory, or another tab.
_REFUSED_SETTINGS: Final[tuple[str, ...]] = ("blocks", "cells", "header_band", "heading_labels", "heading_labels_from")
#: Bytes of a zip part read at a time.
_CHUNK: Final[int] = 1 << 16


def streaming_field() -> ConfigField:
    """The top-level 'streaming' setting."""
    return ConfigField(
        type="boolean",
        description="Set true to write each tab a slice of rows at a time, so a tab of hundreds of thousands "
        "of rows does not fill the memory. The cells are the same. Some settings are refused with it.",
        default=False,
    )


def tab_streaming_field() -> ConfigField:
    """The sheet-entry 'streaming' setting: this one tab written a slice of rows at a time."""
    return ConfigField(
        type="boolean",
        description="Set true to write this tab a slice of rows at a time, while the other tabs are built as usual. "
        "The cells are the same. Some settings are refused on this tab.",
    )


def is_streamed(config: Mapping[str, Any], entry: Mapping[str, Any]) -> bool:
    """Whether a sheet entry's tab is written a slice at a time: the whole workbook is, or the entry says so."""
    return bool(config.get(STREAMING) or entry.get(STREAMING))


def overflow_field() -> ConfigField:
    """The sheet-entry 'overflow' setting."""
    return ConfigField(
        type="object",
        description="On a streamed tab: rows past the most a tab holds go on to new tabs, such as "
        "{sheet: 'Ledger *', start: 2}. Left out, too many rows stop the run.",
        fields={
            "sheet": ConfigField(
                type="string",
                description="The name of each new tab, with one '*' for its number, such as 'Ledger *'.",
                required=True,
                non_empty=True,
            ),
            "start": ConfigField(
                type="integer",
                description="The number the first new tab gets. Left out, 2.",
            ),
        },
    )


STREAMING_NOTES: Final[tuple[str, ...]] = (
    "'streaming: true' writes each tab a slice of rows at a time, so memory stays flat. Use it for a tab of "
    "hundreds of thousands of rows. The workbook holds the same cells as without it: the same values, "
    "number formats, fonts, fills, borders, widths, frozen panes, filters, tables and saved formula figures.",
    "With 'streaming', a tab is one table under its title rows. 'template', 'blocks', 'cells', 'header_band', "
    "'heading_labels', 'heading_labels_from', 'orientation: columns', "
    "'kind: notes' and 'kind: fields' are refused, and so is every formula but 'value', and 'refs': each of "
    "those reads the whole tab, other rows or other tabs.",
    "'overflow' carries rows past the most a tab holds (1,048,575 under a heading in row 1) on to new tabs: "
    "{sheet: 'Ledger *', start: 2} names them 'Ledger 2', 'Ledger 3' and so on. Each new tab repeats the "
    "title rows and headings and has the same look; 'fit_widths' measures every row, so all of them share "
    "the widths. A name a tab cannot take, or one another tab has, is refused before anything is written.",
    "'overflow' needs 'streaming'. It cannot be used with 'sheet_name_from', or with a table 'name', since each "
    "new tab needs a table of its own name.",
    "'streaming: true' on a sheet entry streams that tab alone. The other tabs are built in memory as usual, with "
    "every setting, in the same workbook, such as a cover of notes, a tab of blocks and one long plain tab. The "
    "streamed tab is refused what a streamed workbook refuses, and 'template_tab'; the other tabs are not. A "
    "formula on another tab may read the streamed tab's table, unless the tab has 'overflow': then no one range "
    "holds its rows, so a formula naming its port, or a 'terms' row naming its tab, is refused before anything is "
    "written. With a 'template', the streamed tab may replace a template tab, and 'overflow' is refused.",
)


# ---------------------------------------------------------------------------
# Checks on the configuration
# ---------------------------------------------------------------------------


def validate_streaming(config: Mapping[str, Any]) -> None:
    """Refuse a setting a streamed tab cannot write, naming it, and an 'overflow' that cannot work.

    A tab is streamed when the whole workbook is ('streaming' at the top) or its own sheet entry says so.
    """
    whole = bool(config.get(STREAMING))
    for entry in config["sheets"]:
        overflow = entry.get(OVERFLOW)
        if overflow is None:
            continue
        sheet = entry["sheet"]
        if not is_streamed(config, entry):
            raise ConfigError(
                f"write_excel was given 'overflow' on tab {sheet!r} without 'streaming: true'; rows go on to new tabs "
                f"only from a streamed tab. Set streaming: true on the step or on that sheet entry, or take 'overflow' out."
            )
        pattern = overflow["sheet"]
        if pattern.count("*") != 1:
            raise ConfigError(
                f"write_excel was given 'overflow' sheet {pattern!r} on tab {sheet!r}; it must hold one '*', which "
                f"each new tab's number takes the place of, such as 'Ledger *'."
            )
        start = _start(overflow)
        if start < 0:
            raise ConfigError(f"write_excel was given 'overflow' start {start} on tab {sheet!r}; it must be 0 or more.")
        validate_tab_name(pattern.replace("*", str(start)))
        if entry.get("sheet_name_from") is not None:
            raise ConfigError(
                f"write_excel was given 'overflow' with 'sheet_name_from' on tab {sheet!r}; every tab per value would "
                f"name its new tabs alike. Leave one of them out."
            )
        if (entry.get("table") or {}).get("name") is not None:
            raise ConfigError(
                f"write_excel was given a table 'name' with 'overflow' on tab {sheet!r}; each new tab needs a table of "
                f"its own name. Leave 'name' out, and each table is named after its tab."
            )
        if config.get("template") is not None:
            raise ConfigError(
                f"write_excel was given 'overflow' on tab {sheet!r} with a 'template'; a new tab could take the name of "
                f"a template tab. Leave 'template' out, or take 'overflow' out."
            )
    if whole and config.get("template") is not None:
        raise ConfigError(
            "write_excel was given 'template' with 'streaming: true'; a streamed workbook starts from nothing, since a "
            "template must be read whole. Leave one of them out, or set 'streaming: true' on the long tab's sheet "
            "entry alone."
        )
    for entry in config["sheets"]:
        if is_streamed(config, entry):
            _refuse_on_streamed_tab(entry)


def _refuse_on_streamed_tab(entry: Mapping[str, Any]) -> None:
    """Refuse a setting a streamed tab cannot write: each needs the whole tab in memory, other rows or other tabs."""
    sheet = entry["sheet"]
    if entry.get("kind") in ("notes", "fields"):
        raise ConfigError(
            f"write_excel was given 'kind: {entry['kind']}' on tab {sheet!r} with 'streaming: true'; a streamed tab "
            f"is one table. Write that tab with another write_excel step, or leave 'streaming' out."
        )
    if entry.get("orientation") == "columns":
        raise ConfigError(
            f"write_excel was given 'orientation: columns' on tab {sheet!r} with 'streaming: true'; a streamed tab "
            f"writes its rows downward. Take 'orientation' out, or leave 'streaming' out."
        )
    if entry.get("template_tab") is not None:
        raise ConfigError(
            f"write_excel was given 'template_tab' on tab {sheet!r} with 'streaming: true'; a streamed tab is written "
            f"new, not filled into a template tab. Take 'template_tab' out, or leave 'streaming' out."
        )
    for name in _REFUSED_SETTINGS:
        if entry.get(name):
            raise ConfigError(
                f"write_excel was given {name!r} on tab {sheet!r} with 'streaming: true'; a streamed tab is one "
                f"table under its title rows. Take {name!r} out, or leave 'streaming' out."
            )
    for index, rule in enumerate(entry.get("formulas") or ()):
        where = f"'formulas' rule {index + 1} on tab {sheet!r}"
        other = [kind for kind in _KINDS if kind != "value" and rule.get(kind) is not None]
        if other:
            raise ConfigError(
                f"write_excel was given {other[0]!r} in {where} with 'streaming: true'; a streamed tab takes only "
                f"'value' formulas, which read their own row. {other[0]!r} reads other rows or tabs."
            )
        if rule.get("refs"):
            raise ConfigError(
                f"write_excel was given 'refs' in {where} with 'streaming: true'; a ref reads a cell of another "
                f"row or tab. Make the figure a column of the port instead."
            )


def _start(overflow: Mapping[str, Any]) -> int:
    start = overflow.get("start")
    return _FIRST_CONTINUATION if start is None else int(start)


def overflows(entry: Mapping[str, Any]) -> bool:
    """Whether rows past the most a tab holds go on to new tabs."""
    return entry.get(OVERFLOW) is not None


# ---------------------------------------------------------------------------
# Where each row goes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Part:
    """One tab a streamed tab's rows go to: its name, its first row of the port, and its rows."""

    sheet: str
    start: int
    frame: pl.DataFrame


def _placed(tab: Tab) -> Placed:
    return place_tables(tab.entry, tab.frame, (), lambda spec, frame: written_columns(spec, frame).width)[0]


def _parts(tab: Tab, tab_rows: int) -> list[_Part]:
    """The tab, and with 'overflow' each new tab the rows past its limit go to.

    `tab_rows` is the most data rows a tab holds under a heading in row 1; title rows take from it.
    """
    limit = tab_rows - (_placed(tab).top - 1)
    if not overflows(tab.entry) or tab.frame.height <= limit:
        return [_Part(tab.sheet, 0, tab.frame)]
    overflow = tab.entry[OVERFLOW]
    parts = []
    for number, start in enumerate(range(0, tab.frame.height, limit)):
        sheet = tab.sheet if number == 0 else overflow["sheet"].replace("*", str(_start(overflow) + number - 1))
        parts.append(_Part(sheet, start, tab.frame.slice(start, limit)))
    return parts


def _slices(tab: Tab, part: _Part) -> Iterator[tuple[int, pl.DataFrame]]:
    """Each slice of a part's rows, with the row of the tab its first row goes on."""
    top = _placed(tab).top
    for offset in range(0, part.frame.height, _SLICE_ROWS):
        yield top + offset, part.frame.slice(offset, _SLICE_ROWS)


def _formula_spec(tab: Tab) -> Mapping[str, Any]:
    """The tab's settings with the formula rules for columns 'drop_empty_columns' left out taken off, as the normal writer does."""
    return without_dropped(tab.entry, tab.dropped.get(tab.entry["port"], ()))


def _slice_formulas(tab: Tab, sheet: str, top: int, rows: pl.DataFrame) -> list[Any]:
    """The formula cells of one slice, each checked against the flow's figure."""
    spec = _formula_spec(tab)
    if not spec.get("formulas"):
        return []
    placement = Placement(sheet, top, _placed(tab).left, written_columns(spec, rows), rows)
    return formula_cells(placement, spec, {}, None)


def check_streamed(book: Book, written: Sequence[Tab], tab_rows: int) -> None:
    """Refuse, before any file is written, a new tab's name a workbook cannot take or already has, two
    tables of one name, and a formula giving another figure than the flow's, a slice at a time."""
    name = Path(book.path).name
    sheets = {tab.sheet.casefold(): tab.sheet for tab in book.tabs}
    tables = {table_name(tab.entry, tab.sheet).casefold(): tab.sheet for tab in book.tabs if tab.entry.get("table") is not None}
    for tab in written:
        for part in _parts(tab, tab_rows)[1:]:
            problem = tab_name_problem(part.sheet)
            if problem is not None:
                raise ConfigError(
                    f"write_excel cannot name a new tab {part.sheet!r} in '{name}', from 'overflow' on tab {tab.sheet!r}: "
                    f"{problem}. Shorten the 'overflow' sheet"
                )
            if part.sheet.casefold() in sheets:
                raise ConfigError(
                    f"write_excel would name a new tab {part.sheet!r} in '{name}', from 'overflow' on tab {tab.sheet!r}, "
                    f"but the workbook already has the tab {sheets[part.sheet.casefold()]!r}; a workbook compares tab "
                    f"names ignoring capitals. Give 'overflow' another sheet"
                )
            sheets[part.sheet.casefold()] = part.sheet
            if tab.entry.get("table") is not None:
                table = table_name(tab.entry, part.sheet)
                if table.casefold() in tables:
                    raise DataError(
                        f"write_excel would make two tables named {table!r} in '{name}', on tabs "
                        f"{tables[table.casefold()]!r} and {part.sheet!r}; a spreadsheet compares table names ignoring "
                        f"case. Give 'overflow' another sheet",
                        offending=None,
                        total=len(book.tabs),
                    )
                tables[table.casefold()] = part.sheet
        for part in _parts(tab, tab_rows):
            for top, rows in _slices(tab, part):
                _slice_formulas(tab, part.sheet, top, rows)


# ---------------------------------------------------------------------------
# Writing it
# ---------------------------------------------------------------------------


@dataclass
class _Figures:
    """The flow's figures a tab's formula cells are saved with, by column letter, and how many there are."""

    top: int
    columns: dict[str, pl.Series] = field(default_factory=dict)
    count: int = 0

    def figure(self, letters: str, row: int) -> float | None:
        column = self.columns.get(letters)
        return None if column is None else column[row - self.top - 1]


def write_streamed(config: Mapping[str, Any], book: Book, written: Sequence[Tab], tab_rows: int) -> None:
    """Write one workbook's tabs a slice of rows at a time, and save it as the normal writer does.

    `written` holds the tabs to write, in the order the workbook shows them; `tab_rows` the most data
    rows a tab holds under a heading in row 1.
    """
    import openpyxl

    workbook = openpyxl.Workbook(write_only=True)
    figures: dict[str, _Figures] = {}
    styles = text_styles(config)
    for tab in written:
        look = _Look(workbook, tab, styles)
        for part in _parts(tab, tab_rows):
            figures[part.sheet] = _write_part(workbook.create_sheet(part.sheet), tab, part, look)
    save_streamed(workbook, book.path, figures, config)


def stream_tab(workbook: Any, placeholder: Any, tab: Tab, tab_rows: int, styles: Mapping[str, Mapping[str, Any]]) -> tuple[list[Any], dict[str, Any]]:
    """Write one streamed tab into a workbook built in memory, in place of `placeholder`, an empty tab.

    The tab, and each new tab 'overflow' makes, is a write-only sheet: its rows go to a temporary file a
    slice at a time, and the save copies them into the workbook. Returns the sheets made, in order, and
    the figures their formula cells are saved with, for `save_streamed`.
    """
    from openpyxl.worksheet._write_only import WriteOnlyWorksheet

    where = workbook._sheets.index(placeholder)
    workbook.remove(placeholder)
    # Worked out on a scratch tab of this workbook, so every look is one of its own styles.
    look = _Look(workbook, tab, styles)
    sheets, figures = [], {}
    for offset, part in enumerate(_parts(tab, tab_rows)):
        # Made after the placeholder is gone, so the name is free and kept exactly.
        sheet = WriteOnlyWorksheet(workbook, part.sheet)
        workbook._sheets.insert(where + offset, sheet)
        figures[part.sheet] = _write_part(sheet, tab, part, look)
        sheets.append(sheet)
    return sheets, figures


class _Look:
    """How a tab looks, worked out once by the normal writer on a scratch tab of the same workbook.

    The scratch tab holds one data row per different set of 'when' values; every row of the port
    with that set takes that row's look. Values are left out of the scratch rows, so nothing about
    a value (a text starting with '=') is copied.
    """

    def __init__(self, workbook: Any, tab: Tab, styles: Mapping[str, Mapping[str, Any]]) -> None:
        from openpyxl.worksheet.worksheet import Worksheet

        entry, frame = tab.entry, tab.frame
        placed = _placed(tab)
        self.top, self.left = placed.top, placed.left
        self.columns = written_columns(entry, frame).columns
        keys = list(when_columns(entry))
        if keys:
            flags = frame.select(pl.col(name).fill_null(False) for name in keys)
            firsts = flags.with_row_index("__row").group_by(keys, maintain_order=True).agg(pl.col("__row").first())
            self.keys = flags.join(firsts.with_row_index("__key").drop("__row"), on=keys, how="left", maintain_order="left")["__key"]
            rows = firsts["__row"]
        else:
            self.keys = None
            rows = pl.Series([0] if frame.height else [], dtype=pl.UInt32)
        sample = frame[rows].with_columns(pl.lit(None, dtype).alias(name) for name, dtype in frame.schema.items() if name in self.columns)
        # The table is made on the real tab, with its real rows; a scratch one would take its name.
        spec = {**entry, "table": None}
        scratch = Worksheet(workbook, title="scratch")
        write_planned_tab(scratch, spec, [Placed(spec, sample, self.top, self.left)], {}, {}, styles)
        self.views = scratch.views
        self.properties = scratch.sheet_properties
        self.autofilter = bool(scratch.auto_filter.ref)
        width = scratch.max_column
        self.heading_rows = [
            [cell if cell.value is not None or cell.has_style else None for cell in row]
            for row in scratch.iter_rows(min_row=1, max_row=self.top, max_col=width)
        ]
        self.heights = [scratch.row_dimensions[row].height if row in scratch.row_dimensions else None for row in range(1, self.top + 1)]
        self.looks = [
            [scratch.cell(row=self.top + 1 + index, column=self.left + offset)._style for offset in range(len(self.columns))]
            for index in range(len(rows))
        ]


def _write_part(worksheet: Any, tab: Tab, part: _Part, look: _Look) -> _Figures:
    """Write one streamed tab into its write-only sheet: its title rows and headings, then its rows a slice at a time."""
    from copy import deepcopy

    from openpyxl.cell.cell import Cell
    from openpyxl.utils import get_column_letter

    entry = tab.entry
    worksheet.views = deepcopy(look.views)
    worksheet.sheet_properties = deepcopy(look.properties)
    written = written_columns(entry, tab.frame)
    # Every part takes the widths of all the rows, so the new tabs look like the first.
    _set_widths(worksheet, written, entry, look.left, {})
    hide_columns(worksheet, written, entry, look.left)
    last = get_column_letter(look.left + len(look.columns) - 1)
    if look.autofilter:
        worksheet.auto_filter.ref = f"{get_column_letter(look.left)}{look.top}:{last}{look.top + part.frame.height}"
    if entry.get("table") is not None:
        rows = written_columns(entry, part.frame)
        with warnings.catch_warnings():
            # openpyxl warns that a write-only table needs its columns named; they are, just below.
            warnings.simplefilter("ignore")
            _add_table(worksheet, rows, entry, look.top, look.left, table_name(entry, part.sheet))
        table = worksheet.tables[table_name(entry, part.sheet)]
        table._initialise_columns()
        for column, name in zip(table.tableColumns, look.columns, strict=True):
            column.name = str(name)

    height = entry.get("row_height")
    for row, (cells, rise) in enumerate(zip(look.heading_rows, look.heights, strict=True), start=1):
        copied = []
        for cell in cells:
            if cell is None:
                copied.append(None)
                continue
            made = Cell(worksheet, row=1, column=1, value=cell.value, style_array=cell._style)
            made.data_type = cell.data_type
            copied.append(made)
        _append(worksheet, row, copied, rise)

    figures = _Figures(look.top)
    for name in _formula_columns(_formula_spec(tab), written):
        letter = get_column_letter(look.left + look.columns.index(name))
        figures.columns[letter] = written_columns(entry, part.frame)[name].cast(pl.Float64)
    padding = [None] * (look.left - 1)
    for top, rows in _slices(tab, part):
        formulas = {(formula.row, formula.column): formula.text for formula in _slice_formulas(tab, part.sheet, top, rows)}
        figures.count += len(formulas)
        keys = look.keys.slice(part.start + top - look.top, rows.height).to_list() if look.keys is not None else None
        for index, values in enumerate(written_columns(entry, rows).iter_rows()):
            row = top + 1 + index
            styled = look.looks[keys[index] if keys is not None else 0]
            cells: list[Any] = list(padding)
            for offset, (value, style) in enumerate(zip(values, styled, strict=True)):
                text = formulas.get((row, look.left + offset))
                if text is not None:
                    value = f"={text}"
                elif value == "":
                    value = None
                cell = Cell(worksheet, row=1, column=1, value=value, style_array=style)
                # Setting a date swaps a number format that is not a date's for one of openpyxl's. The normal
                # writer sets the format after the value, and a cell only takes dates whose column has one.
                cell._style.numFmtId = style.numFmtId
                if text is None and isinstance(value, str):
                    _as_text_if_formula_like(cell)
                cells.append(cell)
            _append(worksheet, row, cells, height)
    return figures


def _formula_columns(entry: Mapping[str, Any], written: pl.DataFrame) -> set[str]:
    """Every column a formula rule fills: by 'column', 'columns' or 'column_type'."""
    from ._workbook_formulas import _per_column

    return {rule["column"] for rule in _per_column(entry, written)}


def _append(worksheet: Any, row: int, cells: list[Any], height: float | None) -> None:
    """Write one row, at `height` if one is given. The height is let go once the row is written."""
    if height is not None:
        worksheet.row_dimensions[row].height = height
    worksheet.append(cells)
    if height is not None:
        del worksheet.row_dimensions[row]


def save_streamed(
    workbook: Any,
    path: str,
    figures: Mapping[str, _Figures],
    access: Mapping[str, Any],
    *,
    template: str | None = None,
    saved_values: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    """Save a workbook holding streamed tabs to `path` as the normal writer does: the same bytes on a
    rerun, each formula cell holding the flow's figure, owner-only when asked.

    `figures` gives each streamed tab's formula figures; `saved_values` each tab built in memory's,
    by cell. A streamed tab's part is copied a piece at a time, so it is never held whole. The moment
    the workbook was made is the template's own, or none.
    """
    figures = {sheet: found for sheet, found in figures.items() if found.count}
    created = _created_in(template)
    with tempfile.TemporaryDirectory() as folder:
        raw, stable = Path(folder) / "raw.xlsx", Path(folder) / "stable.xlsx"
        _save_raw(workbook, raw)
        with zipfile.ZipFile(raw) as saved, zipfile.ZipFile(stable, "w", zipfile.ZIP_DEFLATED) as out:
            parts = sheet_parts(saved) if figures or saved_values else {}
            filled = {parts[sheet]: found for sheet, found in figures.items()}
            values = {parts[sheet]: cells for sheet, cells in (saved_values or {}).items() if cells}
            for item in saved.infolist():
                part = zipfile.ZipInfo(item.filename, date_time=_FIXED_TIME)
                part.compress_type = zipfile.ZIP_DEFLATED
                part.external_attr = 0o600 << 16
                with saved.open(item) as source, out.open(part, "w", force_zip64=item.file_size > 1 << 30) as target:
                    if item.filename == _CORE_PROPERTIES:
                        target.write(_CREATED.sub(lambda found: b"" if created is None else found.group(1) + created + found.group(3), _MODIFIED.sub(b"", source.read())))
                    elif item.filename in filled:
                        _fill_figures(source, target, filled[item.filename], item.filename)
                    elif item.filename in values:
                        target.write(_with_saved_values(source.read(), values[item.filename]))
                    else:
                        shutil.copyfileobj(source, target, _CHUNK)
        with open(stable, "rb") as source, opened_for_writing(path, access, "write_excel") as target:
            shutil.copyfileobj(source, target, _CHUNK)


def _save_raw(workbook: Any, path: Path) -> None:
    """Save a workbook as openpyxl does, a write-only sheet in a normal workbook included.

    openpyxl's writer asks the workbook, not the sheet, whether a sheet is write-only, so a normal
    workbook holding one is saved by a writer that asks the sheet. A write-only workbook saves as usual.
    """
    if workbook.write_only:
        workbook.save(path)
        return
    from openpyxl.drawing.spreadsheet_drawing import SpreadsheetDrawing
    from openpyxl.worksheet._write_only import WriteOnlyWorksheet
    from openpyxl.writer.excel import ExcelWriter

    class _Writer(ExcelWriter):  # type: ignore[misc]
        def write_worksheet(self, ws: Any) -> None:
            if not isinstance(ws, WriteOnlyWorksheet):
                super().write_worksheet(ws)
                return
            ws._drawing = SpreadsheetDrawing()
            ws._drawing.charts = ws._charts
            ws._drawing.images = ws._images
            if not ws.closed:
                ws.close()
            writer = ws._writer
            ws._rels = writer._rels
            self._archive.write(writer.out, ws.path[1:])
            self.manifest.append(ws)
            writer.cleanup()

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        _Writer(workbook, archive).write_data()


def _fill_figures(source: Any, target: Any, figures: _Figures, part: str) -> None:
    """Copy a sheet's XML, filling each formula cell's empty saved value with the flow's figure, whole rows at a time."""
    placed = 0

    def filled(found: re.Match[bytes]) -> bytes:
        nonlocal placed
        letters, row = re.match(r"([A-Z]+)([0-9]+)", found.group(1).decode()).groups()  # type: ignore[union-attr]
        figure = figures.figure(letters, int(row))
        if figure is None:
            return found.group(0)
        placed += 1
        return found.group(0)[: -len(found.group(3))] + b"<v>" + repr(float(figure)).encode() + b"</v>"

    pending = b""
    while chunk := source.read(_CHUNK):
        pending += chunk
        end = pending.rfind(b"</row>")
        if end < 0:
            continue
        end += len(b"</row>")
        target.write(_FORMULA_CELL.sub(filled, pending[:end]))
        pending = pending[end:]
    target.write(_FORMULA_CELL.sub(filled, pending))
    if placed != figures.count:
        raise RuntimeError(f"write_excel could save the figure of {placed} of the {figures.count} formula cells in {part}; the file was not written")


# ---------------------------------------------------------------------------
# The worked example
# ---------------------------------------------------------------------------

_STREAMED_PATH: Final[str] = f"{SCRATCH_TOKEN}/ledger.xlsx"


def streamed_example() -> WorkedExample:
    return WorkedExample(
        scenario="write a long ledger a slice of rows at a time, carrying rows past a tab's limit on to new tabs",
        configuration={
            "path": _STREAMED_PATH,
            "streaming": True,
            "sheets": [
                {
                    "port": "ledger",
                    "sheet": "Ledger",
                    "formats": [{"column": "amount", "format": "#,##0.00"}],
                    "header": {"bold": True},
                    "freeze": "A2",
                    "overflow": {"sheet": "Ledger *", "start": 2},
                }
            ],
        },
        explanation="The rows are written a slice at a time, so a ledger of a million rows does not fill the "
        "memory. The tab looks just as it would without 'streaming'. Rows past the most a tab holds would go on "
        "to 'Ledger 2', 'Ledger 3' and so on, each with the headings again; these three rows fit on one tab.",
        inputs=Ports(
            {
                "ledger": pl.DataFrame(
                    {"account": ["4000", "4000", "1000"], "month": ["2026-01", "2026-02", "2026-01"], "amount": [1234.56, -40.0, 1194.56]}
                )
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_STREAMED_PATH, WRITTEN)])}),
    )


_PACK_PATH: Final[str] = f"{SCRATCH_TOKEN}/pack.xlsx"


def tab_streamed_example() -> WorkedExample:
    return WorkedExample(
        scenario="stream one long tab of a pack, beside a cover tab built as usual",
        configuration={
            "path": _PACK_PATH,
            "sheets": [
                {"port": "cover", "sheet": "READ ME", "kind": "notes"},
                {
                    "port": "ledger",
                    "sheet": "Ledger",
                    "streaming": True,
                    "formats": [{"column": "amount", "format": "#,##0.00"}],
                    "freeze": "A2",
                },
            ],
        },
        explanation="Only the Ledger tab is written a slice of rows at a time, so a ledger of a quarter of a million "
        "rows does not fill the memory. The cover is a notes tab, which a streamed tab cannot be; it is built as usual, "
        "in the same workbook. Both tabs look just as they would without 'streaming'.",
        inputs=Ports(
            {
                "cover": pl.DataFrame({"text": ["Ledger 2026-01", "Amounts are in EUR."], "style": ["h1", None]}),
                "ledger": pl.DataFrame(
                    {"account": ["4000", "4000", "1000"], "month": ["2026-01", "2026-02", "2026-01"], "amount": [1234.56, -40.0, 1194.56]}
                ),
            }
        ),
        outputs=Ports({WRITTEN_PORT: receipt([(_PACK_PATH, WRITTEN)])}),
    )

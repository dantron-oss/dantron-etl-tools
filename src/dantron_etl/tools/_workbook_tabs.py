"""write_excel: writing one planned tab: title rows over a table, or a notes tab of styled paragraphs.

A table tab is the port's rows under their headings, with the sheet entry's formats, layout and
styles. Title rows, when given, sit above the headings, which move down to make room. A notes tab
('kind: notes') is a cover page: one paragraph per row, styled by the row's 'style'.

Why: docs/design/tools.md#write_excel
"""

from collections.abc import Mapping, Sequence
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, DataError
from ._workbook_cells import write_tab, write_text
from ._workbook_layout import lay_out_tab
from ._workbook_place import Placed, cell_at, write_band
from ._workbook_rules import format_rules
from ._workbook_style import apply_row_formats, apply_style, style_tab, written_columns

#: The named text styles a title row or a notes paragraph may take.
TEXT_STYLES: Final[Mapping[str, Mapping[str, Any]]] = {
    "h1": {"bold": True, "size": 14},
    "h2": {"bold": True, "size": 12},
    "body": {},
    "note": {"italic": True, "font_colour": "#595959"},
    "warn": {"bold": True, "font_colour": "#9C0006"},
}
#: How wide a notes tab's one column is, in characters.
_NOTES_WIDTH: Final[float] = 100
#: The settings a notes tab may take. Everything else is about a table, and a notes tab has none.
NOTES_SETTINGS: Final[frozenset[str]] = frozenset(
    {"port", "sheet", "kind", "allow_empty", "omit_when_empty", "first", "font", "gridlines"}
)


def first_data_row(entry: Mapping[str, Any]) -> int:
    """The row a table's headings go in: under the title rows, or row 1."""
    return len(entry.get("title") or ()) + 1


def write_planned_tab(
    worksheet: Any,
    entry: Mapping[str, Any],
    tables: Sequence[Placed],
    names: Mapping[str, str | None],
    frames: Mapping[str, pl.DataFrame],
) -> None:
    """Write one tab of a planned workbook: a notes tab, or title rows, fixed cells and tables.

    `tables` are placed already; `names` holds each table's spreadsheet-table name by port; `frames`
    holds every port, for the header bands.
    """
    if entry.get("kind") == "notes":
        _write_notes(worksheet, entry, tables[0].frame)
        return
    for row, line in enumerate(entry.get("title") or (), start=1):
        apply_style(write_text(worksheet, row, 1, line["text"]), TEXT_STYLES[line.get("style") or "body"])
    for cell in entry.get("cells") or ():
        row, column = cell_at(cell["at"], "")
        apply_style(write_text(worksheet, row, column, cell["text"]), TEXT_STYLES[cell.get("style") or "body"])
    for table in tables:
        spec, frame = table.spec, table.frame
        written = written_columns(spec, frame)
        # Values and number formats first; then layout and styles, which must never change either.
        write_tab(worksheet, written, format_rules(spec), table.top, table.left)
        apply_row_formats(worksheet, written, frame, spec, table.top, table.left)
        lay_out_tab(worksheet, written, spec, table.top, table.left, table=names.get(spec["port"]))
        style_tab(worksheet, written, frame, spec, table.top, table.left)
        if spec.get("header_band") is not None:
            write_band(worksheet, table, written, frames[spec["header_band"]["port"]], apply_style)


def _write_notes(worksheet: Any, entry: Mapping[str, Any], frame: pl.DataFrame) -> None:
    """One paragraph per row in column A, wrapped, in the row's style; a missing text is a blank line."""
    from openpyxl.styles import Alignment

    worksheet.column_dimensions["A"].width = _NOTES_WIDTH
    font = entry.get("font")
    styles = frame["style"].to_list() if "style" in frame.columns else [None] * frame.height
    for row, (text, style) in enumerate(zip(frame["text"].to_list(), styles, strict=True), start=1):
        cell = write_text(worksheet, row, 1, text)
        if font is not None:
            apply_style(cell, {"font_name": font.get("name"), "size": font.get("size")})
        apply_style(cell, TEXT_STYLES[style or "body"])
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    if entry.get("gridlines") is False:
        worksheet.sheet_view.showGridLines = False


def validate_notes_entry(entry: Mapping[str, Any]) -> None:
    """Refuse a setting a notes tab cannot use, naming it."""
    stray = sorted(name for name, value in entry.items() if value is not None and name not in NOTES_SETTINGS)
    if stray:
        raise ConfigError(
            f"write_excel was given {', '.join(map(repr, stray))} on the notes tab {entry['sheet']!r}; a notes tab "
            f"is paragraphs, not a table, so it takes only {', '.join(sorted(NOTES_SETTINGS - {'port', 'sheet', 'kind'}))}."
        )


def validate_notes_columns(entry: Mapping[str, Any], frame: pl.DataFrame) -> None:
    """Refuse a notes port without a text column 'text', or with a 'style' the tab does not know."""
    sheet, port = entry["sheet"], entry["port"]
    for name, required in (("text", True), ("style", False)):
        if name not in frame.columns:
            if required:
                raise ConfigError(
                    f"write_excel needs a column 'text' on port {port!r} for the notes tab {sheet!r}, one paragraph "
                    f"per row; it carries: {', '.join(frame.columns)}"
                )
            continue
        if frame.schema[name] != pl.String:
            raise ConfigError(
                f"write_excel needs column {name!r} on port {port!r}, for the notes tab {sheet!r}, to hold text; "
                f"it holds {frame.schema[name]}"
            )
    extra = [name for name in frame.columns if name not in ("text", "style")]
    if extra:
        raise ConfigError(
            f"write_excel was given columns {', '.join(map(repr, extra))} on port {port!r} for the notes tab "
            f"{sheet!r}, which shows only 'text' in the style 'style'. Leave them out with select_columns first"
        )
    if "style" in frame.columns:
        unknown = frame.filter(pl.col("style").is_not_null() & ~pl.col("style").is_in(sorted(TEXT_STYLES)))
        if unknown.height:
            raise DataError(
                f"write_excel was given the style {unknown['style'][0]!r} on the notes tab {sheet!r}; a style is "
                f"one of {', '.join(TEXT_STYLES)}, or empty for body text",
                offending=unknown,
                total=frame.height,
            )

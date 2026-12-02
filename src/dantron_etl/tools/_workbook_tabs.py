"""write_excel: writing one planned tab: title rows over a table, or a notes tab of styled paragraphs.

A table tab is the port's rows under their headings, with the sheet entry's formats, layout and
styles, or turned, its names down one column ('orientation: columns'). Title rows, when given, sit
above the headings, which move down to make room. A notes tab ('kind: notes') is a cover page: one
paragraph per row, styled by the row's 'style'. A named text style with a 'row_height' gives every
row written in it at least that height.

Why: docs/design/tools.md#write_excel
"""

import math
from collections.abc import Mapping, Sequence
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, DataError
from ._workbook_cells import GENERAL, write_tab, write_text
from ._workbook_columns import hide_columns
from ._workbook_date_headings import write_date_headings
from ._workbook_layout import lay_out_tab
from ._workbook_place import Placed, cell_at, write_band
from ._workbook_rules import column_formats, format_rules, resolve_rules
from ._workbook_style import apply_row_formats, apply_style, style_tab, written_columns

#: The named text styles a title row or a notes paragraph may take.
TEXT_STYLES: Final[Mapping[str, Mapping[str, Any]]] = {
    "h1": {"bold": True, "size": 14},
    "h2": {"bold": True, "size": 12},
    "body": {},
    "note": {"italic": True, "font_colour": "#595959"},
    "warn": {"bold": True, "font_colour": "#9C0006"},
    "label": {"bold": True},
}
#: The default font size, and a line's height for each point of it: 15 points for 11-point text.
_BODY_SIZE: Final[float] = 11
_LINE_HEIGHT: Final[float] = 15 / 11
#: How wide a notes tab's one column is, in characters, unless 'notes_width' says otherwise.
_NOTES_WIDTH: Final[float] = 100
#: The settings a notes tab may take. Everything else is about a table, and a notes tab has none.
NOTES_SETTINGS: Final[frozenset[str]] = frozenset(
    {
        "port", "sheet", "kind", "allow_empty", "omit_when_empty", "first", "font", "gridlines", "blocks", "cells",
        "wrap_paragraphs", "tab_colour", "row_height", "notes_width", "paragraph_heights", "template_tab", "clear",
    }
)


def first_data_row(entry: Mapping[str, Any]) -> int:
    """The row a table's headings go in: under the title rows, or row 1."""
    return len(entry.get("title") or ()) + 1


def text_styles(config: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """The named text styles, with the workbook's own changes to them laid over the defaults."""
    changes = config.get("text_styles") or {}
    return {
        name: {**style, **{key: value for key, value in (changes.get(name) or {}).items() if value is not None}}
        for name, style in TEXT_STYLES.items()
    }


def write_planned_tab(
    worksheet: Any,
    entry: Mapping[str, Any],
    tables: Sequence[Placed],
    names: Mapping[str, str | None],
    frames: Mapping[str, pl.DataFrame],
    styles: Mapping[str, Mapping[str, Any]] = TEXT_STYLES,
    *,
    fill: bool = False,
) -> None:
    """Write one tab of a planned workbook: notes paragraphs or title rows, fixed cells, and tables.

    `tables` are placed already, a notes tab's paragraphs first; `names` holds each table's
    spreadsheet-table name by port; `frames` holds every port, for the header bands; `styles` the
    named text styles. With `fill` the tab is a template's, filled in place: a cell keeps its own
    number format unless a rule sets one.
    """
    if entry.get("kind") == "notes":
        _write_notes(worksheet, entry, tables[0].frame, styles)
        tables = tables[1:]
    elif entry.get("kind") == "fields":
        _write_fields(worksheet, entry, tables[0], styles, fill=fill)
        tables = tables[1:]
    # Every text on the tab takes the tab's font, unless its text style sets its own name or size.
    font = entry.get("font")
    for row, line in enumerate(entry.get("title") or (), start=1):
        _styled_text(worksheet, row, _title_column(line, 1), line["text"], styles[line.get("style") or "body"], font)
    for cell in entry.get("cells") or ():
        row, column = cell_at(cell["at"], "")
        _styled_text(worksheet, row, column, cell["text"], styles[cell.get("style") or "body"], font)
    for table in tables:
        spec, frame = table.spec, table.frame
        for offset, line in enumerate(spec.get("title") or () if table.title_rows else ()):
            at = _title_column(line, table.left)
            _styled_text(worksheet, table.start + offset, at, line["text"], styles[line.get("style") or "body"], font)
        if table.turned:
            _write_turned(worksheet, table)
            continue
        written = written_columns(spec, frame)
        # Values and number formats first; then layout and styles, which must never change either.
        write_tab(worksheet, written, format_rules(spec), table.top, table.left, headings=table.heading_rows == 1, fill=fill)
        for name, label in table.labels.items():
            # The heading cell shows the label; the column keeps its name for every rule and formula.
            write_text(worksheet, table.top, table.left + written.columns.index(name), label)
        apply_row_formats(worksheet, written, frame, spec, table.top, table.left)
        lay_out_tab(worksheet, written, spec, table.top, table.left, table=names.get(spec["port"]), labels=table.labels)
        hide_columns(worksheet, written, spec, table.left)
        style_tab(worksheet, written, frame, spec, table.top, table.left)
        for name in spec.get("blank_headings") or ():
            if name not in written.columns:
                # Left out of this file by 'drop_empty_columns'.
                continue
            # No text. Left out, none of the heading's look either; 'blank_headings_styled' keeps the look.
            blank = worksheet.cell(row=table.top, column=table.left + written.columns.index(name))
            blank.value = None
            if not spec.get("blank_headings_styled"):
                blank.style = "Normal"
        # After the labels and blank headings, which win over a date heading.
        write_date_headings(worksheet, spec, written, table.top, table.left, table.labels)
        if spec.get("header_band") is not None:
            write_band(worksheet, table, written, frames[spec["header_band"]["port"]], apply_style)
        height = (spec.get("header") or {}).get("height")
        if height is not None:
            at_least(worksheet, table.top, height)
    _finish_tab(worksheet, entry)


def at_least(worksheet: Any, row: int, height: float | None) -> None:
    """Make a row at least `height` points high; a row already taller keeps its height."""
    if height is None:
        return
    dimension = worksheet.row_dimensions[row]
    dimension.height = max(height, dimension.height or 0)


def _styled_text(worksheet: Any, row: int, column: int, text: str | None, style: Mapping[str, Any], font: Mapping[str, Any] | None = None) -> None:
    """One text in a named style, in the tab's `font` where the style sets no name or size; its row at least the style's 'row_height'."""
    cell = write_text(worksheet, row, column, text)
    if font is not None:
        apply_style(cell, {"font_name": font.get("name"), "size": font.get("size")})
    apply_style(cell, style)
    at_least(worksheet, row, style.get("row_height"))


def _write_turned(worksheet: Any, table: Placed) -> None:
    """A turned table: each column's heading down column 'left' from row 'top', and each row of the port
    in the next column along, in that field's number format.

    'header' and 'header_styles' style the heading column; 'body' and 'cell_styles' the values, a
    column rule beating a type rule; 'font' every cell.
    """
    spec, written = table.spec, written_columns(table.spec, table.frame)
    formats = column_formats(written.schema, format_rules(spec))
    font = spec.get("font")
    whole = {"font_name": font.get("name"), "size": font.get("size")} if font is not None else None

    def by_precedence(rules: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        return [rule for rule in rules if rule.get("type") is not None] + [rule for rule in rules if rule.get("column") is not None]

    heading_rules = [(rule, resolve_rules(written.schema, [rule])) for rule in by_precedence(spec.get("header_styles") or ())]
    cell_rules = [(rule, resolve_rules(written.schema, [rule])) for rule in by_precedence(spec.get("cell_styles") or ())]
    for offset, name in enumerate(written.columns):
        row = table.top + offset
        heading = write_text(worksheet, row, table.left, table.labels.get(name, name))
        looks = [whole, spec.get("header"), *(rule for rule, reached in heading_rules if name in reached)]
        for look in looks:
            if look is not None:
                apply_style(heading, look)
        looks = [whole, spec.get("body"), *(rule for rule, reached in cell_rules if name in reached)]
        for column, value in enumerate(written[name].to_list(), start=table.left + 1):
            cell = write_text(worksheet, row, column, value) if isinstance(value, str) else worksheet.cell(row=row, column=column, value=value)
            if formats[name] is not None:
                cell.number_format = formats[name]
            for look in looks:
                if look is not None:
                    apply_style(cell, look)


def _finish_tab(worksheet: Any, entry: Mapping[str, Any]) -> None:
    """The tab's colour, and every written row's height: 'row_height', or more where a paragraph needs it."""
    if entry.get("tab_colour") is not None:
        worksheet.sheet_properties.tabColor = entry["tab_colour"][1:].upper()
    height = entry.get("row_height")
    if height is not None:
        for row in range(1, worksheet.max_row + 1):
            dimension = worksheet.row_dimensions[row]
            dimension.height = max(height, dimension.height or 0)


def _title_column(line: Mapping[str, Any], default: int) -> int:
    """The column a title row's text goes in: its own 'column', or `default`."""
    if line.get("column") is None:
        return default
    return cell_at(f"{line['column']}1", "a title row's 'column'")[1]


def _write_notes(worksheet: Any, entry: Mapping[str, Any], frame: pl.DataFrame, styles: Mapping[str, Mapping[str, Any]]) -> None:
    """One paragraph per row in column A, wrapped, in the row's style; a missing text is a blank line."""
    from openpyxl.styles import Alignment

    from ._workbook_layout import stored_width

    width = entry.get("notes_width") or _NOTES_WIDTH
    worksheet.column_dimensions["A"].width = stored_width(width)
    font = entry.get("font")
    per_row = frame["style"].to_list() if "style" in frame.columns else [None] * frame.height
    for row, (text, style) in enumerate(zip(frame["text"].to_list(), per_row, strict=True), start=1):
        cell = write_text(worksheet, row, 1, text)
        if font is not None:
            apply_style(cell, {"font_name": font.get("name"), "size": font.get("size")})
        apply_style(cell, styles[style or "body"])
        if entry.get("wrap_paragraphs") is not False:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            size = styles[style or "body"].get("size") or (font or {}).get("size") or _BODY_SIZE
            lines = paragraph_lines(text, size, width)
            if lines > 1 and entry.get("paragraph_heights") != "auto":
                # A spreadsheet opens a wrapped row one line tall unless it is told the height.
                worksheet.row_dimensions[row].height = round(lines * size * _LINE_HEIGHT, 2)
        at_least(worksheet, row, styles[style or "body"].get("row_height"))
    if entry.get("gridlines") is False:
        worksheet.sheet_view.showGridLines = False


def paragraph_lines(text: str | None, size: float, width: float = _NOTES_WIDTH) -> int:
    """How many lines a paragraph wraps onto in a notes column `width` characters wide, counted by characters.

    It is an estimate: a spreadsheet breaks lines by the width of each letter, so a long paragraph
    may end a line earlier or later. Each line break in the text starts a new line.
    """
    if not text:
        return 1
    per_line = max(1, int(width * _BODY_SIZE / size))
    return sum(max(1, math.ceil(len(part) / per_line)) for part in text.split("\n"))


FIELD_VALUES: Final[Mapping[str, str]] = {"text": "text", "number": "numbers", "date": "dates"}
#: The settings a fields list may take.
FIELDS_SETTINGS: Final[frozenset[str]] = (NOTES_SETTINGS - {"wrap_paragraphs", "notes_width", "paragraph_heights"}) | {"title", "at", "label_style", "label_width", "value_width"}


def _write_fields(worksheet: Any, entry: Mapping[str, Any], table: Placed, styles: Mapping[str, Mapping[str, Any]], *, fill: bool = False) -> None:
    """One label and one value per row: the value from whichever of 'text', 'number', 'date' the row fills."""
    frame = table.frame
    values = [name for name in FIELD_VALUES if name in frame.columns]
    formats = frame["format"].to_list() if "format" in frame.columns else [None] * frame.height
    font = entry.get("font")
    for index, row in enumerate(frame.iter_rows(named=True)):
        at = table.top + 1 + index
        label = write_text(worksheet, at, table.left, row["label"])
        value_name = next(name for name in values if row[name] is not None)
        value = row[value_name]
        # Read before the value goes in: openpyxl gives a date cell a format of its own.
        general = worksheet.cell(row=at, column=table.left + 1).number_format == GENERAL
        cell = write_text(worksheet, at, table.left + 1, value) if value_name == "text" else worksheet.cell(row=at, column=table.left + 1, value=value)
        if font is not None:
            for each in (label, cell):
                apply_style(each, {"font_name": font.get("name"), "size": font.get("size")})
        apply_style(label, styles[entry.get("label_style") or "body"])
        at_least(worksheet, at, styles[entry.get("label_style") or "body"].get("row_height"))
        code = formats[index] or ("yyyy-mm-dd" if value_name == "date" and (not fill or general) else None)
        if code is not None:
            cell.number_format = code
    from openpyxl.utils import get_column_letter

    from ._workbook_layout import stored_width

    for offset, name in ((0, "label_width"), (1, "value_width")):
        if entry.get(name) is not None:
            worksheet.column_dimensions[get_column_letter(table.left + offset)].width = stored_width(entry[name])
    if entry.get("gridlines") is False:
        worksheet.sheet_view.showGridLines = False


def validate_fields_entry(entry: Mapping[str, Any]) -> None:
    """Refuse a setting a fields list cannot use, naming it, and a width a spreadsheet refuses."""
    for name in ("label_width", "value_width"):
        width = entry.get(name)
        if width is not None and not 0 < width <= 255:
            raise ConfigError(f"write_excel was given {name!r} {width} on the fields list {entry['sheet']!r}; a width is more than 0 and at most 255.")
    stray = sorted(name for name, value in entry.items() if value is not None and name not in FIELDS_SETTINGS)
    if stray:
        raise ConfigError(
            f"write_excel was given {', '.join(map(repr, stray))} on the fields list {entry['sheet']!r}; a fields list is "
            f"labels and values, not a table, so it takes only {', '.join(sorted(FIELDS_SETTINGS - {'port', 'sheet', 'kind'}))}."
        )


def validate_fields_columns(entry: Mapping[str, Any], frame: pl.DataFrame) -> None:
    """Refuse a fields port without a text 'label', with no value column or a wrongly typed one, or
    with a row holding no value or two."""
    sheet, port = entry["sheet"], entry["port"]
    if "label" not in frame.columns or frame.schema["label"] != pl.String:
        raise ConfigError(f"write_excel needs a text column 'label' on port {port!r} for the fields list {sheet!r}; it carries: {', '.join(frame.columns)}")
    values = [name for name in FIELD_VALUES if name in frame.columns]
    stray = [name for name in frame.columns if name not in ("label", "format", *FIELD_VALUES)]
    if not values or stray:
        raise ConfigError(
            f"write_excel needs port {port!r}, for the fields list {sheet!r}, to carry 'label', one or more of 'text', 'number' "
            f"and 'date', and optionally 'format'; it carries: {', '.join(frame.columns)}"
        )
    checks = {"text": lambda d: d == pl.String, "number": lambda d: d.is_numeric(), "date": lambda d: d == pl.Date, "format": lambda d: d == pl.String}
    for name in [*values, *(["format"] if "format" in frame.columns else [])]:
        if not checks[name](frame.schema[name]):
            raise ConfigError(f"write_excel needs column {name!r} on port {port!r} for the fields list {sheet!r} to hold {FIELD_VALUES.get(name, 'text')}; it holds {frame.schema[name]}")
    filled = pl.sum_horizontal(pl.col(name).is_not_null().cast(pl.Int32) for name in values)
    wrong = frame.filter(filled != 1)
    if wrong.height:
        raise DataError(
            f"write_excel needs each row of the fields list {sheet!r} to fill exactly one of {', '.join(map(repr, values))}; some fill none or several",
            offending=wrong,
            total=frame.height,
        )


def validate_notes_entry(entry: Mapping[str, Any]) -> None:
    """Refuse a setting a notes tab cannot use, naming it, and a 'notes_width' a spreadsheet refuses."""
    width = entry.get("notes_width")
    if width is not None and not 0 < width <= 255:
        raise ConfigError(f"write_excel was given 'notes_width' {width} on the notes tab {entry['sheet']!r}; a width is more than 0 and at most 255.")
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

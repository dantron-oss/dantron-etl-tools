"""write_excel: how a written tab looks: headings, widths, wrapping and tables.

Layout runs after the cells are written and never changes a value or a number format.
"""

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

import polars as pl

from ..column_types import exact_to_float
from ._workbook_checks import table_name, table_width
from ._workbook_rules import column_formats, format_rules, resolve_rules

#: The widest a fitted column gets, so a paragraph does not make a column hundreds wide.
_FIT_CAP: Final[float] = 60
#: Room either side of the text in a fitted column.
_FIT_PADDING: Final[float] = 2
#: Room for the filter button a table puts on each heading.
_FILTER_BUTTON: Final[float] = 2
#: The font size a heading is measured at when nobody states one.
_DEFAULT_FONT_SIZE: Final[float] = 11
#: The longest a number is shown under the spreadsheet's General format.
_GENERAL_NUMBER_LENGTH: Final[int] = 11


def lay_out_tab(
    worksheet: Any,
    frame: pl.DataFrame,
    entry: Mapping[str, Any],
    top: int = 1,
    left: int = 1,
    table: str | None = None,
    labels: Mapping[str, str] | None = None,
) -> None:
    """Apply a sheet entry's layout settings to a table whose headings are in row `top` from column `left`.

    Each step sets a width, an alignment or a table, never a value or a number format.
    `TestLayoutNeverTouchesAFigure` fails if that stops being true. `table` is the table's name;
    `labels` the text a heading cell shows in place of its column's name, which a fitted width measures.
    """
    _set_widths(worksheet, frame, entry, left, labels or {})
    _wrap_columns(worksheet, frame, entry.get("wrap") or (), top, left)
    if entry.get("table") is not None:
        _add_table(worksheet, frame, entry, top, left, table)


def stored_width(characters: float) -> float:
    """The width a spreadsheet stores for a column that shows `characters` characters.

    A spreadsheet keeps a few pixels of padding in the stored width, so a column set to 14 is stored
    as 14.71 and shows 14 characters, as xlsxwriter and pandas write it. Measured for the default
    font, whose digits are 7 pixels wide with 5 pixels of padding.

    Why: docs/design/tools.md#write_excel
    """
    return math.trunc((characters * 7 + 5) / 7 * 256) / 256


def _set_widths(worksheet: Any, frame: pl.DataFrame, entry: Mapping[str, Any], left: int, labels: Mapping[str, str]) -> None:
    """Set each column's width: fitted first if asked for, then any stated width on top.

    A column another table on the tab already made wider keeps its width, so every table fits.
    """
    from openpyxl.utils import get_column_letter

    widths = _fitted_widths(frame, entry, labels) if entry.get("fit_widths") else {}
    widths.update(resolve_rules(frame.schema, entry.get("widths") or (), "width"))
    for name, width in widths.items():
        letter = get_column_letter(frame.columns.index(name) + left)
        stored = stored_width(width)
        # Asked before it is looked up: looking a column up makes one, at a default width of 13.
        if letter in worksheet.column_dimensions and worksheet.column_dimensions[letter].customWidth:
            stored = max(stored, worksheet.column_dimensions[letter].width)
        worksheet.column_dimensions[letter].width = stored


def _fitted_widths(frame: pl.DataFrame, entry: Mapping[str, Any], labels: Mapping[str, str]) -> dict[str, float]:
    """The width 'fit_widths' gives each column.

    A column is as wide as its heading or its longest value as shown, whichever is longer. Then it
    gets room either side, and it is never wider than the cap: 'fit_max_width', or 60, nor narrower
    than 'fit_min_width'. A heading label is measured, not the column's name.

    The heading is measured at its own font size, so a 14-point heading takes more room than an
    11-point one. On a table, each heading also needs room for its filter button.
    """
    formats = column_formats(frame.schema, format_rules(entry))
    body_size = (entry.get("font") or {}).get("size") or _DEFAULT_FONT_SIZE
    heading_size = (entry.get("header") or {}).get("size") or body_size
    button = _FILTER_BUTTON if entry.get("table") is not None or entry.get("autofilter") else 0
    cap = entry.get("fit_max_width") or _FIT_CAP
    floor = entry.get("fit_min_width") or 0

    blank = set(entry.get("blank_headings") or ())
    widths: dict[str, float] = {}
    for name in frame.columns:
        text = labels.get(name, name)
        heading = 0 if name in blank or entry.get("headings") is False else len(text) * heading_size / _DEFAULT_FONT_SIZE + button
        shown = _longest_shown(frame[name], formats[name]) * body_size / _DEFAULT_FONT_SIZE
        widths[name] = max(min(max(heading, shown) + _FIT_PADDING, cap), floor)
    return widths


def _wrap_columns(worksheet: Any, frame: pl.DataFrame, rules: Sequence[Mapping[str, Any]], top: int, left: int) -> None:
    """Wrap the data cells of each column the rules reach, and sit them at the top of the row.

    Every data cell is set, empty ones included. The heading is left alone.
    """
    from openpyxl.styles import Alignment

    wrapped = Alignment(wrap_text=True, vertical="top")
    for name in resolve_rules(frame.schema, rules):
        column = frame.columns.index(name) + left
        for row in range(top + 1, top + frame.height + 1):
            worksheet.cell(row=row, column=column).alignment = wrapped


def _add_table(worksheet: Any, frame: pl.DataFrame, entry: Mapping[str, Any], top: int, left: int, name: str | None) -> None:
    """Make the tab's heading and rows a spreadsheet table, plain unless a built-in style is named.

    A port with no rows still gets a table: its heading and one empty row, the smallest table a
    spreadsheet accepts. Columns in 'exclude_columns', the right-most ones, are left outside it.
    """
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    last_row = top + max(frame.height, 1)
    ref = f"{get_column_letter(left)}{top}:{get_column_letter(left + table_width(entry, frame) - 1)}{last_row}"
    style = entry["table"].get("style")
    info = None if style is None else TableStyleInfo(name=style, showRowStripes=True)
    worksheet.add_table(Table(displayName=name or table_name(entry), ref=ref, tableStyleInfo=info))


def _longest_shown(column: pl.Series, code: str | None) -> float:
    """How many characters the longest value of ``column`` takes on screen, under ``code``.

    A figure is measured as it is shown, not as it is stored: 1234567.0 under '#,##0.00' shows as
    '1,234,567.00', and a column fitted to the stored digits shows '####'. Read from the column's
    extremes, not row by row.
    """
    values = column.drop_nulls()
    if values.is_empty():
        return 0
    if isinstance(values.dtype, pl.Decimal):
        # Shown as the double it is written as, so 1234.5600 is measured as 1234.56.
        values = exact_to_float(values)
    dtype = values.dtype
    if dtype == pl.String:
        return float(values.str.len_chars().max() or 0)
    if dtype == pl.Boolean:
        return len("FALSE")
    if dtype.is_temporal():
        return _date_shown_length(code or "")
    if dtype.is_numeric():
        if dtype.is_float():
            values = values.filter(values.is_finite())
            if values.is_empty():
                return _GENERAL_NUMBER_LENGTH
        if code is None:
            return min(float(values.cast(pl.String).str.len_chars().max() or 0), _GENERAL_NUMBER_LENGTH)
        largest = float(values.abs().max())
        negative = float(values.min()) < 0
        return _number_shown_length(largest, negative, code)
    return float(values.cast(pl.String).str.len_chars().max() or 0)


def _number_shown_length(largest: float, negative: bool, code: str) -> int:
    """How long ``largest`` is shown under a number format code, erring on the wide side.

    Reads the decimals, the thousands separator and a percent sign from the code, and counts every
    other character in it as shown. That over-counts quotes and escapes, which only makes a column a
    little wider.
    """
    sections = code.split(";")
    section = re.sub(r"\[[^\]]*\]", "", sections[0])
    integer_part, _, decimal_part = section.partition(".")
    decimals = sum(1 for character in decimal_part if character in "0#?")
    if "%" in section:
        largest *= 100
    separator = "," if "," in integer_part else ""
    shown = len(f"{largest:{separator}.{decimals}f}")
    literal = sum(1 for character in section if character not in "0#?.,%")
    if negative:
        negative_section = re.sub(r"\[[^\]]*\]", "", sections[1]) if len(sections) > 1 else section
        literal = max(literal, sum(1 for character in negative_section if character not in "0#?.,%")) + 1
    return shown + literal + ("%" in section)


def _date_shown_length(code: str) -> int:
    """How long a date is shown under a date format code: the code's own length, with a month or
    day written out in full counted at its longest."""
    shown = re.sub(r'\[[^\]]*\]|["\\]', "", code)
    return len(re.sub(r"(?i)mmmm|dddd", "x" * len("September"), shown))

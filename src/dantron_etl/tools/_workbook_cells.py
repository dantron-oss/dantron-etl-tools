"""write_excel: writing one frame's values and number formats into one tab.

Part of ``write_excel``; the leading underscore keeps it out of the tool catalog.
"""

from collections.abc import Mapping, Sequence
from typing import Any

import polars as pl

from ._workbook_rules import column_formats, resolve_rules

#: The number format of a cell nobody has formatted.
GENERAL = "General"


def write_tab(
    worksheet: Any, frame: pl.DataFrame, rules: Sequence[Mapping[str, Any]], top: int = 1, left: int = 1, *, headings: bool = True, fill: bool = False
) -> None:
    """Write one frame to one tab: a header row, the rows under it, and the number formats.

    The headings go in row `top`, starting at column `left`; the rows follow below. Dates and
    timestamps always get a date format; other columns only where a rule says so. Headings never get
    a format. An empty cell is formatted like the rest of its column. Without `headings`, row `top`
    is left alone and the rows still start under it.

    With `fill`, the cells are a template's: a cell keeps its own number format unless a rule names
    its column or type, and a date lands in a cell whose format is General gets the date format.
    A null empties the cell, so a template's old value never shows through.
    """
    for index, name in enumerate(frame.columns if headings else (), start=left):
        cell = worksheet.cell(row=top, column=index)
        cell.value = name
        _as_text_if_formula_like(cell)

    formats = column_formats(frame.schema, rules)
    stated = resolve_rules(frame.schema, rules, "format") if fill else formats
    # Looked up once per column, not once per cell.
    codes = tuple(formats[name] for name in frame.columns)
    ruled = tuple(name in stated for name in frame.columns)

    for row_number, row in enumerate(frame.iter_rows(), start=top + 1):
        for index, (value, code, by_rule) in enumerate(zip(row, codes, ruled, strict=True), start=left):
            if value == "":
                value = None
            cell = worksheet.cell(row=row_number, column=index)
            # Read before the value goes in: openpyxl gives a date cell a format of its own.
            general = cell.number_format == GENERAL
            cell.value = value
            if isinstance(value, str):
                _as_text_if_formula_like(cell)
            if code is not None and (by_rule or general):
                cell.number_format = code


def write_text(worksheet: Any, row: int, column: int, text: str | None) -> Any:
    """Write one text into one cell, kept as text even if it starts with `=`. Returns the cell.

    An empty text empties the cell."""
    cell = worksheet.cell(row=row, column=column)
    cell.value = text or None
    if isinstance(text, str):
        _as_text_if_formula_like(cell)
    return cell


def _as_text_if_formula_like(cell: Any) -> None:
    """Keep a text value that starts with `=` as text, not a formula.

    openpyxl stores such a string as a formula, so `=HYPERLINK(...)` would run on the reader's machine.
    The quote prefix stops the spreadsheet reading it as a formula when the cell is edited.
    """
    if cell.data_type == "f":
        cell.data_type = "s"
        cell.quotePrefix = True

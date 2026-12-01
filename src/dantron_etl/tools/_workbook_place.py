"""write_excel: where things go on a tab: a table at a cell, more tables below or beside it, fixed
text cells, and a band of merged headings over a table.

A sheet entry's own port is its first table, at 'at' or under the title rows. Each entry in
'blocks' is another table, at a cell or a number of blank rows below the one before it, with
table settings of its own. A 'header_band' port names, for some of a table's columns, a band that
is merged over them in a row above the headings, such as a year over its months.

Why: docs/design/tools.md#write_excel
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField, DataError

#: The settings a block takes from a sheet entry: everything about one table, nothing about the tab.
TABLE_SETTINGS: Final[tuple[str, ...]] = (
    "allow_empty", "formats", "widths", "fit_widths", "fit_max_width", "wrap", "table", "header",
    "header_styles", "body", "row_styles", "cell_styles", "header_band", "formulas", "formula_tolerance",
    "blank_headings", "headings",
)
#: What a table with 'headings: false' cannot have, since each one is about its heading row.
_NEEDS_HEADINGS: Final[tuple[str, ...]] = ("table", "autofilter", "header", "header_styles", "header_band", "blank_headings")
_CELL: Final[re.Pattern[str]] = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*)$")
_GAP_LIMIT: Final[int] = 1000


def with_placement(fields: dict[str, ConfigField], text_styles: Sequence[str]) -> dict[str, ConfigField]:
    """A sheet entry's fields with 'at', 'cells', 'blocks' and 'header_band' added."""
    band = ConfigField(
        type="object",
        description="A row above the headings with a band merged over its columns, such as a year over "
        "its months. The port's 'column' names a heading and its 'band' the text over it.",
        fields={"port": ConfigField(type="string", description="The port naming each column's band.", required=True, non_empty=True)},
    )
    table_fields = {name: fields[name] for name in TABLE_SETTINGS if name in fields}
    table_fields["header_band"] = band
    return {
        **fields,
        "at": ConfigField(
            type="string",
            description="The cell the table's headings start at, such as 'A11'. Left out, A1, or the "
            "row under the title rows.",
            non_empty=True,
        ),
        "header_band": band,
        "cells": ConfigField(
            type="array",
            description="Fixed text at a cell, such as a label over a block.",
            items=ConfigField(
                type="object",
                description="One cell: where, what it says, and its style.",
                fields={
                    "at": ConfigField(type="string", description="The cell, such as 'G3'.", required=True, non_empty=True),
                    "text": ConfigField(type="string", description="The text.", required=True),
                    "style": ConfigField(type="string", description="h1, h2, body, note, warn or label. Left out, body.", enum=tuple(text_styles)),
                },
            ),
        ),
        "blocks": ConfigField(
            type="array",
            description="More tables on the tab, each from its own port, at a cell or below the table "
            "before it, with table settings of its own.",
            items=ConfigField(
                type="object",
                description="One more table: its port, where it goes, and how it looks.",
                fields={
                    "port": ConfigField(type="string", description="The input port whose rows make this table.", required=True, non_empty=True),
                    "at": ConfigField(type="string", description="The cell the block starts at, such as 'G4': its title, or its headings.", non_empty=True),
                    "gap_after_previous": ConfigField(
                        type="integer",
                        description="How many blank rows to leave under the table before it; it starts in "
                        "that table's column, or in 'column'.",
                    ),
                    "column": ConfigField(
                        type="string",
                        description="With 'gap_after_previous': the column the block starts in, such as 'B'. Left "
                        "out, the column of the table before it.",
                        non_empty=True,
                    ),
                    "title": ConfigField(
                        type="array",
                        description="Rows of text above the block, such as a label, in its first column.",
                        items=fields["title"].items,
                    ),
                    **table_fields,
                },
            ),
        ),
    }


@dataclass(frozen=True)
class Placed:
    """One table on a tab: its settings, its rows, and the cell its headings start at."""

    spec: Mapping[str, Any]
    frame: pl.DataFrame
    top: int
    left: int
    #: Rows of a block's own title, above its band and headings.
    title_rows: int = 0
    #: A notes tab's paragraphs: rows 1 to n of column A, with no headings ('top' is 0).
    notes: bool = False
    #: A fields list: label and value rows from 'top' + 1, two columns, with no headings.
    fields: bool = False

    @property
    def band_rows(self) -> int:
        return 1 if self.spec.get("header_band") is not None else 0

    @property
    def heading_rows(self) -> int:
        """1, or 0 for a table with 'headings: false', whose rows start where its headings would be."""
        return 0 if self.spec.get("headings") is False else 1

    @property
    def start(self) -> int:
        """The first row the table takes: its title, its band, its headings, or its first row."""
        return self.top + 1 - self.heading_rows - self.band_rows - self.title_rows


# ---------------------------------------------------------------------------
# Checks on the configuration
# ---------------------------------------------------------------------------


def cell_at(address: str, where: str) -> tuple[int, int]:
    """The (row, column) of a cell address such as 'G4', or a refusal naming where it was written."""
    from openpyxl.utils import column_index_from_string

    found = _CELL.match(address)
    if found is None:
        raise ConfigError(f"write_excel was given the cell {address!r} in {where}; name one cell in capitals, such as 'A11' or 'G4'.")
    return int(found.group(2)), column_index_from_string(found.group(1))


def block_spec(entry: Mapping[str, Any], block: Mapping[str, Any]) -> dict[str, Any]:
    """A block's table settings, as a sheet entry: its own, the tab's name, and the tab's font."""
    return {**block, "sheet": entry["sheet"], "font": entry.get("font")}


def validate_placement(entry: Mapping[str, Any]) -> None:
    """Refuse a cell that is not a cell, a table placed in the title rows, and a block placed twice or not at all."""
    sheet = entry["sheet"]
    title_rows = len(entry.get("title") or ())
    if entry.get("at") is not None:
        row, _ = cell_at(entry["at"], f"'at' on tab {sheet!r}")
        if row <= title_rows:
            raise ConfigError(
                f"write_excel was given 'at' {entry['at']!r} on tab {sheet!r}, inside its {title_rows} title row(s); "
                f"put the table below them."
            )
    for index, cell in enumerate(entry.get("cells") or ()):
        cell_at(cell["at"], f"'cells' entry {index + 1} on tab {sheet!r}")
    titled = [entry, *(entry.get("blocks") or ())]
    for part in titled:
        for line in part.get("title") or ():
            if line.get("column") is not None:
                cell_at(f"{line['column']}1", f"a title row's 'column' on tab {sheet!r}")
    blocks = entry.get("blocks") or ()
    for index, part in enumerate([entry, *blocks]):
        if part.get("headings") is not False:
            continue
        where = f"tab {sheet!r}" if index == 0 else f"'blocks' entry {index} (port {part['port']!r}) on tab {sheet!r}"
        clash = [name for name in _NEEDS_HEADINGS if part.get(name) not in (None, False)]
        clash += ["an 'across' formula"] if any(rule.get("across") is not None for rule in part.get("formulas") or ()) else []
        if clash:
            raise ConfigError(
                f"write_excel was given 'headings: false' with {clash[0] if clash[0].startswith('an ') else repr(clash[0])} on {where}; "
                f"that needs the heading row, which 'headings: false' leaves out."
            )
    if blocks and entry.get("sheet_name_from") is not None:
        raise ConfigError(
            f"write_excel was given 'blocks' on tab {sheet!r}, which is one tab per value; blocks go on a tab of its own."
        )
    for index, block in enumerate(blocks):
        where = f"'blocks' entry {index + 1} (port {block['port']!r}) on tab {sheet!r}"
        placed = [name for name in ("at", "gap_after_previous") if block.get(name) is not None]
        if len(placed) != 1:
            raise ConfigError(
                f"write_excel was given {where} with {'both' if placed else 'neither'} of 'at' and "
                f"'gap_after_previous'; give one, so the table has one place."
            )
        if block.get("at") is not None:
            cell_at(block["at"], where)
            if block.get("column") is not None:
                raise ConfigError(f"write_excel was given 'column' with 'at' in {where}; 'at' already names the column.")
        if block.get("column") is not None:
            cell_at(f"{block['column']}1", f"'column' of {where}")
        gap = block.get("gap_after_previous")
        if gap is not None and not 0 <= gap <= _GAP_LIMIT:
            raise ConfigError(f"write_excel was given 'gap_after_previous' {gap} in {where}; it must be 0 to {_GAP_LIMIT} rows.")


# ---------------------------------------------------------------------------
# Working out where each table goes
# ---------------------------------------------------------------------------


def place_tables(entry: Mapping[str, Any], first: pl.DataFrame, blocks: Sequence[pl.DataFrame], width_of: Any) -> list[Placed]:
    """Every table on a tab, with the cell its headings start at.

    `width_of(spec, frame)` is how many columns a table writes. A block 'gap_after_previous' rows
    under the table before it starts in that table's column, under its last row.
    """
    if entry.get("kind") == "notes":
        # The paragraphs take rows 1 to n of column A; blocks follow them.
        placed = [Placed(entry, first, 0, 1, notes=True)]
    elif entry.get("kind") == "fields":
        # No headings: the first label is at 'at', or under the title rows.
        start, left = cell_at(entry["at"], "") if entry.get("at") is not None else (len(entry.get("title") or ()) + 1, 1)
        placed = [Placed(entry, first, start - 1, left, fields=True)]
    else:
        if entry.get("at") is not None:
            top, left = cell_at(entry["at"], "")
        else:
            top, left = len(entry.get("title") or ()) + 1, 1
        placed = [_placed(entry, first, top, left, 0)]
    for block, frame in zip(entry.get("blocks") or (), blocks, strict=True):
        spec = block_spec(entry, block)
        title_rows = len(block.get("title") or ())
        if block.get("at") is not None:
            start, left = cell_at(block["at"], "")
            placed.append(_placed(spec, frame, start, left, title_rows))
            continue
        before = placed[-1]
        left = cell_at(f"{block['column']}1", "")[1] if block.get("column") is not None else before.left
        placed.append(_placed(spec, frame, bottom_of(before) + 1 + block["gap_after_previous"], left, title_rows))
    return placed


def _placed(spec: Mapping[str, Any], frame: pl.DataFrame, start: int, left: int, title_rows: int) -> Placed:
    """A table starting at row `start`: its own title rows, then its band if it has one, then its headings."""
    band = 1 if spec.get("header_band") is not None else 0
    # 'top' is the heading row; with 'headings: false' it is the row above the first, never written.
    headings = 0 if spec.get("headings") is False else 1
    return Placed(spec, frame, start + title_rows + band + headings - 1, left, title_rows)


def bottom_of(table: Placed) -> int:
    """The last row a table takes: its last data row, or the one empty row a spreadsheet table keeps."""
    if table.notes or table.fields:
        return table.top + table.frame.height
    rows = max(table.frame.height, 1 if table.spec.get("table") is not None else 0)
    return table.top + rows


def refuse_overlaps(path: str, sheet: str, entry: Mapping[str, Any], tables: Sequence[Placed], width_of: Any) -> None:
    """Refuse two things on a tab that would take the same cell: title rows, fixed cells, tables."""
    boxes: list[tuple[str, int, int, int, int]] = []
    title_rows = len(entry.get("title") or ())
    if title_rows:
        boxes.append(("the title rows", 1, title_rows, 1, 16384))
    for cell in entry.get("cells") or ():
        row, column = cell_at(cell["at"], "")
        boxes.append((f"the fixed cell {cell['at']}", row, row, column, column))
    for table in tables:
        width = 1 if table.notes else 2 if table.fields else width_of(table.spec, table.frame)
        what = "the paragraphs" if table.notes else "the fields" if table.fields else f"the table from port {table.spec['port']!r}"
        # Paragraphs and fields have no heading row: they begin on the row after 'top'.
        first = table.top + 1 if table.notes or table.fields else table.start
        right = table.left + width - 1
        if table.title_rows:
            # A block's title may sit in a column of its own, beyond the block's last.
            columns = [cell_at(f"{line['column']}1", "")[1] for line in table.spec.get("title") or () if line.get("column")]
            right = max([right, *columns])
        boxes.append((what, first, bottom_of(table), table.left, right))
    for index, (name, top, bottom, left, right) in enumerate(boxes):
        for other, other_top, other_bottom, other_left, other_right in boxes[index + 1 :]:
            if top <= other_bottom and other_top <= bottom and left <= other_right and other_left <= right:
                raise DataError(
                    f"write_excel would put {name} and {other} on the same cells of tab {sheet!r} in "
                    f"'{Path(path).name}'; move one with 'at' or 'gap_after_previous'",
                    offending=None,
                    total=0,
                )


# ---------------------------------------------------------------------------
# The band of merged headings
# ---------------------------------------------------------------------------


def validate_band(spec: Mapping[str, Any], written: pl.DataFrame, band: pl.DataFrame) -> None:
    """Refuse a band port without text columns 'column' and 'band', a column it names that the table
    does not have, and a column it names twice."""
    sheet, port = spec["sheet"], spec["header_band"]["port"]
    for name in ("column", "band"):
        if name not in band.columns or band.schema[name] != pl.String:
            raise ConfigError(
                f"write_excel needs text columns 'column' and 'band' on port {port!r}, the header band of the table "
                f"from port {spec['port']!r} on tab {sheet!r}; it carries: {', '.join(f'{c} ({t})' for c, t in band.schema.items())}"
            )
    stray = band.filter(~pl.col("column").is_in(written.columns))
    if stray.height:
        raise DataError(
            f"write_excel was given a band over the column {stray['column'][0]!r} on port {port!r}, which the table "
            f"from port {spec['port']!r} on tab {sheet!r} does not have; its columns are: {', '.join(written.columns)}",
            offending=stray,
            total=band.height,
        )
    twice = band.filter(pl.col("column").is_duplicated())
    if twice.height:
        raise DataError(
            f"write_excel was given two bands over the column {twice['column'][0]!r} on port {port!r}; a column "
            f"sits under one band",
            offending=twice,
            total=band.height,
        )


def write_band(worksheet: Any, table: Placed, written: pl.DataFrame, band: pl.DataFrame, apply_style: Any) -> None:
    """Write each band once, merged over its run of neighbouring columns, styled like the headings."""
    bands = dict(zip(band["column"].to_list(), band["band"].to_list(), strict=True))
    row = table.top - 1
    runs: list[tuple[str, int, int]] = []
    for offset, name in enumerate(written.columns):
        text = bands.get(name)
        column = table.left + offset
        if text is not None and runs and runs[-1][0] == text and runs[-1][2] == column - 1:
            runs[-1] = (text, runs[-1][1], column)
        elif text is not None:
            runs.append((text, column, column))
    style = {**(table.spec.get("header") or {}), "align": "center"}
    for text, first, last in runs:
        from ._workbook_cells import write_text

        cell = write_text(worksheet, row, first, text)
        if last > first:
            worksheet.merge_cells(start_row=row, start_column=first, end_row=row, end_column=last)
        apply_style(cell, style)

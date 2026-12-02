"""write_excel: filling a template tab in place, and reading a template cell for a formula.

A sheet entry naming a template tab replaces that tab whole. With 'template_tab: fill' the tab is
kept instead: the values in 'clear' are emptied, their styles kept, and the rows are written at
'at'. Every other cell, style, merged range, picture, chart, comment, conditional format, data
validation, filter and pivot on the tab stays.

The workbook is read and written again, not copied byte for byte, and that drops a few things a tab
can hold, such as text boxes and sparklines. A tab to fill that holds one is refused, naming it,
before anything is written. So is a written cell that would land on a formula, a merged range, a
template table or a pivot.

A formula ref may also name one cell of a template tab the step keeps: {name: prior, template_cell:
"'Ledger'!L2"}. The formula reads that cell, and is checked against the figure the template last
saved in it.

Why: docs/design/tools.md#filling-a-template-tab
"""

import posixpath
import re
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from ..authoring import ConfigError, ConfigField, DataError
from ._workbook_file import load_template
from ._workbook_place import Placed, bottom_of, cell_at

TEMPLATE_TAB: Final[str] = "template_tab"
CLEAR: Final[str] = "clear"
FILL: Final[str] = "fill"
REPLACE: Final[str] = "replace"

_MAX_ROW: Final[int] = 1_048_576
_MAX_COLUMN: Final[int] = 16_384
_RANGE: Final[re.Pattern[str]] = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*)(?::([A-Z]{1,3})([1-9][0-9]*)?)?$")
_TEMPLATE_CELL: Final[re.Pattern[str]] = re.compile(r"^(?:'((?:[^']|'')+)'|([^'!]+))!\$?([A-Z]{1,3})\$?([1-9][0-9]*)$")


def fill_fields() -> dict[str, ConfigField]:
    """The two sheet entry settings that fill a template tab in place."""
    return {
        TEMPLATE_TAB: ConfigField(
            type="string",
            description="With 'template', for a tab the template already has: 'replace' (left out) writes the tab "
            "afresh in its place; 'fill' keeps the tab, with its own cells, styles, pictures and formulas, and "
            "writes the rows into it at 'at'.",
            enum=(REPLACE, FILL),
        ),
        CLEAR: ConfigField(
            type="array",
            description="With 'template_tab: fill': ranges whose values are emptied before the rows are written, "
            "their styles kept, such as 'A2:H' (row 2 down to the tab's last used row) or 'J3:K3'.",
            non_empty=True,
            items=ConfigField(
                type="string",
                description="One range, such as 'A2:H10', or 'A2:H' to run to the tab's last used row.",
                non_empty=True,
            ),
        ),
    }


def is_fill(entry: Mapping[str, Any]) -> bool:
    """Whether a sheet entry fills its template tab in place rather than replacing it."""
    return entry.get(TEMPLATE_TAB) == FILL


@dataclass(frozen=True)
class Area:
    """A rectangle of cells on one tab, and what it is, for a refusal to name."""

    what: str
    top: int
    bottom: int
    left: int
    right: int

    def holds(self, row: int, column: int) -> bool:
        return self.top <= row <= self.bottom and self.left <= column <= self.right

    def meets(self, other: "Area") -> bool:
        return self.top <= other.bottom and other.top <= self.bottom and self.left <= other.right and other.left <= self.right


# ---------------------------------------------------------------------------
# Checks on the configuration
# ---------------------------------------------------------------------------


def clear_range(text: str, sheet: str) -> tuple[int, int, int, int | None]:
    """The first row, first column, last column and last row of one 'clear' range; None for a range
    that runs to the tab's last used row. A range that is not one is refused, naming it."""
    from openpyxl.utils import column_index_from_string

    found = _RANGE.match(text)
    where = f"write_excel was given the 'clear' range {text!r} on tab {sheet!r}"
    if found is None:
        raise ConfigError(
            f"{where}; write a range in capitals, such as 'A2:H10', 'A2:H' to run to the tab's last used row, or one cell such as 'B4'."
        )
    first, top, last, bottom = found.groups()
    left = column_index_from_string(first)
    right = column_index_from_string(last) if last is not None else left
    end = None if last is not None and bottom is None else int(bottom) if bottom is not None else int(top)
    if right > _MAX_COLUMN or int(top) > _MAX_ROW or (end is not None and end > _MAX_ROW):
        raise ConfigError(f"{where}, which runs past the last cell of a tab, XFD{_MAX_ROW}.")
    if right < left or (end is not None and end < int(top)):
        raise ConfigError(f"{where}, which runs backwards; name its top left cell first, such as 'A2:H10'.")
    return int(top), left, right, end


def validate_fill_entries(config: Mapping[str, Any], template_names: Sequence[str] | None) -> None:
    """Refuse 'clear' without 'template_tab: fill', a fill with no template or one tab per value, a
    malformed range, and a tab to fill that the template does not have.

    `template_names` is the template's tabs, or None when there is no template file to read.
    """
    for entry in config["sheets"]:
        sheet = entry["sheet"]
        if entry.get(CLEAR) is not None and not is_fill(entry):
            raise ConfigError(
                f"write_excel was given 'clear' on tab {sheet!r} without 'template_tab: fill'; 'clear' empties cells of "
                f"a template tab that is filled in place."
            )
        if not is_fill(entry):
            continue
        if config["template"] is None:
            raise ConfigError(f"write_excel was given 'template_tab: fill' on tab {sheet!r} with no 'template'; name the template whose tab is filled.")
        if entry.get("sheet_name_from") is not None:
            raise ConfigError(
                f"write_excel was given 'template_tab: fill' on tab {sheet!r}, which is one tab per value of "
                f"{entry['sheet_name_from']!r}; a template holds tabs of fixed names, so fill one tab of a fixed name."
            )
        for text in entry.get(CLEAR) or ():
            clear_range(text, sheet)
        if template_names is not None and sheet not in template_names:
            raise ConfigError(
                f"write_excel was given 'template_tab: fill' on tab {sheet!r}, which the template "
                f"'{Path(config['template']).name}' does not have; its tabs are: {', '.join(template_names)}"
            )


def template_cell_at(text: str, where: str) -> tuple[str, int, int]:
    """The tab, row and column of a template cell written such as "'Ledger'!L2", or a refusal naming `where`."""
    from openpyxl.utils import column_index_from_string

    found = _TEMPLATE_CELL.match(text)
    if found is None:
        raise ConfigError(
            f"write_excel was given the template cell {text!r} in {where}; write the tab and the cell, such as "
            f"\"'Ledger'!L2\", with the cell in capitals."
        )
    quoted, plain, column, row = found.groups()
    sheet = quoted.replace("''", "'") if quoted is not None else plain
    return sheet, int(row), column_index_from_string(column)


def template_cell_address(text: str) -> str:
    """A template cell as a formula writes it: its tab quoted and its cell absolute, such as 'Ledger'!$L$2."""
    from openpyxl.utils import get_column_letter

    sheet, row, column = template_cell_at(text, "")
    return "'" + sheet.replace("'", "''") + f"'!${get_column_letter(column)}${row}"


def template_cell_refs(specs: Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """Every template cell a formula ref names, with the tab its formula is on, in the order written."""
    return [
        (spec["sheet"], ref["template_cell"])
        for spec in specs
        for rule in spec.get("formulas") or ()
        for ref in rule.get("refs") or ()
        if ref.get("template_cell") is not None
    ]


def validate_template_cells(config: Mapping[str, Any], specs: Sequence[Mapping[str, Any]], template_names: Sequence[str] | None) -> None:
    """Refuse a template cell with no template, on a tab the template lacks, or on a tab this step
    replaces or leaves out; a tab chosen by the rows is checked again once they are known."""
    keep = config.get("keep_template_tabs")
    for sheet, text in template_cell_refs(specs):
        tab, _, _ = template_cell_at(text, f"a ref on tab {sheet!r}")
        where = f"write_excel was given the template cell {text!r} in a ref on tab {sheet!r}"
        if config["template"] is None:
            raise ConfigError(f"{where} with no 'template'; name the template that holds the cell.")
        if template_names is None:
            continue
        if tab not in template_names:
            raise ConfigError(f"{where}, but the template '{Path(config['template']).name}' has no tab {tab!r}; its tabs are: {', '.join(template_names)}")
        for entry in config["sheets"]:
            if entry["sheet"] == tab and not is_fill(entry):
                raise ConfigError(f"{where}, on tab {tab!r}, which this step replaces; a ref reads a template tab the step keeps or fills.")
        filled = {entry["sheet"] for entry in config["sheets"] if is_fill(entry)}
        if keep is not None and tab not in keep and tab not in filled:
            raise ConfigError(f"{where}, on tab {tab!r}, which 'keep_template_tabs' leaves out; a ref reads a template tab the step keeps.")


# ---------------------------------------------------------------------------
# The template, read once for the checks
# ---------------------------------------------------------------------------


class TemplateView:
    """The template as the checks read it: its cells and formulas, and the values a spreadsheet last saved.

    Each is read only when a check first asks for it, and then kept. `book` is the template already
    open, read and not yet changed, when the caller has it: the view reads it rather than opening the
    file again, and leaves it open. `values_from` is another view of the same template, whose saved
    values this one reads, so a step writing several workbooks reads them once.
    """

    def __init__(self, path: str, book: Any = None, values_from: "TemplateView | None" = None) -> None:
        self.path = path
        self._book: Any = book
        self._values: Any = None
        self._owned = book is None
        self._values_from = values_from

    @property
    def book(self) -> Any:
        if self._book is None:
            self._book = load_template(self.path)
        return self._book

    @property
    def values(self) -> Any:
        if self._values_from is not None:
            return self._values_from.values
        if self._values is None:
            self._values = load_template(self.path, data_only=True)
        return self._values

    def close(self) -> None:
        for book in (self._book if self._owned else None, self._values):
            if book is not None:
                book.close()


@contextmanager
def template_view(path: str, book: Any = None, values_from: TemplateView | None = None) -> Iterator[TemplateView]:
    """The template, opened only when a check asks for it, and always closed; or `book`, the template
    already open, which is left open. `values_from` lends its saved values, and is left open too."""
    view = TemplateView(path, book, values_from)
    try:
        yield view
    finally:
        view.close()


# ---------------------------------------------------------------------------
# Where a fill writes, and what it must not write over
# ---------------------------------------------------------------------------


def written_areas(entry: Mapping[str, Any], tables: Sequence[Placed], width_of: Any) -> list[Area]:
    """Every cell a sheet entry writes: each title row's cell, each fixed cell, and each table with its
    own title, band and headings."""
    areas = []
    for row, line in enumerate(entry.get("title") or (), start=1):
        column = cell_at(f"{line['column']}1", "")[1] if line.get("column") is not None else 1
        areas.append(Area("a title row", row, row, column, column))
    for cell in entry.get("cells") or ():
        row, column = cell_at(cell["at"], "")
        areas.append(Area(f"the fixed cell {cell['at']}", row, row, column, column))
    for table in tables:
        width = 1 if table.notes else 2 if table.fields else width_of(table.spec, table.frame)
        what = "the paragraphs" if table.notes else "the fields" if table.fields else f"the table from port {table.spec['port']!r}"
        first = table.top + 1 if table.notes or table.fields else table.start
        right = table.left + width - 1
        columns = [cell_at(f"{line['column']}1", "")[1] for line in table.spec.get("title") or () if table.title_rows and line.get("column")]
        if bottom_of(table) >= first:
            areas.append(Area(what, first, bottom_of(table), table.left, max([right, *columns])))
    return areas


def cleared_areas(worksheet: Any, entry: Mapping[str, Any]) -> list[Area]:
    """Each 'clear' range of a sheet entry on its template tab; an open-ended one runs to the tab's last used row."""
    areas = []
    for text in entry.get(CLEAR) or ():
        top, left, right, bottom = clear_range(text, entry["sheet"])
        bottom = worksheet.max_row if bottom is None else bottom
        if bottom >= top:
            areas.append(Area(f"the 'clear' range {text!r}", top, bottom, left, right))
    return areas


def clear_values(worksheet: Any, areas: Sequence[Area]) -> None:
    """Empty the value of every cell in `areas`, keeping its style. Cells never used are not made."""
    from openpyxl.cell.cell import MergedCell

    for (row, column), cell in list(worksheet._cells.items()):
        if isinstance(cell, MergedCell) or not any(area.holds(row, column) for area in areas):
            continue
        cell.value = None


def check_fill_tab(
    view: TemplateView, sheet: str, entry: Mapping[str, Any], written: Sequence[Area], cleared: Sequence[Area], accepted: Sequence[str] = ()
) -> None:
    """Refuse a tab to fill that holds something a rewrite would lose, unless `accepted` lists its kind,
    and a written cell that would land on a formula outside 'clear', a merged range, a template table or a pivot."""
    _refuse_what_would_be_lost(view, sheet, accepted)
    worksheet = view.book[sheet]
    _refuse_writing_over_formulas(worksheet, sheet, written, cleared)
    from openpyxl.utils import range_boundaries

    def area(what: str, ref: str) -> Area:
        left, top, right, bottom = range_boundaries(ref)
        return Area(what, top, bottom, left, right)

    for merged in worksheet.merged_cells.ranges:
        hit = next((one for one in written if one.meets(area("", merged.coord))), None)
        if hit is not None:
            raise ConfigError(
                f"write_excel would write {hit.what} over the merged cells {merged.coord} of template tab {sheet!r}; "
                f"a merged range holds one value. Move the table with 'at', or unmerge the cells in the template."
            )
    held = [area(f"the template table {name!r} ({ref})", ref) for name, ref in worksheet.tables.items()]
    held += [area(f"a pivot table ({pivot.location.ref})", pivot.location.ref) for pivot in worksheet._pivots]
    for thing in held:
        hit = next((one for one in [*written, *cleared] if one.meets(thing)), None)
        if hit is not None:
            raise ConfigError(
                f"write_excel would write or clear {hit.what} over {thing.what} on template tab {sheet!r}; it would no "
                f"longer match its cells. Move the table with 'at', or take {thing.what.split(' (')[0]} out of the template."
            )
    tables = [part for part in (entry, *(entry.get("blocks") or ())) if part.get("table") is not None]
    if tables and worksheet.auto_filter.ref:
        raise ConfigError(
            f"write_excel was given 'table' on tab {sheet!r}, whose template tab already has filter dropdowns on "
            f"{worksheet.auto_filter.ref}; a tab holds tables or one filter, not both. Take the filter out of the template, "
            f"or leave 'table' out."
        )


def _refuse_writing_over_formulas(worksheet: Any, sheet: str, written: Sequence[Area], cleared: Sequence[Area]) -> None:
    """Refuse a written cell holding a template formula, or inside an array formula's cells, unless 'clear'
    empties that formula first."""
    from openpyxl.utils import range_boundaries

    for (row, column), cell in worksheet._cells.items():
        if cell.data_type != "f":
            continue
        ref = getattr(cell.value, "ref", None)
        left, top, right, bottom = range_boundaries(ref) if ref else (column, row, column, row)
        spread = Area("", top, bottom, left, right)
        hit = next((one for one in written if one.meets(spread)), None)
        if hit is None or any(one.holds(row, column) for one in cleared):
            continue
        text = getattr(cell.value, "text", cell.value)
        raise ConfigError(
            f"write_excel would write {hit.what} over cell {cell.coordinate} of template tab {sheet!r}, which holds the "
            f"formula {text}; list the cell in 'clear' to empty it first, or move the table with 'at'."
        )


def refuse_pivot_elsewhere(sources: Sequence[Any], sheet: str, top: int, left: int) -> None:
    """Refuse a template pivot that reads a tab being filled from any cell but the written table's first heading.

    It would be pointed at the rows written, though it reads some other cells of the tab."""
    from openpyxl.utils import get_column_letter, range_boundaries

    for source in sources:
        if source.sheet != sheet or source.ref is None:
            continue
        first_column, first_row, _, _ = range_boundaries(source.ref)
        if (first_row, first_column) != (top, left):
            raise ConfigError(
                f"a pivot table in the template reads {source.ref} of tab {sheet!r}, which this step fills with a table "
                f"whose headings start at {get_column_letter(left)}{top}; the pivot would be pointed at other cells than "
                f"it reads. Point the pivot at the table's cells in the template, or move the table with 'at'."
            )


# ---------------------------------------------------------------------------
# What a rewrite would lose
# ---------------------------------------------------------------------------

_MAIN: Final[str] = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_RELATION_ID: Final[str] = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
#: The parts of a tab that are read and written again. Anything else on a tab to fill is refused.
_KEPT_PARTS: Final[frozenset[str]] = frozenset(
    {
        "sheetPr", "dimension", "sheetViews", "sheetFormatPr", "cols", "sheetData", "sheetProtection", "autoFilter",
        "mergeCells", "conditionalFormatting", "dataValidations", "hyperlinks", "printOptions", "pageMargins",
        "pageSetup", "headerFooter", "rowBreaks", "colBreaks", "customSheetViews", "scenarios", "tableParts",
        "drawing", "legacyDrawing",
    }
)
#: The setting that lists, by name, each kind of loss the author accepts on a filled tab.
ACCEPT_TEMPLATE_LOSSES: Final[str] = "accept_template_losses"
#: The one kind of loss that cannot be accepted: written again, the formula would stop spilling, and its figures could change.
SPILLING_FORMULAS: Final[str] = "spilling_formulas"
#: What each part that would be lost holds: the name 'accept_template_losses' lists it by, and what it is in a reader's words.
_LOST_PARTS: Final[Mapping[str, tuple[str, str]]] = {
    "extLst": (
        "newer_features",
        "newer features kept in an extension, such as sparklines, data bars or icon sets of a newer kind, "
        "or a dropdown list that reads another tab",
    ),
    "picture": ("background_picture", "a background picture"),
    "legacyDrawingHF": ("header_footer_pictures", "a picture in the header or footer"),
    "drawingHF": ("header_footer_pictures", "a picture in the header or footer"),
    "oleObjects": ("embedded_objects", "an embedded object"),
    "controls": ("form_controls", "a form control, such as a button or a check box"),
    "ignoredErrors": ("ignored_errors", "cells whose error warnings (the green triangles) are switched off"),
    "protectedRanges": ("protected_ranges", "ranges protected with a password of their own"),
    "sortState": ("saved_sort", "a saved sort"),
    "phoneticPr": ("phonetic_settings", "phonetic guide settings"),
    "sheetCalcPr": ("calculation_setting", "a setting to work the tab out again on opening"),
    "dataConsolidate": ("data_consolidation", "a data consolidation"),
    "cellWatches": ("watched_cells", "watched cells"),
    "smartTags": ("smart_tags", "smart tags"),
    "webPublishItems": ("web_publishing", "web publishing settings"),
    "customProperties": ("custom_properties", "custom properties"),
}
#: A tab's cells, from <sheetData> to </sheetData>, with any namespace prefix.
_SHEET_DATA: Final[re.Pattern[bytes]] = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?sheetData\b(?:[^>]*/>|.*?</(?:[A-Za-z_][\w.-]*:)?sheetData\s*>)", re.DOTALL)
#: A cell holding a formula that spills (cm) or a picture or data type (vm), by its attribute.
_MARKED_CELL: Final[re.Pattern[bytes]] = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?c\s[^>]*?\b(cm|vm)\s*=")
#: The kinds of linked part a tab may have and keep. The printer's own settings are not kept, but the page setup is.
_KEPT_LINKS: Final[frozenset[str]] = frozenset({"drawing", "vmlDrawing", "comments", "table", "pivotTable", "hyperlink", "printerSettings"})
_DRAWN: Final[Mapping[str, tuple[str, str]]] = {
    "sp": ("shapes", "a shape or text box"),
    "grpSp": ("shapes", "a group of shapes"),
    "cxnSp": ("shapes", "a connector line"),
    "AlternateContent": ("newer_drawings", "a slicer, form control or other newer drawing"),
    "contentPart": ("ink", "ink drawn by hand"),
    "graphicFrame": ("diagrams", "a diagram or other object that is not a chart"),
}
#: Every name 'accept_template_losses' takes, in the order the help lists them. Spilling formulas are not among them.
LOSS_NAMES: Final[tuple[str, ...]] = tuple(
    dict.fromkeys(
        [
            "threaded_comments",
            *(name for name, _ in _LOST_PARTS.values()),
            *(name for name, _ in _DRAWN.values()),
            "other_drawings",
            "pictures_in_cells",
            "unreadable_pictures",
            "unreadable_charts",
            "comments_on_merged_cells",
            "linked_parts",
            "unread_parts",
        ]
    )
)


def accept_losses_field() -> ConfigField:
    """The top-level 'accept_template_losses' setting."""
    return ConfigField(
        type="array",
        description="With 'template_tab: fill': the kinds of content a filled template tab may lose when the workbook "
        "is written again, by the name a refusal gives, such as threaded_comments. Each kind listed is dropped instead "
        "of refused. Left out, a tab to fill holding any of them is refused.",
        non_empty=True,
        items=ConfigField(type="string", description="One kind, by name, such as threaded_comments.", enum=LOSS_NAMES),
    )


def validate_accepted_losses(config: Mapping[str, Any]) -> None:
    """Refuse 'accept_template_losses' when no tab is filled in place: it would do nothing."""
    accepted = config.get(ACCEPT_TEMPLATE_LOSSES)
    if accepted and not any(is_fill(entry) for entry in config["sheets"]):
        raise ConfigError(
            f"write_excel was given {ACCEPT_TEMPLATE_LOSSES!r} ({', '.join(accepted)}) with no tab filled by "
            f"'template_tab: fill'; it names what a filled tab may lose, so fill a tab or take it out."
        )


def template_losses(view: TemplateView, sheet: str) -> list[tuple[str, str]]:
    """Everything on a template tab that reading and writing the workbook again would lose: each kind's
    name, as 'accept_template_losses' lists it, and what it is. Each one once, in the order found."""
    from xml.etree import ElementTree

    from ._workbook_file import sheet_parts

    lost: list[tuple[str, str]] = []
    in_cells: set[tuple[str, str]] = set()
    owned: set[str] = set()
    pictures = charts = comments = 0
    with zipfile.ZipFile(view.path) as source:
        names = set(source.namelist())
        part = sheet_parts(source)[sheet]
        rels = _linked(source, names, part)
        data = source.read(part)
        # The cells are searched as text, and the rest of the tab, without them, read as XML: reading
        # every cell as XML took most of the time a large tab's check took.
        cells = _SHEET_DATA.search(data)
        if cells is not None:
            for found in _MARKED_CELL.finditer(data, cells.start(), cells.end()):
                in_cells.add(
                    (SPILLING_FORMULAS, "a formula that spills into the cells beside it (a dynamic array)")
                    if found.group(1) == b"cm"
                    else ("pictures_in_cells", "a picture in a cell or a linked data type")
                )
            data = data[: cells.start()] + data[cells.end() :]
        for child in ElementTree.fromstring(data):
            name = child.tag.rsplit("}", 1)[-1]
            if name not in _KEPT_PARTS:
                lost.append(_LOST_PARTS.get(name, ("unread_parts", f"the part {name!r}, which is not read")))
                # A part this one links to, such as a background's picture, goes with it.
                owned.update(value for item in child.iter() for key, value in item.attrib.items() if key == _RELATION_ID)
        lost.extend(sorted(in_cells))
        for rel, kind, target in rels:
            if rel in owned:
                continue
            if kind not in _KEPT_LINKS:
                lost.append(
                    ("threaded_comments", "threaded comments, with replies")
                    if kind == "threadedComment"
                    else ("linked_parts", f"a linked part of kind {kind!r}")
                )
            elif kind == "drawing":
                found, drawn = _drawn(source.read(target))
                pictures, charts = pictures + found[0], charts + found[1]
                lost.extend(drawn)
            elif kind == "vmlDrawing":
                text = source.read(target).decode("utf8", "replace")
                if re.search(r'ObjectType="(?!Note")', text):
                    lost.append(("form_controls", "a form control, such as a button or a check box"))
            elif kind == "comments":
                comments += len(ElementTree.fromstring(source.read(target)).findall(f"{_MAIN}commentList/{_MAIN}comment"))
    worksheet = view.book[sheet]
    if len(worksheet._images) < pictures:
        lost.append(
            (
                "unreadable_pictures",
                f"{pictures - len(worksheet._images)} picture(s) that cannot be read again, such as one in WMF, or with Pillow not installed",
            )
        )
    if len(worksheet._charts) < charts:
        lost.append(("unreadable_charts", f"{charts - len(worksheet._charts)} chart(s) that cannot be read again"))
    noted = sum(1 for cell in worksheet._cells.values() if cell.comment is not None)
    if noted < comments:
        lost.append(("comments_on_merged_cells", f"{comments - noted} comment(s) on merged cells"))
    return list(dict.fromkeys(lost))


def dropped_losses(view: TemplateView, sheet: str, accepted: Sequence[str]) -> list[str]:
    """What a filled tab holds that 'accept_template_losses' lets the rewrite drop, in a reader's words."""
    return [what for name, what in template_losses(view, sheet) if name in accepted]


def _refuse_what_would_be_lost(view: TemplateView, sheet: str, accepted: Sequence[str] = ()) -> None:
    """Refuse a tab to fill holding anything that is not read and written again, named, unless
    'accept_template_losses' lists its kind. Each refusal says which name to list."""
    refused = [
        f"{what}, which cannot be accepted: written again it would stop spilling, and its figures could change"
        if name == SPILLING_FORMULAS
        else f"{what} (list {name} in {ACCEPT_TEMPLATE_LOSSES!r} to drop it)"
        for name, what in template_losses(view, sheet)
        if name not in accepted
    ]
    if refused:
        raise ConfigError(
            f"write_excel cannot fill template tab {sheet!r} of '{Path(view.path).name}' in place: it holds "
            f"{'; '.join(refused)}. The workbook is read and written again, and that would be lost. Take it "
            f"out of the template tab, leave 'template_tab' out to replace the tab, or list the kind in "
            f"{ACCEPT_TEMPLATE_LOSSES!r} to have it dropped."
        )


def _linked(source: zipfile.ZipFile, names: set[str], part: str) -> list[tuple[str, str, str]]:
    """Each part a tab links to: its id, its kind, such as 'drawing', and its path in the file."""
    from xml.etree import ElementTree

    folder, name = posixpath.split(part)
    rels = f"{folder}/_rels/{name}.rels"
    if rels not in names:
        return []
    found = []
    for node in ElementTree.fromstring(source.read(rels)):
        if node.get("TargetMode") == "External":
            continue
        target = node.get("Target", "")
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
        found.append((node.get("Id", ""), node.get("Type", "").rsplit("/", 1)[-1], path))
    return found


def _drawn(xml: bytes) -> tuple[tuple[int, int], list[tuple[str, str]]]:
    """How many pictures and charts a drawing holds, and what else it holds, which would be lost: its kind and what it is."""
    from xml.etree import ElementTree

    pictures = charts = 0
    lost: list[tuple[str, str]] = []
    for anchor in ElementTree.fromstring(xml):
        for child in anchor:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag in ("from", "to", "pos", "ext", "clientData"):
                continue
            if tag == "pic":
                pictures += 1
            elif tag == "graphicFrame" and any(node.tag.endswith("}chart") for node in child.iter()):
                charts += 1
            else:
                lost.append(_DRAWN.get(tag, ("other_drawings", f"a drawing of kind {tag!r}")))
    return (pictures, charts), lost


# ---------------------------------------------------------------------------
# Template cells named by formula refs
# ---------------------------------------------------------------------------


def template_cell_figures(
    view: TemplateView,
    refs: Sequence[tuple[str, str]],
    kept: set[str],
    filled: Mapping[str, Sequence[Area]],
    *,
    values_only: bool,
    workbook: str,
) -> dict[str, tuple[str, float]]:
    """Each template cell a ref names, as a formula writes it, with the figure the template last saved in it.

    `kept` is the template tabs this workbook keeps as they are; `filled` gives, for each tab it fills,
    the cells written and cleared there. Refused: a cell on a tab replaced or left out, one a fill writes
    or clears, one holding a formula whose figure could change, and one with no saved figure or an error.
    """
    figures: dict[str, tuple[str, float]] = {}
    for sheet, text in refs:
        tab, row, column = template_cell_at(text, f"a ref on tab {sheet!r}")
        where = f"write_excel was given the template cell {text!r} in a ref on tab {sheet!r}"
        if tab not in kept and tab not in filled:
            raise ConfigError(f"{where}, but tab {tab!r} is replaced or left out of '{workbook}'; a ref reads a template tab the step keeps or fills.")
        hit = next((area for area in filled.get(tab, ()) if area.holds(row, column)), None)
        if hit is not None:
            raise ConfigError(f"{where}, which is inside {hit.what} on the tab this step fills; a ref reads a cell the step leaves as it was.")
        cell = view.book[tab].cell(row=row, column=column)
        if cell.data_type == "f" and not (values_only and tab in kept):
            raise ConfigError(
                f"{where}, which holds the formula {getattr(cell.value, 'text', cell.value)}; its saved figure may not be what a "
                f"spreadsheet works out once this step has written the workbook. Name a cell holding a plain figure, or set "
                f"'template_values_only' on a tab the step keeps, so the cell is written as that figure."
                + (
                    f" Tab {tab!r} is filled by this step, and a formula on a filled tab stays a formula even with "
                    f"'template_values_only', since it may read the rows written there."
                    if values_only and tab in filled
                    else ""
                )
            )
        saved = view.values[tab].cell(row=row, column=column)
        if saved.value is None:
            raise DataError(f"{where}, which has no saved figure; a spreadsheet counts an empty cell as 0.", offending=None, total=0)
        if saved.data_type == "e" or isinstance(saved.value, bool) or not isinstance(saved.value, int | float):
            what = f"the error {saved.value}" if saved.data_type == "e" else f"{saved.value!r}, not a figure"
            raise DataError(f"{where}, which holds {what}; a ref reads a cell holding a number.", offending=None, total=0)
        figures[text] = (template_cell_address(text), float(saved.value))
    return figures

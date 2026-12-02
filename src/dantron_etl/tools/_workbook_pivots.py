"""write_excel: keep a template's pivot tables reading the rows this step writes.

A pivot table in a template reads a range of a tab, and keeps a copy of what it last read. When the
step rewrites that tab, the pivot must read the new rows and be worked out again, or it shows the
template's figures. With 'pivots: {refresh_on_open: true}', each pivot that reads a rewritten tab is
pointed at the rows written, its old figures are cleared from its cells, and it is marked to be
worked out again when a spreadsheet opens the file. Without that setting such a pivot is refused,
since it would show last month's figures as this month's.
"""

import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..authoring import ConfigError, ConfigField

_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def pivots_field() -> ConfigField:
    return ConfigField(
        type="object",
        description="With 'template': what to do with a pivot table that reads a tab this step writes.",
        fields={
            "refresh_on_open": ConfigField(
                type="boolean",
                description="Set true to point each such pivot at the rows written and have the spreadsheet "
                "work it out again when it opens the file. Needed whenever a pivot reads a tab this step writes.",
            ),
            "clear_filters": ConfigField(
                type="boolean",
                description="Set true to show every item in those pivots, clearing the template's filters, "
                "such as a page filter set to one product.",
            ),
        },
    )


@dataclass(frozen=True)
class PivotSource:
    """What one pivot cache in a template reads: a tab and range, or a name, and its field names."""

    sheet: str | None
    ref: str | None
    name: str | None
    #: The fields read from the range's columns, by heading.
    fields: tuple[str, ...]
    #: The most columns of page filters any pivot on this cache lays out, side by side.
    page_columns: int = 0
    #: Fields the spreadsheet makes itself, such as 'Months (Day)' grouped from a date, each with the
    #: field it is built from, or None for one worked out by a formula over other fields.
    derived: tuple[tuple[str, str | None], ...] = ()


def pivot_sources(template: str) -> list[PivotSource]:
    """Every pivot cache in the template, read from the file without loading the workbook."""
    from xml.etree import ElementTree

    found = []
    with zipfile.ZipFile(template) as book:
        names = book.namelist()
        page_columns: dict[str, int] = {}
        for part in (name for name in names if name.startswith("xl/pivotTables/pivotTable") and name.endswith(".xml")):
            location = ElementTree.fromstring(book.read(part)).find(f"{_MAIN}location")
            columns = int(location.get("colPageCount", "0")) if location is not None else 0
            rels = part.replace("xl/pivotTables/", "xl/pivotTables/_rels/") + ".rels"
            if rels in names:
                for relation in ElementTree.fromstring(book.read(rels)):
                    cache = "xl/pivotCache/" + relation.get("Target", "").rsplit("/", 1)[-1]
                    page_columns[cache] = max(page_columns.get(cache, 0), columns)
        for part in sorted(name for name in names if name.startswith("xl/pivotCache/pivotCacheDefinition")):
            root = ElementTree.fromstring(book.read(part))
            source = root.find(f"{_MAIN}cacheSource/{_MAIN}worksheetSource")
            every = list(root.iter(f"{_MAIN}cacheField"))
            names = [field.get("name", "") for field in every]
            # A field the spreadsheet derives (databaseField="0") is not a column of the range: a date
            # grouping, rebuilt from its base field on refresh, or a calculated field. Names are compared
            # exactly as stored, never tidied, so a template whose headings were saved oddly still matches.
            fields = tuple(name for name, field in zip(names, every, strict=True) if field.get("databaseField", "1") != "0")
            derived = tuple((name, _base_of(field, names)) for name, field in zip(names, every, strict=True) if field.get("databaseField", "1") == "0")
            if source is None:
                found.append(PivotSource(None, None, None, fields, page_columns.get(part, 0), derived))
            else:
                found.append(PivotSource(source.get("sheet"), source.get("ref"), source.get("name"), fields, page_columns.get(part, 0), derived))
    return found


def check_pivots(config: Mapping[str, Any], sources: Sequence[PivotSource], tables: Mapping[str, Sequence[str] | None]) -> None:
    """Refuse a pivot that reads a tab this workbook writes, unless it can be pointed at the rows written.

    `tables` gives, for each tab written, its table's column names, or None for a tab with no table.
    'pivots' with no pivot reading a written tab is refused too, as a setting that does nothing.
    """
    settings = config.get("pivots") or {}
    reading = [source for source in sources if source.sheet in tables]
    for source in reading:
        assert source.sheet is not None
        if not settings.get("refresh_on_open"):
            raise ConfigError(
                f"write_excel rewrites tab {source.sheet!r}, which a pivot table in the template reads; the pivot "
                f"would go on showing the template's figures. Set pivots: {{refresh_on_open: true}} to point it at "
                f"the rows written and work it out again when the file opens"
            )
        if source.ref is None:
            raise ConfigError(
                f"write_excel rewrites tab {source.sheet!r}, which a pivot table in the template reads through the "
                f"name {source.name!r}, not a range; point the pivot at the tab's cells in the template"
            )
        if settings.get("clear_filters") and source.page_columns > 1:
            raise ConfigError(
                f"write_excel was given 'clear_filters' for a pivot table reading tab {source.sheet!r} whose page filters "
                f"sit in {source.page_columns} columns; only filters in one column can be shown as cleared. Put them in "
                f"one column in the template, or leave 'clear_filters' out"
            )
        columns = tables[source.sheet]
        if columns is None:
            raise ConfigError(f"write_excel writes no table on tab {source.sheet!r}, which a pivot table in the template reads")
        for name, base in source.derived:
            if base is not None and base not in columns:
                raise ConfigError(
                    f"a pivot table in the template groups field {name!r} from column {base!r} of tab {source.sheet!r}, which "
                    f"this step does not write there; the pivot would lose both. The columns written are: {', '.join(columns)}"
                )
        missing = [name for name in source.fields if name not in columns]
        if missing:
            raise ConfigError(
                f"a pivot table in the template reads column {missing[0]!r} of tab {source.sheet!r}, which this step "
                f"does not write there; the pivot would lose that field. The columns written are: {', '.join(columns)}"
            )
    if settings and not reading:
        raise ConfigError(
            "write_excel was given 'pivots', but no pivot table in the template reads a tab this step writes; remove 'pivots'"
        )


def point_pivots(workbook: Any, config: Mapping[str, Any], ranges: Mapping[str, str]) -> None:
    """Point every pivot reading a written tab at the range written there, clear its old figures, and
    mark it to be worked out again on opening; clear its filters if asked. `ranges` is by tab."""
    settings = config.get("pivots") or {}
    for worksheet in workbook.worksheets:
        for pivot in worksheet._pivots:
            source = pivot.cache.cacheSource.worksheetSource
            if source is None or source.sheet not in ranges:
                continue
            source.ref = ranges[source.sheet]
            pivot.cache.refreshOnLoad = True
            # The figures it showed were worked out from last run's rows; the spreadsheet puts the new ones in.
            for row in worksheet[pivot.location.ref]:
                for cell in row:
                    cell.value = None
            if settings.get("clear_filters"):
                _show_pages_cleared(worksheet, pivot)
                for page in pivot.pageFields or ():
                    page.item = None
                for field in pivot.pivotFields:
                    for item in field.items or ():
                        item.h = None


def _show_pages_cleared(worksheet: Any, pivot: Any) -> None:
    """Write '(All)' beside each page filter's label, as the spreadsheet will once it works the pivot out.

    The filters sit in one column above the pivot, one row each, with a blank row before the pivot;
    each filter's value is in the cell right of its label. Left alone, a program that reads the file
    first would see the template's filter, such as one product, over a pivot that has none.
    """
    from openpyxl.utils import range_boundaries

    left, top, _, _ = range_boundaries(pivot.location.ref)
    pages = list(pivot.pageFields or ())
    for index, _page in enumerate(pages):
        row = top - 1 - len(pages) + index
        if row >= 1 and worksheet.cell(row=row, column=left).value is not None:
            worksheet.cell(row=row, column=left + 1).value = "(All)"


def _base_of(field: Any, names: Sequence[str]) -> str | None:
    """The field a grouped cache field is built from, by its fieldGroup's 'base' index; None for a calculated field."""
    group = field.find(f"{_MAIN}fieldGroup")
    base = group.get("base") if group is not None else None
    if base is None or not base.isdigit() or int(base) >= len(names):
        return None
    return names[int(base)]

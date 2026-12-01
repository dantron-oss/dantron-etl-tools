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
    fields: tuple[str, ...]


def pivot_sources(template: str) -> list[PivotSource]:
    """Every pivot cache in the template, read from the file without loading the workbook."""
    from xml.etree import ElementTree

    found = []
    with zipfile.ZipFile(template) as book:
        for part in sorted(name for name in book.namelist() if name.startswith("xl/pivotCache/pivotCacheDefinition")):
            root = ElementTree.fromstring(book.read(part))
            source = root.find(f"{_MAIN}cacheSource/{_MAIN}worksheetSource")
            fields = tuple(field.get("name", "") for field in root.iter(f"{_MAIN}cacheField"))
            if source is None:
                found.append(PivotSource(None, None, None, fields))
            else:
                found.append(PivotSource(source.get("sheet"), source.get("ref"), source.get("name"), fields))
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
        columns = tables[source.sheet]
        if columns is None:
            raise ConfigError(f"write_excel writes no table on tab {source.sheet!r}, which a pivot table in the template reads")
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
                for page in pivot.pageFields or ():
                    page.item = None
                for field in pivot.pivotFields:
                    for item in field.items or ():
                        item.h = None

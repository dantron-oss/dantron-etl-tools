"""write_excel and a template pivot whose cache holds fields the spreadsheet derives.

A date field grouped by quarters or years gets extra cache fields, such as 'Quarters (Date)', with
databaseField="0" and a fieldGroup naming the field they are built from. They are not columns of
the data tab, so the check that every field the pivot reads is written must skip them, and check
their base field instead.

The rules pinned here, each with its mirror:

- A grouped field is not looked for among the written columns; its base field is. Without the base
  written, the step is refused naming both.
- A calculated field (databaseField="0", no group) is skipped too.
- A field read from the range is still refused when it is not written.
- Field names are compared exactly as the template stores them, never tidied.
"""

import zipfile
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from datetime import date

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

TEMPLATE = Path(__file__).parent.parent / "fixtures" / "pivot_saved_by_excel.xlsx"
ROWS = pl.DataFrame(
    {"Date": [date(2026, 4, 2)], "Region": ["North"], "Product": ["Widget"], "Amount": [10.0]}
)


def template_with(tmp_path: Path, extra_fields: str, rename: tuple[bytes, bytes] | None = None) -> Path:
    """The fixture with more cache fields added after the four it has, and optionally a field renamed."""
    made = tmp_path / "grouped.xlsx"
    with zipfile.ZipFile(TEMPLATE) as source, zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as copy:
        for item in source.infolist():
            data = source.read(item.filename)
            if "pivotCacheDefinition" in item.filename and item.filename.endswith(".xml"):
                data = data.replace(b'<cacheFields count="4">', f'<cacheFields count="{4 + extra_fields.count("<cacheField ")}">'.encode())
                data = data.replace(b"</cacheFields>", extra_fields.encode() + b"</cacheFields>")
                if rename is not None:
                    data = data.replace(*rename)
            copy.writestr(item, data)
    return made


GROUPED = (
    '<cacheField name="Quarters (Date)" numFmtId="0" databaseField="0"><sharedItems count="0"/>'
    '<fieldGroup base="0"><rangePr groupBy="quarters" startDate="2026-01-05T00:00:00" endDate="2026-04-01T00:00:00"/>'
    '<groupItems count="2"><s v="Qtr1"/><s v="Qtr2"/></groupItems></fieldGroup></cacheField>'
)
CALCULATED = '<cacheField name="Doubled" numFmtId="0" formula="Amount*2" databaseField="0"><sharedItems count="0"/></cacheField>'


def write(tmp_path: Path, template: Path, rows: pl.DataFrame = ROWS) -> Any:
    config = {
        "path": str(tmp_path / "out.xlsx"),
        "template": str(template),
        "overwrite": True,
        "pivots": {"refresh_on_open": True},
        "sheets": [{"port": "rows", "sheet": "Data"}],
    }
    return run_tool(WriteExcel(), Ports({"rows": rows}), config)


def test_a_grouped_date_field_is_not_looked_for_but_its_base_is(tmp_path: Path) -> None:
    write(tmp_path, template_with(tmp_path, GROUPED))
    assert (tmp_path / "out.xlsx").exists()


def test_without_the_base_field_written_it_is_refused_naming_both(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"'Quarters \(Date\)' from column 'Date'"):
        write(tmp_path, template_with(tmp_path, GROUPED), ROWS.drop("Date"))


def test_a_calculated_field_is_skipped(tmp_path: Path) -> None:
    write(tmp_path, template_with(tmp_path, CALCULATED))
    assert (tmp_path / "out.xlsx").exists()


def test_a_field_read_from_the_range_is_still_refused_when_not_written(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="column 'Product'"):
        write(tmp_path, template_with(tmp_path, GROUPED), ROWS.drop("Product"))


def test_names_are_compared_exactly_as_stored(tmp_path: Path) -> None:
    odd = "Amount â†’ net"
    template = template_with(tmp_path, "", (b'cacheField name="Amount"', f'cacheField name="{odd}"'.encode()))
    write(tmp_path, template, ROWS.rename({"Amount": odd}))
    with pytest.raises(ConfigError, match="the pivot would lose that field"):
        write(tmp_path, template, ROWS.rename({"Amount": "Amount → net"}))

"""write_excel and a template's pivot table that reads a tab the step writes.

The fixture, pivot_saved_by_excel.xlsx, is synthetic: a Data tab (Date, Region, Product, Amount)
and a Pivot tab summing Amount by Region and by month, filtered to one product, made with openpyxl
and then opened, refreshed and saved by a spreadsheet program, so its pivot is the program's own.

The rules pinned here, each with its mirror:

- A pivot reading a tab the step rewrites is refused without pivots: {refresh_on_open: true},
  before any file is written; a pivot reading a tab the step leaves alone is untouched.
- With it, the pivot reads the rows written, wherever the table sits; is marked to be worked out on
  opening; and its old figures are gone from its cells. Its grouping and layout stay.
- 'clear_filters' clears the page filter and shows '(All)' beside its label; without it the filter
  stays. Filters laid out in several columns cannot be shown cleared, so that is refused.
- A column the pivot uses that the step does not write is refused, naming it.
- A tab with no headed table cannot feed a pivot.
- 'pivots' that reaches no pivot is refused, and so is 'pivots' with no template.
"""

from datetime import date
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

TEMPLATE = Path(__file__).parent.parent / "fixtures" / "pivot_saved_by_excel.xlsx"
APRIL = pl.DataFrame(
    {
        "Date": [date(2026, 4, 2), date(2026, 4, 9), date(2026, 5, 1)],
        "Region": ["East", "West", "East"],
        "Product": ["Widget", "Widget", "Gadget"],
        "Amount": [10.0, 20.0, 30.0],
    }
)


def write(tmp_path: Path, frame: pl.DataFrame = APRIL, sheet: dict[str, Any] | None = None, **extra: Any) -> Path:
    out = tmp_path / "out.xlsx"
    entry = {"port": "rows", "sheet": "Data", **(sheet or {})}
    run_tool(WriteExcel(), Ports({"rows": frame}), {"path": str(out), "template": str(TEMPLATE), "overwrite": True, "sheets": [entry], **extra})
    return out


def pivot(path: Path) -> Any:
    return openpyxl.load_workbook(path)["Pivot"]._pivots[0]


class TestRefreshOnOpen:
    def test_without_it_a_pivot_on_a_rewritten_tab_is_refused_before_any_file(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="refresh_on_open"):
            write(tmp_path)
        assert not (tmp_path / "out.xlsx").exists()

    def test_a_pivot_on_a_tab_left_alone_is_untouched(self, tmp_path: Path) -> None:
        out = write(tmp_path, sheet={"sheet": "April"})
        table = pivot(out)
        assert (table.cache.cacheSource.worksheetSource.ref, openpyxl.load_workbook(out)["Pivot"]["B5"].value) == ("A1:D21", 210.25)

    def test_with_it_the_pivot_reads_the_rows_written_and_its_old_figures_are_gone(self, tmp_path: Path) -> None:
        out = write(tmp_path, pivots={"refresh_on_open": True})
        table = pivot(out)
        assert table.cache.cacheSource.worksheetSource.ref == "A1:D4"
        assert table.cache.refreshOnLoad is True
        cells = openpyxl.load_workbook(out)["Pivot"]["A3:E8"]
        assert all(cell.value is None for row in cells for cell in row)
        assert table.cache.cacheFields[0].fieldGroup.rangePr.groupBy == "months", "the grouping by month stays"
        assert (table.location.ref, [field.axis for field in table.pivotFields]) == ("A3:E8", ["axisCol", "axisRow", "axisPage", None])

    def test_a_pivot_saved_without_refresh_on_opening_is_marked_to_refresh(self, tmp_path: Path) -> None:
        import zipfile

        quiet = tmp_path / "quiet.xlsx"
        with zipfile.ZipFile(TEMPLATE) as source, zipfile.ZipFile(quiet, "w", zipfile.ZIP_DEFLATED) as copy:
            for item in source.infolist():
                data = source.read(item.filename)
                copy.writestr(item, data.replace(b' refreshOnLoad="1"', b"") if "pivotCacheDefinition" in item.filename else data)
        assert not openpyxl.load_workbook(quiet)["Pivot"]._pivots[0].cache.refreshOnLoad
        out = tmp_path / "out.xlsx"
        run_tool(WriteExcel(), Ports({"rows": APRIL}), {"path": str(out), "template": str(quiet), "overwrite": True, "pivots": {"refresh_on_open": True}, "sheets": [{"port": "rows", "sheet": "Data"}]})
        assert pivot(out).cache.refreshOnLoad is True

    def test_the_range_follows_the_table_wherever_it_sits(self, tmp_path: Path) -> None:
        out = write(tmp_path, sheet={"at": "C5"}, pivots={"refresh_on_open": True})
        assert pivot(out).cache.cacheSource.worksheetSource.ref == "C5:F8"

    def test_a_table_with_no_rows_gives_one_empty_row(self, tmp_path: Path) -> None:
        out = write(tmp_path, APRIL.head(0), sheet={"allow_empty": True}, pivots={"refresh_on_open": True})
        assert pivot(out).cache.cacheSource.worksheetSource.ref == "A1:D2"


class TestFilters:
    def test_clear_filters_clears_the_page_filter_and_without_it_it_stays(self, tmp_path: Path) -> None:
        kept = write(tmp_path, pivots={"refresh_on_open": True})
        assert [page.item for page in pivot(kept).pageFields] == [1]
        cleared = write(tmp_path, pivots={"refresh_on_open": True, "clear_filters": True})
        assert [page.item for page in pivot(cleared).pageFields] == [None]

    def test_clear_filters_shows_all_beside_the_filters_label_and_without_it_the_filter_stays(self, tmp_path: Path) -> None:
        kept = openpyxl.load_workbook(write(tmp_path, pivots={"refresh_on_open": True}))["Pivot"]
        assert (kept["A1"].value, kept["B1"].value) == ("Product", "Widget")
        cleared = openpyxl.load_workbook(write(tmp_path, pivots={"refresh_on_open": True, "clear_filters": True}))["Pivot"]
        assert (cleared["A1"].value, cleared["B1"].value) == ("Product", "(All)")

    def test_clear_filters_on_filters_in_several_columns_is_refused(self, tmp_path: Path) -> None:
        import zipfile

        wide = tmp_path / "wide.xlsx"
        with zipfile.ZipFile(TEMPLATE) as source, zipfile.ZipFile(wide, "w", zipfile.ZIP_DEFLATED) as copy:
            for item in source.infolist():
                data = source.read(item.filename)
                copy.writestr(item, data.replace(b'colPageCount="1"', b'colPageCount="2"') if "pivotTables/pivotTable1" in item.filename else data)
        config = {"path": str(tmp_path / "out.xlsx"), "template": str(wide), "overwrite": True, "sheets": [{"port": "rows", "sheet": "Data"}]}
        with pytest.raises(ConfigError, match="in 2 columns"):
            run_tool(WriteExcel(), Ports({"rows": APRIL}), {**config, "pivots": {"refresh_on_open": True, "clear_filters": True}})
        run_tool(WriteExcel(), Ports({"rows": APRIL}), {**config, "pivots": {"refresh_on_open": True}})


    def test_clear_filters_shows_a_hidden_item_and_without_it_it_stays_hidden(self, tmp_path: Path) -> None:
        import zipfile

        hidden = tmp_path / "hidden.xlsx"
        region = b'<item x="2"/><item x="0"/><item x="1"/><item t="default"/>'
        with zipfile.ZipFile(TEMPLATE) as source, zipfile.ZipFile(hidden, "w", zipfile.ZIP_DEFLATED) as copy:
            for item in source.infolist():
                data = source.read(item.filename)
                if "pivotTables/pivotTable1" in item.filename:
                    assert data.count(region) == 1
                    data = data.replace(region, b'<item x="2"/><item x="0" h="1"/><item x="1"/><item t="default"/>')
                copy.writestr(item, data)

        def hidden_items(**pivots: bool) -> list[Any]:
            out = tmp_path / "out.xlsx"
            run_tool(WriteExcel(), Ports({"rows": APRIL}), {"path": str(out), "template": str(hidden), "overwrite": True, "pivots": {"refresh_on_open": True, **pivots}, "sheets": [{"port": "rows", "sheet": "Data"}]})
            return [item.x for item in pivot(out).pivotFields[1].items if item.h]

        assert hidden_items() == [0]
        assert hidden_items(clear_filters=True) == []


class TestRefusals:
    def test_a_column_the_pivot_uses_that_is_not_written_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="column 'Product'"):
            write(tmp_path, APRIL.drop("Product"), pivots={"refresh_on_open": True})

    @pytest.mark.parametrize("sheet", [{"headings": False}, {"kind": "notes"}], ids=["no_headings", "notes"])
    def test_a_tab_with_no_headed_table_cannot_feed_a_pivot(self, tmp_path: Path, sheet: dict[str, Any]) -> None:
        frame = pl.DataFrame({"text": ["a"]}) if sheet.get("kind") else APRIL
        with pytest.raises(ConfigError, match="no table on tab 'Data'"):
            write(tmp_path, frame, sheet=sheet, pivots={"refresh_on_open": True})

    def test_pivots_that_reach_no_pivot_are_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="no pivot table in the template reads"):
            write(tmp_path, sheet={"sheet": "April"}, pivots={"refresh_on_open": True})

    def test_pivots_with_no_template_are_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="'pivots' with no 'template'"):
            run_tool(WriteExcel(), Ports({"rows": APRIL}), {"path": str(tmp_path / "o.xlsx"), "pivots": {"refresh_on_open": True}, "sheets": [{"port": "rows", "sheet": "Data"}]})

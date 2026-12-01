"""write_excel: tables at a cell, more tables on a tab (blocks), fixed text cells, a merged header band.

The rules pinned here, each with its mirror:

- 'at' puts a table's headings at a cell; left out, A1 or under the title rows. A cell inside the
  title rows is refused.
- A block sits at its own cell, or 'gap_after_previous' blank rows under the table before it, in
  that table's column. Its table settings are its own: the entry's do not reach it, nor its the entry's.
- Fixed cells hold text in a named style, kept as text even when it starts with '='.
- A header band puts each band once, merged over its run of neighbouring columns, in the row above
  the headings, which move down by one. A band over a column the table lacks, or over one column
  twice, is refused.
- Two things that would take one cell are refused before anything is written; touching is fine.
- An empty block needs its own 'allow_empty'. Blocks split per file with 'file_name_from'.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


def tab(path: Path, name: str = "Journal") -> Any:
    return openpyxl.load_workbook(path)[name]


def grid(sheet: Any, cells: str) -> list[list[Any]]:
    return [[cell.value for cell in row] for row in sheet[cells]]


LINES = pl.DataFrame({"account": ["4000", "4100"], "amount": [100.0, 50.25]})
RATES = pl.DataFrame({"fee": ["Card", "Bank"], "rate": [0.029, 0.01]})
BY_ACCOUNT = pl.DataFrame({"account": ["4000"], "total": [150.25]})


def journal(path: Path, **entry: Any) -> dict[str, Any]:
    return {"path": str(path), "sheets": [{"port": "lines", "sheet": "Journal", **entry}]}


class TestATableAtACell:
    def test_at_puts_the_headings_there(self, tmp_path: Path) -> None:
        write({"lines": LINES}, journal(tmp_path / "a.xlsx", at="B11"))
        sheet = tab(tmp_path / "a.xlsx")
        assert grid(sheet, "B11:C13") == [["account", "amount"], ["4000", 100.0], ["4100", 50.25]]
        assert sheet["A11"].value is None and sheet["B10"].value is None

    def test_at_below_the_title_rows_is_allowed_and_inside_them_is_refused(self, tmp_path: Path) -> None:
        title = [{"text": "Journal", "style": "h1"}, {"text": "note"}]
        write({"lines": LINES}, journal(tmp_path / "a.xlsx", title=title, at="A4"))
        assert tab(tmp_path / "a.xlsx")["A4"].value == "account"
        assert "inside its 2 title row(s)" in refusal(ConfigError, {"lines": LINES}, journal(tmp_path / "b.xlsx", title=title, at="C2"))

    @pytest.mark.parametrize("cell", ["a1", "A0", "11", "AAAA1"])
    def test_a_cell_that_is_not_a_cell_is_refused(self, tmp_path: Path, cell: str) -> None:
        assert "name one cell" in refusal(ConfigError, {"lines": LINES}, journal(tmp_path / "a.xlsx", at=cell))


class TestBlocks:
    def test_a_block_at_a_cell_has_its_own_settings_and_not_the_entrys(self, tmp_path: Path) -> None:
        config = journal(
            tmp_path / "a.xlsx",
            at="A11",
            formats=[{"type": "Float64", "format": "#,##0.00"}],
            blocks=[{"port": "rates", "at": "G4", "formats": [{"column": "rate", "format": "0.0%"}], "header": {"bold": True}}],
        )
        write({"lines": LINES, "rates": RATES}, config)
        sheet = tab(tmp_path / "a.xlsx")
        assert grid(sheet, "G4:H6") == [["fee", "rate"], ["Card", 0.029], ["Bank", 0.01]]
        assert sheet["H5"].number_format == "0.0%" and sheet["G4"].font.b
        assert sheet["B12"].number_format == "#,##0.00" and not sheet["A11"].font.b, "the block's settings stay on the block"

    def test_gap_after_previous_starts_under_the_table_before_in_its_column(self, tmp_path: Path) -> None:
        config = journal(
            tmp_path / "a.xlsx",
            at="B2",
            blocks=[{"port": "by_account", "gap_after_previous": 3}, {"port": "rates", "gap_after_previous": 0}],
        )
        write({"lines": LINES, "by_account": BY_ACCOUNT, "rates": RATES}, config)
        sheet = tab(tmp_path / "a.xlsx")
        # Lines take B2:C4; three blank rows; by_account at B8:C9; rates right under at B10.
        assert grid(sheet, "B8:C9") == [["account", "total"], ["4000", 150.25]]
        assert grid(sheet, "B10:C10") == [["fee", "rate"]]
        assert [sheet.cell(row=row, column=2).value for row in (5, 6, 7)] == [None, None, None]

    def test_a_block_is_an_input_port_of_the_step(self) -> None:
        config = {"path": "x.xlsx", "sheets": [{"port": "lines", "sheet": "J", "header_band": {"port": "bands"}, "blocks": [{"port": "rates", "at": "G4", "header_band": {"port": "rate_bands"}}]}]}
        assert WriteExcel().input_ports_for(config) == ("lines", "bands", "rates", "rate_bands")

    def test_each_table_gets_its_own_table_name(self, tmp_path: Path) -> None:
        write({"lines": LINES, "rates": RATES}, journal(tmp_path / "a.xlsx", table={}, blocks=[{"port": "rates", "at": "G1", "table": {}}]))
        assert set(tab(tmp_path / "a.xlsx").tables) == {"Journal", "Journal_rates"}

    def test_a_block_table_named_like_the_entrys_is_refused(self, tmp_path: Path) -> None:
        config = journal(tmp_path / "a.xlsx", table={}, blocks=[{"port": "rates", "at": "G1", "table": {"name": "journal"}}])
        assert "two tables named" in refusal(DataError, {"lines": LINES, "rates": RATES}, config)

    def test_an_empty_block_needs_its_own_allow_empty(self, tmp_path: Path) -> None:
        config = journal(tmp_path / "a.xlsx", allow_empty=True, blocks=[{"port": "rates", "at": "G1"}])
        assert "a block on tab 'Journal'" in refusal(DataError, {"lines": LINES, "rates": RATES.head(0)}, config)
        config["sheets"][0]["blocks"][0]["allow_empty"] = True
        write({"lines": LINES, "rates": RATES.head(0)}, config)
        assert grid(tab(tmp_path / "a.xlsx"), "G1:H2") == [["fee", "rate"], [None, None]]

    def test_widest_wins_where_two_tables_share_a_column(self, tmp_path: Path) -> None:
        config = journal(tmp_path / "a.xlsx", widths=[{"column": "account", "width": 30}], blocks=[{"port": "rates", "gap_after_previous": 1, "widths": [{"column": "fee", "width": 12}]}])
        write({"lines": LINES, "rates": RATES}, config)
        assert tab(tmp_path / "a.xlsx").column_dimensions["A"].width == 30

    @pytest.mark.parametrize(
        ("block", "says"),
        [
            pytest.param({"port": "rates"}, "neither of 'at' and 'gap_after_previous'", id="no_place"),
            pytest.param({"port": "rates", "at": "G1", "gap_after_previous": 1}, "both of 'at'", id="two_places"),
            pytest.param({"port": "rates", "gap_after_previous": -1}, "0 to 1000", id="a_negative_gap"),
            pytest.param({"port": "rates", "at": "G1", "formats": [{"format": "0"}]}, "neither 'type' nor 'column'", id="a_bad_rule_inside"),
        ],
    )
    def test_a_block_that_cannot_be_placed_is_refused(self, tmp_path: Path, block: dict[str, Any], says: str) -> None:
        assert says in refusal(ConfigError, {"lines": LINES, "rates": RATES}, journal(tmp_path / "a.xlsx", blocks=[block]))

    def test_a_block_reading_the_entrys_own_port_is_refused(self, tmp_path: Path) -> None:
        assert "twice" in refusal(ConfigError, {"lines": LINES}, journal(tmp_path / "a.xlsx", blocks=[{"port": "lines", "at": "G1"}]))

    def test_a_blocks_rule_naming_a_column_its_port_lacks_is_refused(self, tmp_path: Path) -> None:
        config = journal(tmp_path / "a.xlsx", blocks=[{"port": "rates", "at": "G1", "formats": [{"column": "amount", "format": "0"}]}])
        assert "'rates' does not carry" in refusal(ConfigError, {"lines": LINES, "rates": RATES}, config)

    @pytest.mark.parametrize(
        ("entry", "says"), [({"kind": "notes"}, "notes tab"), ({"sheet": "J *", "sheet_name_from": "account"}, "blocks go on a table tab")]
    )
    def test_blocks_on_a_notes_tab_or_one_tab_per_value_are_refused(self, tmp_path: Path, entry: dict[str, Any], says: str) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "lines", "sheet": "J", **entry, "blocks": [{"port": "rates", "at": "G1"}]}]}
        assert says in refusal(ConfigError, {"lines": LINES, "rates": RATES}, config)

    def test_blocks_split_per_file(self, tmp_path: Path) -> None:
        lines = LINES.with_columns(pl.Series("region", ["North", "South"]))
        rates = RATES.with_columns(pl.Series("region", ["North", "North"]))
        config = {
            "path": str(tmp_path / "j_*.xlsx"),
            "file_name_from": "region",
            "sheets": [{"port": "lines", "sheet": "Journal", "blocks": [{"port": "rates", "at": "E1", "allow_empty": True}]}],
        }
        write({"lines": lines, "rates": rates}, config)
        assert grid(tab(tmp_path / "j_North.xlsx"), "E1:F3") == [["fee", "rate"], ["Card", 0.029], ["Bank", 0.01]]
        assert grid(tab(tmp_path / "j_South.xlsx"), "E1:F2") == [["fee", "rate"], [None, None]]


class TestFixedCells:
    def test_a_fixed_cell_holds_its_text_in_its_style_and_an_equals_sign_stays_text(self, tmp_path: Path) -> None:
        cells = [{"at": "G3", "text": "Fee rates", "style": "h2"}, {"at": "G2", "text": "=SUM(A:A)"}]
        write({"lines": LINES}, journal(tmp_path / "a.xlsx", at="A5", cells=cells))
        sheet = tab(tmp_path / "a.xlsx")
        assert sheet["G3"].value == "Fee rates" and sheet["G3"].font.b and sheet["G3"].font.sz == 12
        assert sheet["G2"].value == "=SUM(A:A)" and sheet["G2"].data_type == "s"


MONTHS = pl.DataFrame({"partner": ["A"], "Jan 26": [1.0], "Feb 26": [2.0], "Jan 27": [3.0], "Total": [6.0]})
BANDS = pl.DataFrame({"column": ["Jan 26", "Feb 26", "Jan 27"], "band": ["2026", "2026", "2027"]})


class TestHeaderBand:
    def config(self, path: Path, **entry: Any) -> dict[str, Any]:
        return {"path": str(path), "sheets": [{"port": "grid", "sheet": "Grid", "header_band": {"port": "bands"}, **entry}]}

    def test_each_band_is_merged_over_its_run_of_columns_in_the_row_above_the_headings(self, tmp_path: Path) -> None:
        write({"grid": MONTHS, "bands": BANDS}, self.config(tmp_path / "a.xlsx", header={"bold": True, "fill": "#DDEBF7"}))
        sheet = tab(tmp_path / "a.xlsx", "Grid")
        assert grid(sheet, "A1:E2") == [[None, "2026", None, "2027", None], ["partner", "Jan 26", "Feb 26", "Jan 27", "Total"]]
        assert [str(merged) for merged in sheet.merged_cells.ranges] == ["B1:C1"]
        assert sheet["B1"].font.b and sheet["B1"].fill.fgColor.rgb == "FFDDEBF7" and sheet["B1"].alignment.horizontal == "center"
        assert grid(sheet, "A3:E3") == [["A", 1.0, 2.0, 3.0, 6.0]]

    def test_the_same_band_on_columns_apart_is_two_merges(self, tmp_path: Path) -> None:
        bands = pl.DataFrame({"column": ["Jan 26", "Feb 26", "Total"], "band": ["2026", "2026", "2026"]})
        write({"grid": MONTHS, "bands": bands}, self.config(tmp_path / "a.xlsx"))
        sheet = tab(tmp_path / "a.xlsx", "Grid")
        assert [str(merged) for merged in sheet.merged_cells.ranges] == ["B1:C1"]
        assert sheet["E1"].value == "2026" and sheet["D1"].value is None

    def test_a_band_under_title_rows_and_at_a_cell_moves_with_the_table(self, tmp_path: Path) -> None:
        write({"grid": MONTHS, "bands": BANDS}, self.config(tmp_path / "a.xlsx", title=[{"text": "Grid"}], at="B3"))
        sheet = tab(tmp_path / "a.xlsx", "Grid")
        assert sheet["C3"].value == "2026" and sheet["B4"].value == "partner"
        assert [str(merged) for merged in sheet.merged_cells.ranges] == ["C3:D3"]

    @pytest.mark.parametrize(
        ("bands", "error", "says"),
        [
            pytest.param(BANDS.rename({"band": "year"}), ConfigError, "text columns 'column' and 'band'", id="no_band_column"),
            pytest.param(BANDS.with_columns(pl.lit(2026).alias("band")), ConfigError, "text columns 'column' and 'band'", id="band_not_text"),
            pytest.param(pl.DataFrame({"column": ["Mar 26"], "band": ["2026"]}), DataError, "'Mar 26'", id="a_column_the_table_lacks"),
            pytest.param(pl.DataFrame({"column": ["Jan 26", "Jan 26"], "band": ["2026", "2027"]}), DataError, "two bands over", id="one_column_twice"),
        ],
    )
    def test_a_band_that_cannot_sit_over_the_table_is_refused(self, tmp_path: Path, bands: pl.DataFrame, error: type[Exception], says: str) -> None:
        assert says in refusal(error, {"grid": MONTHS, "bands": bands}, self.config(tmp_path / "a.xlsx"))
        assert not (tmp_path / "a.xlsx").exists()


class TestOverlaps:
    def test_a_block_on_the_tables_cells_is_refused_naming_both(self, tmp_path: Path) -> None:
        message = refusal(DataError, {"lines": LINES, "rates": RATES}, journal(tmp_path / "a.xlsx", blocks=[{"port": "rates", "at": "B3"}]))
        assert "port 'lines'" in message and "port 'rates'" in message
        assert not (tmp_path / "a.xlsx").exists()

    def test_a_block_that_overlaps_only_once_the_rows_arrive_is_refused(self, tmp_path: Path) -> None:
        config = journal(tmp_path / "a.xlsx", blocks=[{"port": "rates", "at": "A5"}])
        write({"lines": LINES, "rates": RATES}, config)
        more = pl.concat([LINES, LINES])
        assert "same cells" in refusal(DataError, {"lines": more, "rates": RATES}, {**config, "overwrite": True})

    def test_a_fixed_cell_inside_a_table_is_refused(self, tmp_path: Path) -> None:
        assert "fixed cell B2" in refusal(DataError, {"lines": LINES}, journal(tmp_path / "a.xlsx", cells=[{"at": "B2", "text": "x"}]))

    def test_a_band_row_counts_as_the_tables(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "grid", "sheet": "Grid", "at": "A2", "header_band": {"port": "bands"}, "cells": [{"at": "C2", "text": "x"}]}]}
        assert "same cells" in refusal(DataError, {"grid": MONTHS, "bands": BANDS}, config)

    def test_tables_that_only_touch_are_fine(self, tmp_path: Path) -> None:
        config = journal(tmp_path / "a.xlsx", blocks=[{"port": "rates", "at": "C1"}, {"port": "by_account", "gap_after_previous": 0}])
        write({"lines": LINES, "rates": RATES, "by_account": BY_ACCOUNT}, config)
        sheet = tab(tmp_path / "a.xlsx")
        assert grid(sheet, "A1:D1") == [["account", "amount", "fee", "rate"]]
        assert sheet["C4"].value == "account"

"""write_excel filling a template tab in place: 'template_tab: fill', 'clear', and template cells in refs.

Every template here is synthetic, built by the test with xlsxwriter or openpyxl.

The rules pinned here, each with its mirror:

- 'template_tab: fill' keeps the tab: its other cells, styles, merged ranges, pictures, charts,
  comments, conditional formats, data validations and filters stay. 'replace' (and leaving it out)
  writes the tab afresh, and none of them stay. Fill needs no 'overwrite'; replace still does.
- 'clear' empties the values of its ranges first and keeps their styles; without it an old row
  lingers. 'A2:H' runs to the tab's last used row; 'A2:H10' stops at row 10.
- A null written over a template value empties the cell; it never lets the old value show through.
- A cell written keeps the template's number format and font unless a rule sets one; a rule wins.
  A date into a General cell gets the date format; into a date-formatted cell it keeps that one.
- 'headings: false' leaves the template's own headings in place.
- Refused at load: a tab the template lacks (naming its tabs), 'clear' without fill, a malformed
  range, fill with no template, fill with one tab per value. Accepted: each well-formed range.
- Refused before any file: a written cell on a template formula outside 'clear' (inside it is
  fine), inside an array formula's cells, on a merged range, on a template table or pivot; a
  'table' over a template filter; a pivot reading the tab from other cells than the written table.
- A tab to fill holding something a rewrite loses is refused, naming it; the same template with the
  tab replaced is not refused. A picture that cannot be read again is refused; one that can is kept.
- A template table on a filled tab keeps its name in use.
- With 'template_values_only', formulas on a filled tab stay formulas; on a kept tab they become values.
- Two runs give the same bytes.
- 'template_cell' refs: the formula reads the template cell and is checked against its saved
  figure, refused when the flow's figure differs. Refused: no saved figure, an error, text, a cell
  holding a formula (unless 'template_values_only' freezes it on a kept tab; on a filled tab with
  'template_values_only' the refusal says a formula there stays a formula, and without it does not),
  a tab replaced or left
  out (at load, and per workbook when the rows name the tab), a cell a fill writes or clears, a
  malformed address, and one given with 'port' or 'where'.
- 'template_formula_errors': keep writes the saved error as an error value, blank leaves the cell
  empty, and each says how many on which tabs as a note; refuse (the default) stops the run. A
  formula with no saved result is refused under every setting. It needs 'template_values_only'.
"""

import struct
import zipfile
import zlib
from datetime import date, datetime
from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest
import xlsxwriter

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

ROWS = pl.DataFrame({"account": ["4000", "1000"], "region": ["North", "South"], "amount": [1234.56, -5.5]})
PIVOT_TEMPLATE = Path(__file__).parent.parent / "fixtures" / "pivot_saved_by_excel.xlsx"


def _png(path: Path) -> Path:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b""))
    return path


def partner_template(path: Path, extra: str | None = None, old_rows: int = 3) -> Path:
    """Detail: bold headings, `old_rows` of last month, a rate in I2, a formula in J2, a picture, a comment,
    a merged label, a conditional format, a dropdown and a chart. Ledger: a figure, a formula and an error.
    `extra` adds one more thing to Detail."""
    logo = _png(path.parent / "logo.png")
    with xlsxwriter.Workbook(str(path)) as book:
        bold = book.add_format({"bold": True})
        detail = book.add_worksheet("Detail")
        detail.write_row(0, 0, ["account", "region", "amount"], bold)
        for row in range(1, old_rows + 1):
            detail.write_row(row, 0, ["9999", "Old", 1.0 * row])
        detail.write_string("I1", "Rate")
        detail.write_number("I2", 0.2)
        detail.write_formula("J2", "=I2*2", None, 0.4)
        detail.merge_range("E1:F1", "Notes", None)
        detail.insert_image("K2", str(logo))
        detail.write_comment("I1", "Agreed with Partner A")
        detail.conditional_format("C2:C50", {"type": "cell", "criteria": "<", "value": 0, "format": bold})
        detail.data_validation("B2:B50", {"validate": "list", "source": ["North", "South"]})
        chart = book.add_chart({"type": "column"})
        chart.add_series({"values": "=Detail!$C$2:$C$4"})
        detail.insert_chart("K10", chart)
        if extra == "textbox":
            detail.insert_textbox("M20", "Read me")
        elif extra == "button":
            detail.insert_button("M30", {"caption": "Go"})
        elif extra == "sparkline":
            detail.add_sparkline("G2", {"range": "Detail!C2:C4"})
        elif extra == "data_bar":
            detail.conditional_format("C2:C50", {"type": "data_bar", "data_bar_2010": True})
        elif extra == "header_picture":
            detail.set_header("&L&G", {"image_left": str(logo)})
        elif extra == "background":
            detail.set_background(str(logo))
        elif extra == "ignored_errors":
            detail.ignore_errors({"number_stored_as_text": "A1:A50"})
        elif extra == "spill":
            detail.write_dynamic_array_formula("H2:H3", "=I2:I3*2", None, 0.4)
        ledger = book.add_worksheet("Ledger")
        ledger.write_number("L2", 500)
        ledger.write_formula("L3", "=L2*2", None, 1000)
        ledger.write_formula("L4", "=NA()", None, "#N/A")
        ledger.write_string("L5", "n/a")
        ledger.write_formula("L6", "=L2+1", None, "")
    return path


def fill(tmp_path: Path, made: Path, entry: dict[str, Any] | None = None, rows: pl.DataFrame = ROWS, **extra: Any) -> Path:
    out = tmp_path / "out.xlsx"
    sheet = {"port": "rows", "sheet": "Detail", "template_tab": "fill", "clear": ["A2:H"], **(entry or {})}
    run_tool(WriteExcel(), Ports({"rows": rows}), {"path": str(out), "template": str(made), "sheets": [sheet], **extra})
    return out


def check(tmp_path: Path, config: dict[str, Any]) -> None:
    WriteExcel().validate_config(
        {"path": str(tmp_path / "o.xlsx"), "overwrite": False, "template_values_only": False, "template_formula_errors": "refuse", **config}
    )


class TestFillKeepsTheTab:
    def test_the_rows_go_in_and_everything_else_on_the_tab_stays(self, tmp_path: Path) -> None:
        tab = openpyxl.load_workbook(fill(tmp_path, partner_template(tmp_path / "t.xlsx")))["Detail"]
        assert [[cell.value for cell in row] for row in tab["A1:C4"]] == [
            ["account", "region", "amount"], ["4000", "North", 1234.56], ["1000", "South", -5.5], [None, None, None]
        ]
        assert (tab["I1"].value, tab["I2"].value, tab["J2"].value, tab["A1"].font.b) == ("Rate", 0.2, "=I2*2", True)
        assert [str(merged) for merged in tab.merged_cells.ranges] == ["E1:F1"]
        assert (len(tab._images), len(tab._charts), len(tab.conditional_formatting), len(tab.data_validations.dataValidation)) == (1, 1, 1, 1)
        assert tab["I1"].comment.text == "Agreed with Partner A"

    def test_replacing_the_tab_keeps_none_of_it(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        tab = openpyxl.load_workbook(fill(tmp_path, made, {"template_tab": "replace", "clear": None}, overwrite=True))["Detail"]
        assert (tab["I2"].value, len(tab._images), len(tab.merged_cells.ranges), tab["A1"].font.b) == (None, 0, 0, False)

    def test_fill_needs_no_overwrite_and_replace_still_does(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        fill(tmp_path, made)
        with pytest.raises(ConfigError, match="overwrite"):
            run_tool(WriteExcel(), Ports({"rows": ROWS}), {"path": str(tmp_path / "r.xlsx"), "template": str(made), "sheets": [{"port": "rows", "sheet": "Detail"}]})

    def test_without_clear_an_old_row_lingers(self, tmp_path: Path) -> None:
        tab = openpyxl.load_workbook(fill(tmp_path, partner_template(tmp_path / "t.xlsx"), {"clear": None}))["Detail"]
        assert [cell.value for cell in tab["A4:C4"][0]] == ["9999", "Old", 3.0]

    def test_an_open_range_runs_to_the_last_used_row_and_a_closed_one_stops(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx", old_rows=40)
        tab = openpyxl.load_workbook(fill(tmp_path, made))["Detail"]
        assert all(tab.cell(row=row, column=1).value is None for row in range(4, 45))
        tab = openpyxl.load_workbook(fill(tmp_path, made, {"clear": ["A2:H10"]}, overwrite=True))["Detail"]
        assert (tab["A10"].value, tab["A11"].value, tab["A41"].value) == (None, "9999", "9999")

    def test_clear_keeps_the_style_of_a_cell_it_empties(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        book = openpyxl.Workbook()
        book.active.title = "Detail"
        book.active["A5"] = "old"
        book.active["A5"].font = openpyxl.styles.Font(italic=True)
        book.save(made)
        tab = openpyxl.load_workbook(fill(tmp_path, made))["Detail"]
        assert (tab["A5"].value, tab["A5"].font.i) == (None, True)

    def test_a_null_empties_the_template_cell(self, tmp_path: Path) -> None:
        rows = pl.DataFrame({"account": ["4000"], "region": [None], "amount": [None]}, schema={"account": pl.String, "region": pl.String, "amount": pl.Float64})
        tab = openpyxl.load_workbook(fill(tmp_path, partner_template(tmp_path / "t.xlsx"), {"clear": None}, rows=rows))["Detail"]
        assert [cell.value for cell in tab["A2:C2"][0]] == ["4000", None, None]

    def test_a_cell_keeps_the_template_format_unless_a_rule_sets_one(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        book = openpyxl.Workbook()
        book.active.title = "Detail"
        for row in (2, 3):
            book.active.cell(row=row, column=3).number_format = "#,##0.00"
            book.active.cell(row=row, column=3).font = openpyxl.styles.Font(bold=True)
        book.save(made)
        tab = openpyxl.load_workbook(fill(tmp_path, made))["Detail"]
        assert (tab["C2"].number_format, tab["C2"].font.b, tab["A2"].number_format) == ("#,##0.00", True, "General")
        ruled = openpyxl.load_workbook(fill(tmp_path, made, {"formats": [{"column": "amount", "format": "0.0"}]}, overwrite=True))["Detail"]
        assert (ruled["C2"].number_format, ruled["C2"].font.b) == ("0.0", True)

    def test_a_date_into_a_general_cell_gets_a_date_format_and_into_a_date_cell_keeps_its_own(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        book = openpyxl.Workbook()
        book.active.title = "Detail"
        book.active["A3"].number_format = "dd/mm/yyyy"
        book.save(made)
        rows = pl.DataFrame({"day": [date(2026, 1, 31), date(2026, 2, 28)], "stamp": [datetime(2026, 1, 31, 9), datetime(2026, 2, 28, 9)]})
        tab = openpyxl.load_workbook(fill(tmp_path, made, rows=rows))["Detail"]
        assert (tab["A2"].number_format, tab["A3"].number_format, tab["B2"].number_format) == ("yyyy-mm-dd", "dd/mm/yyyy", "yyyy-mm-dd hh:mm:ss")

    def test_a_fields_date_keeps_the_template_date_format(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        book = openpyxl.Workbook()
        book.active.title = "Detail"
        book.active["B1"].number_format = "dd/mm/yyyy"
        book.save(made)
        rows = pl.DataFrame({"label": ["Period end", "Run on"], "date": [date(2026, 1, 31), date(2026, 2, 1)]})
        tab = openpyxl.load_workbook(fill(tmp_path, made, {"kind": "fields", "at": "A1", "clear": None}, rows=rows))["Detail"]
        assert (tab["B1"].number_format, tab["B2"].number_format, tab["A1"].value) == ("dd/mm/yyyy", "yyyy-mm-dd", "Period end")

    def test_without_headings_the_template_headings_stay(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        rows = ROWS.rename({"account": "a", "region": "b", "amount": "c"})
        tab = openpyxl.load_workbook(fill(tmp_path, made, {"headings": False, "at": "A2"}, rows=rows))["Detail"]
        assert [cell.value for cell in tab["A1:C2"][0]] + [cell.value for cell in tab["A1:C2"][1]] == ["account", "region", "amount", "4000", "North", 1234.56]

    def test_text_in_two_fonts_in_one_cell_keeps_its_fonts(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            book.add_worksheet("Detail").write_rich_string("G1", "plain ", book.add_format({"bold": True}), "bold")
        tab = openpyxl.load_workbook(fill(tmp_path, made), rich_text=True)["Detail"]
        assert [getattr(getattr(part, "font", None), "b", None) for part in tab["G1"].value] == [None, True]

    def test_two_runs_give_the_same_bytes(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        first = fill(tmp_path, made).read_bytes()
        assert fill(tmp_path, made, overwrite=True).read_bytes() == first

    def test_with_values_only_a_filled_tab_keeps_its_formulas_and_a_kept_tab_does_not(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            book.add_worksheet("Detail").write_formula("J2", "=1+1", None, 2)
            book.add_worksheet("Cover").write_formula("A1", "=SUM(1,2)", None, 3)
        written = openpyxl.load_workbook(fill(tmp_path, made, template_values_only=True))
        assert (written["Detail"]["J2"].value, written["Cover"]["A1"].value) == ("=1+1", 3)

    def test_each_workbook_of_a_file_per_value_is_filled(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        rows = ROWS.with_columns(pl.col("region").alias("partner"))
        config = {
            "path": str(tmp_path / "p_*.xlsx"), "file_name_from": "partner", "template": str(made),
            "sheets": [{"port": "rows", "sheet": "Detail", "template_tab": "fill", "clear": ["A2:H"]}],
        }
        run_tool(WriteExcel(), Ports({"rows": rows}), config)
        north = openpyxl.load_workbook(tmp_path / "p_North.xlsx")["Detail"]
        assert (north["A2"].value, north["A3"].value, north["I2"].value) == ("4000", None, 0.2)


class TestFillRefusedAtLoad:
    def test_a_tab_the_template_lacks_is_refused_naming_its_tabs(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        with pytest.raises(ConfigError, match="'Summary'.*Detail, Ledger"):
            check(tmp_path, {"template": str(made), "sheets": [{"port": "rows", "sheet": "Summary", "template_tab": "fill"}]})

    @pytest.mark.parametrize("text", ["A2:", "a2:h", "H2:A2", "A0", "A9:H2", "XFE1", "A2:H1048577", "A:H"])
    def test_a_malformed_range_is_refused(self, tmp_path: Path, text: str) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        with pytest.raises(ConfigError, match=f"'clear' range '{text}'"):
            check(tmp_path, {"template": str(made), "sheets": [{"port": "rows", "sheet": "Detail", "template_tab": "fill", "clear": [text]}]})

    def test_each_well_formed_range_is_accepted(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        check(tmp_path, {"template": str(made), "sheets": [{"port": "rows", "sheet": "Detail", "template_tab": "fill", "clear": ["A2:H", "J3:K3", "B4", "A2:XFD1048576"]}]})

    @pytest.mark.parametrize(
        ("entry", "template", "message"),
        [
            ({"clear": ["A2:H"]}, True, "'clear' on tab 'Detail' without 'template_tab: fill'"),
            ({"template_tab": "fill"}, False, "'template_tab: fill' on tab 'Detail' with no 'template'"),
            ({"template_tab": "fill", "sheet": "*", "sheet_name_from": "region"}, True, "one tab per value"),
        ],
        ids=["clear_without_fill", "no_template", "tab_per_value"],
    )
    def test_a_fill_that_cannot_work_is_refused(self, tmp_path: Path, entry: dict[str, Any], template: bool, message: str) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        with pytest.raises(ConfigError, match=message):
            check(tmp_path, {"template": str(made) if template else None, "sheets": [{"port": "rows", "sheet": "Detail", **entry}]})


class TestFillRefusedBeforeAnyFile:
    def refused(self, tmp_path: Path, made: Path, message: str, entry: dict[str, Any] | None = None, **extra: Any) -> None:
        with pytest.raises((ConfigError, DataError), match=message):
            fill(tmp_path, made, entry, **extra)
        assert not (tmp_path / "out.xlsx").exists()

    def test_a_formula_outside_clear_is_refused_and_inside_it_is_emptied(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        self.refused(tmp_path, made, r"over cell J2 of template tab 'Detail', which holds the formula =I2\*2", {"at": "H1", "clear": None})
        tab = openpyxl.load_workbook(fill(tmp_path, made, {"at": "H1", "clear": ["J2"]}))["Detail"]
        assert (tab["J2"].value, tab["H2"].value) == (1234.56, "4000")

    def test_a_cell_inside_an_array_formula_is_refused_unless_its_first_cell_is_cleared(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            book.add_worksheet("Detail").write_array_formula("A3:A4", "{=B3:B4*2}", None, 0)
        self.refused(tmp_path, made, "the table from port 'rows' over cell A3", {"at": "A4", "clear": None})
        self.refused(tmp_path, made, "over cell A3", {"at": "A4", "clear": ["A4"]})
        assert openpyxl.load_workbook(fill(tmp_path, made, {"at": "A4", "clear": ["A3"]}))["Detail"]["A5"].value == "4000"

    def test_a_merged_range_in_the_way_is_refused(self, tmp_path: Path) -> None:
        self.refused(tmp_path, partner_template(tmp_path / "t.xlsx"), "merged cells E1:F1", {"at": "D1"})

    def test_a_template_table_written_or_cleared_over_is_refused_and_one_elsewhere_stays(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            book.add_worksheet("Detail").add_table("M1:N3", {"name": "Rates", "columns": [{"header": "x"}, {"header": "y"}]})
        self.refused(tmp_path, made, "template table 'Rates'", {"at": "L1", "clear": None})
        self.refused(tmp_path, made, "'clear' range 'A2:N3'.*template table 'Rates'", {"clear": ["A2:N3"]})
        assert list(openpyxl.load_workbook(fill(tmp_path, made))["Detail"].tables) == ["Rates"]

    def test_a_template_table_name_on_a_filled_tab_stays_in_use(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            book.add_worksheet("Detail").add_table("M1:N3", {"name": "Rates", "columns": [{"header": "x"}, {"header": "y"}]})
        self.refused(tmp_path, made, "already has the table 'Rates'", {"table": {"name": "Rates"}})
        fill(tmp_path, made, {"table": {"name": "Lines"}})

    def test_a_table_over_a_template_filter_is_refused(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            book.add_worksheet("Detail").autofilter("A1:C4")
        self.refused(tmp_path, made, "filter dropdowns on A1:C4", {"table": {}})
        assert openpyxl.load_workbook(fill(tmp_path, made))["Detail"].auto_filter.ref == "A1:C4"

    @pytest.mark.parametrize(
        ("extra", "named"),
        [
            ("textbox", "a shape or text box"),
            ("button", "a form control"),
            ("sparkline", "newer features kept in an extension"),
            ("data_bar", "newer features kept in an extension"),
            ("header_picture", "a picture in the header or footer"),
            ("background", "a background picture"),
            ("ignored_errors", "error warnings"),
            ("spill", "a dynamic array"),
        ],
    )
    def test_what_a_rewrite_loses_is_refused_by_name_on_a_filled_tab_only(self, tmp_path: Path, extra: str, named: str) -> None:
        made = partner_template(tmp_path / "t.xlsx", extra=extra)
        self.refused(tmp_path, made, f"cannot fill template tab 'Detail'.*{named}")
        fill(tmp_path, made, {"template_tab": "replace", "clear": None}, overwrite=True)

    def test_a_picture_that_cannot_be_read_again_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        monkeypatch.setattr("openpyxl.reader.drawings.PILImage", None)
        self.refused(tmp_path, made, r"1 picture\(s\) that cannot be read again")

    def test_a_pivot_reading_other_cells_of_the_tab_is_refused(self, tmp_path: Path) -> None:
        out = tmp_path / "out.xlsx"
        rows = pl.DataFrame({"Date": [date(2026, 4, 2)], "Region": ["North"], "Product": ["Widget"], "Amount": [1234.56]})
        config = {"path": str(out), "template": str(PIVOT_TEMPLATE), "pivots": {"refresh_on_open": True}}
        entry = {"port": "rows", "sheet": "Data", "template_tab": "fill", "clear": ["A1:D"]}
        with pytest.raises(ConfigError, match="reads A1:D21 of tab 'Data'.*start at A3"):
            run_tool(WriteExcel(), Ports({"rows": rows}), {**config, "sheets": [{**entry, "at": "A3"}]})
        run_tool(WriteExcel(), Ports({"rows": rows}), {**config, "sheets": [entry]})
        assert openpyxl.load_workbook(out)["Pivot"]._pivots[0].cache.cacheSource.worksheetSource.ref == "A1:D2"


def refs_config(made: Path, cell: str, value: str = "[amount] / [prior]", **extra: Any) -> dict[str, Any]:
    rule = {"column": "share", "value": value, "refs": [{"name": "prior", "template_cell": cell}]}
    return {"template": str(made), "sheets": [{"port": "rows", "sheet": "Shares", "formulas": [rule]}], **extra}


SHARES = pl.DataFrame({"amount": [100.0, 250.0], "share": [0.2, 0.5]})


def write_shares(tmp_path: Path, config: dict[str, Any], rows: pl.DataFrame = SHARES) -> Path:
    out = tmp_path / "out.xlsx"
    run_tool(WriteExcel(), Ports({"rows": rows}), {"path": str(out), **config})
    return out


class TestTemplateCellRefs:
    def test_the_formula_reads_the_template_cell_and_is_checked_against_its_saved_figure(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        tab = openpyxl.load_workbook(write_shares(tmp_path, refs_config(made, "'Ledger'!L2")))["Shares"]
        assert (tab["B2"].value, tab["B3"].value) == ("=A2/'Ledger'!$L$2", "=A3/'Ledger'!$L$2")
        with pytest.raises(DataError, match="share"):
            write_shares(tmp_path, refs_config(made, "Ledger!L2", overwrite=True), SHARES.with_columns(share=pl.lit(0.3)))

    @pytest.mark.parametrize(
        ("cell", "message"),
        [("'Ledger'!L6", "holds the formula"), ("'Ledger'!L4", "holds the formula"), ("'Ledger'!L5", "'n/a', not a figure"), ("'Ledger'!L9", "no saved figure")],
        ids=["formula", "error", "text", "empty"],
    )
    def test_a_cell_without_a_plain_saved_figure_is_refused(self, tmp_path: Path, cell: str, message: str) -> None:
        with pytest.raises((ConfigError, DataError), match=message):
            write_shares(tmp_path, refs_config(partner_template(tmp_path / "t.xlsx"), cell))
        assert not (tmp_path / "out.xlsx").exists()

    def test_a_saved_error_or_blank_is_refused_even_when_values_only_freezes_the_formula(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            ledger = book.add_worksheet("Ledger")
            ledger.write_formula("L4", "=NA()", None, "#N/A")
        with pytest.raises(DataError, match="the error #N/A"):
            write_shares(tmp_path, refs_config(made, "'Ledger'!L4", template_values_only=True, template_formula_errors="keep"))

    def test_a_formula_cell_is_read_when_values_only_freezes_it_on_a_kept_tab(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            book.add_worksheet("Ledger").write_formula("L3", "=500*2", None, 1000)
        out = write_shares(tmp_path, refs_config(made, "'Ledger'!L3", "[amount] / [prior] * 2", template_values_only=True), SHARES.with_columns(share=pl.Series([0.2, 0.5])))
        book = openpyxl.load_workbook(out)
        assert (book["Ledger"]["L3"].value, book["Shares"]["B2"].value) == (1000, "=A2/'Ledger'!$L$3*2")

    def test_a_formula_cell_on_a_filled_tab_is_refused_saying_values_only_leaves_it_a_formula(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        rows = pl.DataFrame({"amount": [100.0], "share": [250.0]})
        detail = {"port": "detail", "sheet": "Detail", "template_tab": "fill", "clear": ["A2:H"]}
        said = "a formula on a filled tab stays a formula even with 'template_values_only'"
        for values_only in (True, False):
            config = refs_config(made, "'Detail'!J2", template_values_only=values_only)
            config["sheets"].append(detail)
            with pytest.raises(ConfigError, match="holds the formula =I2\\*2") as refused:
                run_tool(WriteExcel(), Ports({"rows": rows, "detail": ROWS}), {"path": str(tmp_path / "x.xlsx"), **config})
            assert (said in str(refused.value)) is values_only

    def test_a_cell_on_a_filled_tab_outside_what_it_writes_is_read_and_inside_is_refused(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        rows = pl.DataFrame({"amount": [100.0], "share": [500.0]})
        detail = {"port": "detail", "sheet": "Detail", "template_tab": "fill", "clear": ["A2:H"]}
        config = refs_config(made, "'Detail'!I2", "[amount] / [prior]")
        config["sheets"].append(detail)
        out = tmp_path / "out.xlsx"
        run_tool(WriteExcel(), Ports({"rows": rows, "detail": ROWS}), {"path": str(out), **config})
        assert openpyxl.load_workbook(out)["Shares"]["B2"].value == "=A2/'Detail'!$I$2"
        for cell, inside in (("'Detail'!B2", "the table from port 'detail'"), ("'Detail'!H3", "the 'clear' range 'A2:H'")):
            config = refs_config(made, cell)
            config["sheets"].append(detail)
            with pytest.raises(ConfigError, match=f"inside {inside}"):
                run_tool(WriteExcel(), Ports({"rows": rows, "detail": ROWS}), {"path": str(tmp_path / "x.xlsx"), **config})

    @pytest.mark.parametrize(
        ("cell", "extra", "message"),
        [
            ("'Ledger'!L2", {"sheets": [{"port": "rows", "sheet": "Ledger", "formulas": [{"column": "share", "value": "[amount] / [prior]", "refs": [{"name": "prior", "template_cell": "'Ledger'!L2"}]}]}]}, "which this step replaces"),
            ("'Ledger'!L2", {"keep_template_tabs": ["Detail"]}, "'keep_template_tabs' leaves out"),
            ("'Summary'!L2", {}, "has no tab 'Summary'"),
            ("'Ledger'!L2", {"template": None}, "with no 'template'"),
            ("Ledger L2", {}, "write the tab and the cell"),
            ("'Ledger'!l2", {}, "write the tab and the cell"),
        ],
        ids=["replaced", "left_out", "no_such_tab", "no_template", "no_bang", "lower_case"],
    )
    def test_a_cell_the_step_cannot_read_is_refused_at_load(self, tmp_path: Path, cell: str, extra: dict[str, Any], message: str) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        with pytest.raises(ConfigError, match=message):
            check(tmp_path, {**refs_config(made, cell), **extra})

    def test_a_tab_the_rows_name_and_replace_is_refused_per_workbook(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        rows = SHARES.with_columns(tab=pl.Series(["Ledger", "Other"]))
        config = refs_config(made, "'Ledger'!L2", overwrite=True)
        config["sheets"][0].update({"sheet": "*", "sheet_name_from": "tab"})
        with pytest.raises(ConfigError, match="tab 'Ledger' is replaced or left out"):
            write_shares(tmp_path, config, rows)

    def test_a_template_cell_with_a_port_or_where_is_refused(self, tmp_path: Path) -> None:
        made = partner_template(tmp_path / "t.xlsx")
        config = refs_config(made, "'Ledger'!L2")
        config["sheets"][0]["formulas"][0]["refs"][0]["where"] = {"amount": 1}
        with pytest.raises(ConfigError, match="'template_cell' and 'where'"):
            check(tmp_path, config)

    def test_a_ref_with_neither_where_nor_template_cell_is_refused(self, tmp_path: Path) -> None:
        config = {"template": None, "sheets": [{"port": "rows", "sheet": "S", "formulas": [{"column": "share", "value": "[x]", "refs": [{"name": "x", "port": "rows", "column": "amount"}]}]}]}
        with pytest.raises(ConfigError, match="without a 'where' or a 'template_cell'"):
            check(tmp_path, config)


def errors_template(path: Path) -> Path:
    with xlsxwriter.Workbook(str(path)) as book:
        cover = book.add_worksheet("Cover")
        cover.write_formula("A1", "=SUM(1,2)", None, 3)
        cover.write_formula("A2", "=NA()", None, "#N/A")
        rates = book.add_worksheet("Rates")
        rates.write_formula("B2", "=1/0", None, "#DIV/0!")
        rates.write_formula("B3", "=1/0", None, "#DIV/0!")
    return path


class TestTemplateFormulaErrors:
    def write(self, tmp_path: Path, made: Path, **extra: Any) -> tuple[Any, Ports]:
        out = tmp_path / "out.xlsx"
        result = run_tool(
            WriteExcel(), Ports({"rows": ROWS}), {"path": str(out), "template": str(made), "template_values_only": True, "sheets": [{"port": "rows", "sheet": "Figures"}], **extra}
        )
        return openpyxl.load_workbook(out), result

    def test_keep_writes_each_saved_error_as_an_error_value_and_says_how_many_where(self, tmp_path: Path) -> None:
        book, result = self.write(tmp_path, errors_template(tmp_path / "t.xlsx"), template_formula_errors="keep")
        assert [(cell.value, cell.data_type) for cell in (book["Cover"]["A1"], book["Cover"]["A2"], book["Rates"]["B2"])] == [(3, "n"), ("#N/A", "e"), ("#DIV/0!", "e")]
        assert result.notes == ("write_excel kept 3 formula result(s) the template saved as an error, such as #N/A, as error values: 1 on tab 'Cover', 2 on tab 'Rates'",)

    def test_blank_leaves_each_such_cell_empty_and_says_how_many_where(self, tmp_path: Path) -> None:
        book, result = self.write(tmp_path, errors_template(tmp_path / "t.xlsx"), template_formula_errors="blank")
        assert (book["Cover"]["A1"].value, book["Cover"]["A2"].value, book["Rates"]["B3"].value) == (3, None, None)
        assert result.notes == ("write_excel left 3 formula cell(s) empty where the template saved an error, such as #N/A: 1 on tab 'Cover', 2 on tab 'Rates'",)

    def test_an_error_newer_than_the_list_a_reader_knows_is_still_written_as_an_error(self, tmp_path: Path) -> None:
        made = tmp_path / "t.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            book.add_worksheet("Cover").write_formula("A1", "=1+1", None, "#SPILL!")
        patched = tmp_path / "patched.xlsx"
        with zipfile.ZipFile(made) as source, zipfile.ZipFile(patched, "w") as out:
            for item in source.infolist():
                data = source.read(item.filename)
                out.writestr(item, data.replace(b'<c r="A1" t="str">', b'<c r="A1" t="e">') if item.filename.endswith("sheet1.xml") else data)
        book, _ = self.write(tmp_path, patched, template_formula_errors="keep")
        assert (book["Cover"]["A1"].value, book["Cover"]["A1"].data_type) == ("#SPILL!", "e")

    def test_refuse_is_the_default_and_no_note_without_errors(self, tmp_path: Path) -> None:
        made = errors_template(tmp_path / "t.xlsx")
        with pytest.raises(DataError, match="the error #N/A.*template_formula_errors"):
            self.write(tmp_path, made)
        quiet = tmp_path / "quiet.xlsx"
        with xlsxwriter.Workbook(str(quiet)) as book:
            book.add_worksheet("Cover").write_formula("A1", "=SUM(1,2)", None, 3)
        _, result = self.write(tmp_path, quiet, template_formula_errors="keep", overwrite=True)
        assert result.notes == ()

    @pytest.mark.parametrize("handling", ["keep", "blank"])
    def test_a_formula_with_no_saved_result_is_refused_under_every_setting(self, tmp_path: Path, handling: str) -> None:
        made = tmp_path / "t.xlsx"
        with xlsxwriter.Workbook(str(made)) as book:
            book.add_worksheet("Cover").write_formula("A1", "=1+1", None, "")
        with pytest.raises(DataError, match="no saved result"):
            self.write(tmp_path, made, template_formula_errors=handling)

    def test_it_needs_values_only(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="without 'template_values_only'"):
            check(tmp_path, {"template": str(errors_template(tmp_path / "t.xlsx")), "template_formula_errors": "keep", "sheets": [{"port": "rows", "sheet": "Figures"}]})

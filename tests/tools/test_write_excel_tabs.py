"""write_excel: title rows, notes tabs, a tab put first, one tab per value, several tabs per file.

The rules pinned here, each with its mirror:

- 'title' rows sit above the headings, which move down by as many rows; everything placed against
  the headings (tables, filters, row styles) moves with them. Without a title nothing moves.
- 'kind: notes' writes one styled paragraph per row from 'text' and 'style', and takes no table
  setting. An unknown style is refused, naming the rows.
- 'first: true' puts a tab before every other, template tabs included; only one entry may say it.
- 'sheet_name_from' writes one tab per value, in the order the values first appear, without the
  column. A value that cannot name a tab, two names that differ only in capitals, and a blank are
  refused before anything is written.
- 'file_name_from' with several sheet entries gives each workbook every tab, each with that value's
  rows. A tab with no rows for a value follows 'allow_empty' and 'omit_when_empty'.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools import write_excel as write_excel_module
from dantron_etl.tools._workbook_layout import stored_width
from dantron_etl.tools.write_excel import WriteExcel


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def refusal(error: type[Exception], frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> str:
    with pytest.raises(error) as caught:
        write(frames, config)
    return str(caught.value)


def book(path: Path) -> Any:
    return openpyxl.load_workbook(path)


def values(tab: Any) -> list[list[Any]]:
    return [[cell.value for cell in row] for row in tab.iter_rows()]


LINES = pl.DataFrame({"account": ["4000", "4100", "Total"], "amount": [100.0, 50.25, 150.25], "is_total": [False, False, True]})
TITLE = [{"text": "Monthly journal 2026-11", "style": "h1"}, {"text": "Figures from the pipeline.", "style": "note"}]


class TestTitleRows:
    def test_title_rows_sit_above_the_headings_which_move_down(self, tmp_path: Path) -> None:
        write({"p": LINES}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "Journal", "title": TITLE}]})
        tab = book(tmp_path / "a.xlsx")["Journal"]
        assert values(tab) == [
            ["Monthly journal 2026-11", None, None],
            ["Figures from the pipeline.", None, None],
            ["account", "amount", "is_total"],
            ["4000", 100.0, False],
            ["4100", 50.25, False],
            ["Total", 150.25, True],
        ]
        assert tab["A1"].font.b and tab["A1"].font.sz == 14
        assert tab["A2"].font.i and not tab["A2"].font.b

    def test_an_empty_title_text_is_a_blank_row(self, tmp_path: Path) -> None:
        title = [{"text": "Statement"}, {"text": ""}]
        write({"p": LINES}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "S", "title": title}]})
        tab = book(tmp_path / "a.xlsx")["S"]
        assert tab["A2"].value is None and tab["A3"].value == "account"

    def test_everything_placed_against_the_headings_moves_with_them(self, tmp_path: Path) -> None:
        entry = {"port": "p", "sheet": "J", "table": {}, "row_styles": [{"when": "is_total", "bold": True}], "header": {"fill": "#DDEBF7"}}
        write({"p": LINES}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{**entry, "title": TITLE}]})
        write({"p": LINES}, {"path": str(tmp_path / "b.xlsx"), "sheets": [entry]})
        titled, plain = book(tmp_path / "a.xlsx")["J"], book(tmp_path / "b.xlsx")["J"]
        assert titled.tables["J"].ref == "A3:B6" and plain.tables["J"].ref == "A1:B4"
        assert [titled.cell(row=row, column=1).font.b for row in (4, 5, 6)] == [False, False, True]
        assert [plain.cell(row=row, column=1).font.b for row in (2, 3, 4)] == [False, False, True]
        assert titled["A3"].fill.fgColor.rgb == "FFDDEBF7" and titled["A1"].fill.fill_type is None

    def test_an_autofilter_starts_at_the_headings(self, tmp_path: Path) -> None:
        write({"p": LINES}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "J", "title": TITLE, "autofilter": True}]})
        assert book(tmp_path / "a.xlsx")["J"].auto_filter.ref == "A3:C6"

    def test_a_title_starting_with_an_equals_sign_stays_text(self, tmp_path: Path) -> None:
        write({"p": LINES}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "J", "title": [{"text": "=1+1"}]}]})
        cell = book(tmp_path / "a.xlsx")["J"]["A1"]
        assert cell.value == "=1+1" and cell.data_type == "s"

    def test_the_row_limit_counts_the_title_rows(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(write_excel_module, "MAX_DATA_ROWS", 3)
        write({"p": LINES}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "J"}]})
        assert "holds 1 row(s)" in refusal(
            DataError, {"p": LINES}, {"path": str(tmp_path / "b.xlsx"), "sheets": [{"port": "p", "sheet": "J", "title": TITLE}]}
        )


NOTES = pl.DataFrame({"text": ["About this pack", "It holds the month's payments.", None, "Check the totals."], "style": ["h1", None, None, "warn"]})


class TestNotesTab:
    def test_one_styled_paragraph_per_row_in_a_wide_wrapped_column(self, tmp_path: Path) -> None:
        write({"n": NOTES}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "n", "sheet": "READ ME", "kind": "notes"}]})
        tab = book(tmp_path / "a.xlsx")["READ ME"]
        assert values(tab) == [["About this pack"], ["It holds the month's payments."], [None], ["Check the totals."]]
        assert tab["A1"].font.b and tab["A1"].font.sz == 14
        assert not tab["A2"].font.b and tab["A2"].alignment.wrap_text
        assert tab["A4"].font.b and tab["A4"].font.color.rgb == "FF9C0006"
        assert tab.column_dimensions["A"].width == stored_width(100)

    def test_a_notes_port_with_text_only_is_all_body(self, tmp_path: Path) -> None:
        write({"n": NOTES.select("text")}, {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "n", "sheet": "N", "kind": "notes"}]})
        assert not book(tmp_path / "a.xlsx")["N"]["A1"].font.b

    @pytest.mark.parametrize(
        ("frame", "error", "says"),
        [
            pytest.param(NOTES.rename({"text": "words"}), ConfigError, "needs a column 'text'", id="no_text_column"),
            pytest.param(NOTES.with_columns(pl.lit(1).alias("text")), ConfigError, "to hold text", id="text_not_text"),
            pytest.param(NOTES.with_columns(pl.lit("x").alias("extra")), ConfigError, "'extra'", id="another_column"),
            pytest.param(NOTES.with_columns(pl.lit("title").alias("style")), DataError, "'title'", id="an_unknown_style"),
        ],
    )
    def test_a_port_a_notes_tab_cannot_show_is_refused(self, tmp_path: Path, frame: pl.DataFrame, error: type[Exception], says: str) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "n", "sheet": "N", "kind": "notes"}]}
        assert says in refusal(error, {"n": frame}, config)
        assert not (tmp_path / "a.xlsx").exists()

    @pytest.mark.parametrize("setting", [{"formats": [{"type": "String", "format": "@"}]}, {"table": {}}, {"title": TITLE}, {"header": {"bold": True}}])
    def test_a_table_setting_on_a_notes_tab_is_refused(self, tmp_path: Path, setting: dict[str, Any]) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "n", "sheet": "N", "kind": "notes", **setting}]}
        assert "notes tab" in refusal(ConfigError, {"n": NOTES}, config)

    def test_an_empty_notes_port_follows_allow_empty(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "n", "sheet": "N", "kind": "notes"}]}
        refusal(DataError, {"n": NOTES.head(0)}, config)
        config["sheets"][0]["allow_empty"] = True
        write({"n": NOTES.head(0)}, config)
        assert book(tmp_path / "a.xlsx").sheetnames == ["N"] and values(book(tmp_path / "a.xlsx")["N"]) in ([], [[None]])


class TestATabPutFirst:
    def test_first_puts_the_tab_before_every_other_template_tabs_included(self, tmp_path: Path) -> None:
        template = tmp_path / "template.xlsx"
        start = openpyxl.Workbook()
        start.active.title = "Summary"
        start.save(template)
        config = {
            "path": str(tmp_path / "a.xlsx"),
            "template": str(template),
            "sheets": [{"port": "p", "sheet": "Lines"}, {"port": "n", "sheet": "READ ME", "kind": "notes", "first": True}],
        }
        write({"p": LINES, "n": NOTES}, config)
        assert book(tmp_path / "a.xlsx").sheetnames == ["READ ME", "Summary", "Lines"]

    def test_without_first_tabs_follow_the_template_in_the_order_written(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "Lines"}, {"port": "n", "sheet": "READ ME", "kind": "notes"}]}
        write({"p": LINES, "n": NOTES}, config)
        assert book(tmp_path / "a.xlsx").sheetnames == ["Lines", "READ ME"]

    def test_two_tabs_first_are_refused(self, tmp_path: Path) -> None:
        config = {"path": str(tmp_path / "a.xlsx"), "sheets": [{"port": "p", "sheet": "A", "first": True}, {"port": "q", "sheet": "B", "first": True}]}
        assert "only one can be first" in refusal(ConfigError, {"p": LINES, "q": LINES}, config)


UNMATCHED = pl.DataFrame({"partner": ["Partner B", "Partner A", "Partner B"], "amount": [10.0, 20.0, 30.0]})


class TestOneTabPerValue:
    def config(self, path: Path, **entry: Any) -> dict[str, Any]:
        return {"path": str(path), "sheets": [{"port": "p", "sheet": "Unmatched *", "sheet_name_from": "partner", **entry}]}

    def test_one_tab_per_value_in_the_order_values_first_appear_without_the_column(self, tmp_path: Path) -> None:
        write({"p": UNMATCHED}, self.config(tmp_path / "a.xlsx", formats=[{"column": "amount", "format": "#,##0.00"}]))
        workbook = book(tmp_path / "a.xlsx")
        assert workbook.sheetnames == ["Unmatched Partner B", "Unmatched Partner A"]
        assert values(workbook["Unmatched Partner B"]) == [["amount"], [10.0], [30.0]]
        assert values(workbook["Unmatched Partner A"]) == [["amount"], [20.0]]
        assert workbook["Unmatched Partner A"]["A2"].number_format == "#,##0.00"

    def test_each_tab_gets_a_table_named_after_it(self, tmp_path: Path) -> None:
        write({"p": UNMATCHED}, self.config(tmp_path / "a.xlsx", table={}))
        workbook = book(tmp_path / "a.xlsx")
        assert set(workbook["Unmatched Partner B"].tables) == {"Unmatched_Partner_B"}
        assert set(workbook["Unmatched Partner A"].tables) == {"Unmatched_Partner_A"}

    @pytest.mark.parametrize(
        ("frame", "says"),
        [
            pytest.param(UNMATCHED.with_columns(pl.lit("A/B").alias("partner")), "the character /", id="a_value_with_a_slash"),
            pytest.param(UNMATCHED.with_columns(pl.lit("x" * 30).alias("partner")), "at most 31 characters", id="a_name_too_long_once_filled"),
            pytest.param(UNMATCHED.with_columns(pl.Series("partner", ["Partner A", "partner a", "Partner A"])), "ignoring capitals", id="names_differing_in_capitals"),
            pytest.param(UNMATCHED.with_columns(pl.Series("partner", ["Partner A", None, " "])), "a tab needs a name", id="a_blank_value"),
        ],
    )
    def test_a_value_that_cannot_name_a_tab_is_refused_before_anything_is_written(self, tmp_path: Path, frame: pl.DataFrame, says: str) -> None:
        assert says in refusal(DataError, {"p": frame}, self.config(tmp_path / "a.xlsx"))
        assert not (tmp_path / "a.xlsx").exists()

    def test_a_filled_name_clashing_with_another_tab_is_refused(self, tmp_path: Path) -> None:
        config = {
            "path": str(tmp_path / "a.xlsx"),
            "sheets": [{"port": "q", "sheet": "Summary"}, {"port": "p", "sheet": "*", "sheet_name_from": "partner"}],
        }
        frame = UNMATCHED.with_columns(pl.lit("SUMMARY").alias("partner"))
        assert "ignoring capitals" in refusal(DataError, {"p": frame, "q": LINES}, config)

    @pytest.mark.parametrize(
        ("entry", "says"),
        [
            pytest.param({"sheet": "Unmatched"}, "one '*'", id="no_star_in_the_tab_name"),
            pytest.param({"sheet": "* and *"}, "one '*'", id="two_stars_in_the_tab_name"),
            pytest.param({"table": {"name": "Unmatched"}}, "table 'name'", id="a_table_name_for_many_tabs"),
        ],
    )
    def test_settings_that_cannot_name_each_tab_are_refused(self, tmp_path: Path, entry: dict[str, Any], says: str) -> None:
        assert says in refusal(ConfigError, {"p": UNMATCHED}, self.config(tmp_path / "a.xlsx", **entry))

    @pytest.mark.parametrize(
        ("frame", "says"),
        [
            pytest.param(UNMATCHED.drop("partner"), "'sheet_name_from'", id="the_column_is_missing"),
            pytest.param(UNMATCHED.with_columns(pl.lit(1).alias("partner")), "a tab name is text", id="the_column_is_not_text"),
        ],
    )
    def test_a_column_that_cannot_name_tabs_is_refused_whatever_the_rows(self, tmp_path: Path, frame: pl.DataFrame, says: str) -> None:
        for rows in (frame, frame.head(0)):
            assert says in refusal(ConfigError, {"p": rows}, self.config(tmp_path / "a.xlsx", allow_empty=True))

    def test_an_empty_port_is_refused_unless_allowed_and_then_writes_no_tab(self, tmp_path: Path) -> None:
        assert "allow_empty" in refusal(DataError, {"p": UNMATCHED.head(0), "q": LINES}, {
            "path": str(tmp_path / "a.xlsx"),
            "sheets": [{"port": "q", "sheet": "Lines"}, {"port": "p", "sheet": "U *", "sheet_name_from": "partner"}],
        })
        config = {
            "path": str(tmp_path / "a.xlsx"),
            "sheets": [{"port": "q", "sheet": "Lines"}, {"port": "p", "sheet": "U *", "sheet_name_from": "partner", "allow_empty": True}],
        }
        write({"p": UNMATCHED.head(0), "q": LINES}, config)
        assert book(tmp_path / "a.xlsx").sheetnames == ["Lines"]


SALES = pl.DataFrame({"region": ["North", "South", "North"], "amount": [1.0, 2.0, 3.0]})
COSTS = pl.DataFrame({"region": ["North", "East"], "cost": [5.0, 7.0]})


class TestSeveralTabsPerFile:
    def config(self, path: Path, **costs: Any) -> dict[str, Any]:
        return {
            "path": str(path / "pack_*.xlsx"),
            "file_name_from": "region",
            "sheets": [{"port": "sales", "sheet": "Sales", "allow_empty": True}, {"port": "costs", "sheet": "Costs", **costs}],
        }

    def test_each_workbook_gets_every_tab_with_that_values_rows(self, tmp_path: Path) -> None:
        write({"sales": SALES, "costs": COSTS}, self.config(tmp_path, allow_empty=True))
        assert sorted(path.name for path in tmp_path.glob("*.xlsx")) == ["pack_East.xlsx", "pack_North.xlsx", "pack_South.xlsx"]
        north = book(tmp_path / "pack_North.xlsx")
        assert north.sheetnames == ["Sales", "Costs"]
        assert values(north["Sales"]) == [["amount"], [1.0], [3.0]]
        assert values(north["Costs"]) == [["cost"], [5.0]]
        assert values(book(tmp_path / "pack_South.xlsx")["Costs"]) == [["cost"]], "no costs for South: headings only"
        assert values(book(tmp_path / "pack_East.xlsx")["Sales"]) == [["amount"]]

    def test_a_tab_with_no_rows_for_a_value_is_refused_unless_allowed(self, tmp_path: Path) -> None:
        message = refusal(DataError, {"sales": SALES, "costs": COSTS}, self.config(tmp_path))
        assert "'Costs'" in message and "pack_South.xlsx" in message
        assert list(tmp_path.glob("*.xlsx")) == []

    def test_omit_when_empty_leaves_that_tab_out_of_that_workbook_only(self, tmp_path: Path) -> None:
        write({"sales": SALES, "costs": COSTS}, self.config(tmp_path, omit_when_empty=True))
        assert book(tmp_path / "pack_South.xlsx").sheetnames == ["Sales"]
        assert book(tmp_path / "pack_North.xlsx").sheetnames == ["Sales", "Costs"]

    def test_values_differing_only_in_capitals_across_ports_are_refused(self, tmp_path: Path) -> None:
        costs = COSTS.with_columns(pl.Series("region", ["north", "East"]))
        assert "differ only in capitals" in refusal(DataError, {"sales": SALES, "costs": costs}, self.config(tmp_path, allow_empty=True))

    def test_one_tab_per_value_inside_one_file_per_value(self, tmp_path: Path) -> None:
        rows = pl.DataFrame({"region": ["North", "North", "South"], "partner": ["A", "B", "A"], "amount": [1.0, 2.0, 3.0]})
        config = {"path": str(tmp_path / "r_*.xlsx"), "file_name_from": "region", "sheets": [{"port": "p", "sheet": "P *", "sheet_name_from": "partner"}]}
        write({"p": rows}, config)
        assert book(tmp_path / "r_North.xlsx").sheetnames == ["P A", "P B"]
        assert book(tmp_path / "r_South.xlsx").sheetnames == ["P A"]
        assert values(book(tmp_path / "r_North.xlsx")["P B"]) == [["amount"], [2.0]]

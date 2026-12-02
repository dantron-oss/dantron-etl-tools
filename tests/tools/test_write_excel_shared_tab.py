"""write_excel: one tab name from different ports in different workbooks.

The rules pinned here, each with its mirror:

- Two sheet entries may name one tab when both set 'omit_when_empty: true'. Each workbook gets the tab
  from whichever entry has rows there, with that entry's own settings (freeze, widths, table and so
  on). The tab takes the first entry's place among the tabs, whichever entry it comes from.
- A workbook where neither has rows gets no tab of that name, and a template tab of that name is
  removed. A workbook where both have rows is refused before any workbook is written, naming the
  file and both ports.
- A tab named twice without 'omit_when_empty' on both is refused at load as before, ignoring
  capitals. 'sheet_name_from', 'sheet_name_from_port' and 'template_tab' on a shared tab are refused,
  and so is 'first' on only one of the entries; 'first' on both puts the tab first.
- The two entries' tables may share a name, since only one is written in a workbook.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.config import apply_defaults, validate_against_template
from dantron_etl.tools.write_excel import WriteExcel

#: Lines of kind A come from port 'a', kind B's from port 'b'; kind C has neither.
A = pl.DataFrame({"kind": ["A", "A"], "account": ["4000", "1000"], "amount": [1234.56, 40.0]})
B = pl.DataFrame({"kind": ["B"], "partner": ["Partner A"], "region": ["North"], "amount": [7.5]})
SUMMARY = pl.DataFrame({"kind": ["A", "B", "C"], "total": [1274.56, 7.5, 0.0]})


def write(frames: dict[str, pl.DataFrame], config: dict[str, Any]) -> None:
    run_tool(WriteExcel(), Ports(frames), config)


def at_load(config: dict[str, Any]) -> None:
    tool = WriteExcel()
    validate_against_template(tool.config_template(), config)
    tool.validate_config(apply_defaults(tool.config_template(), config))


def shared(tmp_path: Path, a: dict[str, Any] | None = None, b: dict[str, Any] | None = None, **config: Any) -> dict[str, Any]:
    return {
        "path": str(tmp_path / "*.xlsx"),
        "file_name_from": "kind",
        "sheets": [
            {"port": "a", "sheet": "Lines", "omit_when_empty": True, "freeze": "A2", "widths": [{"column": "amount", "width": 20}], **(a or {})},
            {"port": "summary", "sheet": "Summary"},
            {"port": "b", "sheet": "Lines", "omit_when_empty": True, "freeze": "B2", "table": {}, **(b or {})},
        ],
        **config,
    }


def frames(a: pl.DataFrame = A, b: pl.DataFrame = B) -> dict[str, pl.DataFrame]:
    return {"a": a, "b": b, "summary": SUMMARY}


def headings(tab: Any) -> list[Any]:
    return [cell.value for cell in tab[1]]


class TestEachWorkbookTakesTheTabFromTheEntryWithRows:
    def test_each_kind_gets_its_own_ports_rows_and_settings_in_the_first_entrys_place(self, tmp_path: Path) -> None:
        write(frames(), shared(tmp_path))
        a, b, c = (openpyxl.load_workbook(tmp_path / f"{kind}.xlsx") for kind in "ABC")
        assert (a.sheetnames, b.sheetnames, c.sheetnames) == (["Lines", "Summary"], ["Lines", "Summary"], ["Summary"])
        assert headings(a["Lines"]) == ["account", "amount"]
        assert headings(b["Lines"]) == ["partner", "region", "amount"]
        assert (a["Lines"].freeze_panes, b["Lines"].freeze_panes) == ("A2", "B2")
        assert (list(a["Lines"].tables), list(b["Lines"].tables)) == ([], ["Lines"])
        assert a["Lines"].column_dimensions["B"].width > 20 and b["Lines"].column_dimensions["C"].width is not None
        assert b["Lines"].column_dimensions["C"].width < 20

    def test_without_file_name_from_the_one_workbook_takes_it_from_the_entry_with_rows(self, tmp_path: Path) -> None:
        config = {**shared(tmp_path), "path": str(tmp_path / "pack.xlsx")}
        del config["file_name_from"]
        write({"a": A.drop("kind").head(0), "b": B.drop("kind"), "summary": SUMMARY.drop("kind")}, config)
        book = openpyxl.load_workbook(tmp_path / "pack.xlsx")
        assert book.sheetnames == ["Lines", "Summary"]
        assert headings(book["Lines"]) == ["partner", "region", "amount"]

    def test_names_differing_only_in_capitals_are_one_tab_named_as_its_entry_says(self, tmp_path: Path) -> None:
        write(frames(), shared(tmp_path, b={"sheet": "LINES"}))
        assert openpyxl.load_workbook(tmp_path / "B.xlsx").sheetnames == ["LINES", "Summary"]
        assert openpyxl.load_workbook(tmp_path / "A.xlsx").sheetnames == ["Lines", "Summary"]

    def test_both_with_rows_in_one_workbook_is_refused_naming_the_file_and_both_ports_before_any_is_written(self, tmp_path: Path) -> None:
        both = B.vstack(pl.DataFrame({"kind": ["A"], "partner": ["Partner B"], "region": ["South"], "amount": [1.0]}))
        with pytest.raises(DataError) as caught:
            write(frames(b=both), shared(tmp_path))
        message = str(caught.value)
        assert "'A.xlsx'" in message and "port 'a'" in message and "port 'b'" in message
        assert list(tmp_path.iterdir()) == []

    def test_first_on_both_entries_puts_the_tab_first(self, tmp_path: Path) -> None:
        config = shared(tmp_path, a={"first": True}, b={"first": True})
        config["sheets"] = [config["sheets"][1], config["sheets"][0], config["sheets"][2]]
        write(frames(), config)
        assert openpyxl.load_workbook(tmp_path / "B.xlsx").sheetnames == ["Lines", "Summary"]

    def test_the_tab_keeps_the_first_entrys_place_when_the_second_entry_fills_it(self, tmp_path: Path) -> None:
        config = shared(tmp_path)
        config["sheets"] = [config["sheets"][1], config["sheets"][0], {"port": "c", "sheet": "Notes"}, config["sheets"][2]]
        write({**frames(), "c": SUMMARY}, config)
        assert openpyxl.load_workbook(tmp_path / "B.xlsx").sheetnames == ["Summary", "Lines", "Notes"]

    def test_a_template_tab_of_that_name_is_replaced_where_rows_are_and_removed_where_none_are(self, tmp_path: Path) -> None:
        template = openpyxl.Workbook()
        template.active.title = "Cover"
        template.create_sheet("Lines")["A1"] = "last month"
        (tmp_path / "t").mkdir()
        template.save(tmp_path / "t" / "template.xlsx")
        (tmp_path / "out").mkdir()
        config = shared(tmp_path / "out", template=str(tmp_path / "t" / "template.xlsx"), overwrite=True)
        write(frames(), config)
        a, c = openpyxl.load_workbook(tmp_path / "out" / "A.xlsx"), openpyxl.load_workbook(tmp_path / "out" / "C.xlsx")
        assert a.sheetnames == ["Cover", "Lines", "Summary"]
        assert a["Lines"]["A1"].value == "account"
        assert c.sheetnames == ["Cover", "Summary"]


class TestATabNamedTwiceIsRefusedOtherwise:
    @pytest.mark.parametrize(("a", "b"), [({"omit_when_empty": None}, {}), ({}, {"omit_when_empty": None}), ({"omit_when_empty": None}, {"omit_when_empty": None})])
    def test_without_omit_when_empty_on_both_it_is_refused_at_load(self, tmp_path: Path, a: dict[str, Any], b: dict[str, Any]) -> None:
        config = shared(tmp_path, a, b)
        for entry in config["sheets"]:
            if entry.get("omit_when_empty") is None:
                entry.pop("omit_when_empty", None)
        with pytest.raises(ConfigError, match="write the tab 'Lines' twice, from ports 'a' and 'b'") as caught:
            at_load(config)
        assert "omit_when_empty: true" in str(caught.value)

    def test_with_omit_when_empty_on_both_it_is_accepted(self, tmp_path: Path) -> None:
        at_load(shared(tmp_path))

    @pytest.mark.parametrize(
        ("setting", "value"),
        [("sheet_name_from", "region"), ("sheet_name_from_port", {"port": "summary", "column": "kind"}), ("template_tab", "fill")],
    )
    def test_a_tab_named_from_rows_or_filled_cannot_be_shared(self, tmp_path: Path, setting: str, value: Any) -> None:
        sheet = "Lines *" if setting.startswith("sheet_name") else "Lines"
        named = {"sheet": sheet, setting: value}
        config = shared(tmp_path, a=named if setting.startswith("sheet_name") else {}, b=named)
        with pytest.raises(ConfigError, match=f"'{setting}' on tab"):
            at_load(config)

    def test_first_on_only_one_entry_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="'first' on only some of the entries sharing tab 'Lines'"):
            at_load(shared(tmp_path, a={"first": True}))
        at_load(shared(tmp_path, a={"first": True}, b={"first": True}))

    def test_first_on_two_different_tabs_is_still_refused(self, tmp_path: Path) -> None:
        config = shared(tmp_path, a={"first": True}, b={"first": True})
        config["sheets"][1]["first"] = True
        with pytest.raises(ConfigError, match="only one can be first"):
            at_load(config)

    def test_their_tables_may_share_a_name_and_two_tabs_tables_may_not(self, tmp_path: Path) -> None:
        at_load(shared(tmp_path, a={"table": {}}))
        config = shared(tmp_path, a={"table": {"name": "Lines"}})
        config["sheets"][1]["table"] = {"name": "LINES"}
        with pytest.raises(ConfigError, match="two tables of one name"):
            at_load(config)

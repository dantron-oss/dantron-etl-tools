"""write_excel's 'sheet_name_from_port': a tab named from another port.

The rules pinned here, each with its mirror:

- The tab takes 'sheet' with its '*' replaced by the one name the port gives, whether its own port
  has rows or not; with no rows and allow_empty it is written with headings only, never left out.
- With file_name_from, a names port carrying that column gives each workbook its own name; one
  without it gives every workbook the same name.
- No name, two names, a null or blank name, a name a tab cannot take, or a workbook with no row in
  the names port, is refused before any file is written.
- One names port may name several tabs, and may also be a table's own port.
- 'sheet' needs one '*', and the setting cannot be combined with sheet_name_from.
"""

from pathlib import Path
from typing import Any

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.write_excel import WriteExcel

BILLED = pl.DataFrame({"platform": ["North", "South"], "amount": [12.5, 30.0]})
LABELS = pl.DataFrame({"month": ["Nov"]})


def entry(**extra: Any) -> dict[str, Any]:
    return {"port": "billed", "sheet": "Billed in *", "sheet_name_from_port": {"port": "labels", "column": "month"}, **extra}


def write(tmp_path: Path, frames: dict[str, pl.DataFrame], *sheets: dict[str, Any], **extra: Any) -> Path:
    path = tmp_path / "a.xlsx"
    run_tool(WriteExcel(), Ports(frames), {"path": str(path), "sheets": list(sheets) or [entry()], "overwrite": True, **extra})
    return path


def tabs(path: Path) -> dict[str, list[list[Any]]]:
    book = openpyxl.load_workbook(path)
    return {sheet.title: [[cell.value for cell in row] for row in sheet.iter_rows()] for sheet in book.worksheets}


class TestTheName:
    def test_rows_or_none_the_tab_is_named_and_with_none_it_has_headings_only(self, tmp_path: Path) -> None:
        assert tabs(write(tmp_path, {"billed": BILLED, "labels": LABELS})) == {
            "Billed in Nov": [["platform", "amount"], ["North", 12.5], ["South", 30.0]]
        }
        empty = write(tmp_path, {"billed": BILLED.head(0), "labels": LABELS}, entry(allow_empty=True))
        assert tabs(empty) == {"Billed in Nov": [["platform", "amount"]]}

    def test_with_no_rows_and_no_allow_empty_the_run_stops_as_for_any_tab(self, tmp_path: Path) -> None:
        with pytest.raises((ConfigError, DataError)):
            write(tmp_path, {"billed": BILLED.head(0), "labels": LABELS})

    def test_one_port_names_several_tabs_and_may_be_a_tables_own_port(self, tmp_path: Path) -> None:
        paid = entry(port="paid", sheet="Paid in *")
        cover = {"port": "labels", "sheet": "Cover"}
        frames = {"billed": BILLED, "paid": BILLED.head(1), "labels": LABELS}
        assert list(tabs(write(tmp_path, frames, entry(), paid, cover))) == ["Billed in Nov", "Paid in Nov", "Cover"]


class TestPerFile:
    def test_a_names_port_with_the_file_column_names_each_workbook_and_one_without_names_all_alike(self, tmp_path: Path) -> None:
        billed = BILLED.with_columns(pl.Series("partner", ["A", "B"]))
        config = {"path": str(tmp_path / "p_*.xlsx"), "file_name_from": "partner", "sheets": [entry(allow_empty=True)]}
        per_file = pl.DataFrame({"partner": ["A", "B"], "month": ["Nov", "Dec"]})
        run_tool(WriteExcel(), Ports({"billed": billed, "labels": per_file}), config)
        assert list(tabs(tmp_path / "p_A.xlsx")) == ["Billed in Nov"] and list(tabs(tmp_path / "p_B.xlsx")) == ["Billed in Dec"]
        run_tool(WriteExcel(), Ports({"billed": billed, "labels": LABELS}), {**config, "overwrite": True})
        assert list(tabs(tmp_path / "p_A.xlsx")) == list(tabs(tmp_path / "p_B.xlsx")) == ["Billed in Nov"]

    def test_a_workbook_with_no_name_row_is_refused_and_nothing_written(self, tmp_path: Path) -> None:
        billed = BILLED.with_columns(pl.Series("partner", ["A", "B"]))
        config = {"path": str(tmp_path / "p_*.xlsx"), "file_name_from": "partner", "sheets": [entry()]}
        with pytest.raises(DataError, match="no name"):
            run_tool(WriteExcel(), Ports({"billed": billed, "labels": pl.DataFrame({"partner": ["A"], "month": ["Nov"]})}), config)
        assert list(tmp_path.glob("*.xlsx")) == []


class TestRefusals:
    @pytest.mark.parametrize(
        ("labels", "says"),
        [
            pytest.param(LABELS.head(0), "no name", id="none"),
            pytest.param(pl.DataFrame({"month": ["Nov", "Dec"]}), "2 names", id="two"),
            pytest.param(pl.DataFrame({"month": ["Nov", None]}, schema={"month": pl.String}), "missing or blank", id="null"),
            pytest.param(pl.DataFrame({"month": ["  "]}), "missing or blank", id="blank"),
            pytest.param(pl.DataFrame({"month": ["Nov/Dec"]}), "may not contain", id="slash"),
        ],
    )
    def test_a_name_that_cannot_be_used_is_refused_before_any_file(self, tmp_path: Path, labels: pl.DataFrame, says: str) -> None:
        with pytest.raises(DataError, match=says):
            write(tmp_path, {"billed": BILLED, "labels": labels})
        assert not (tmp_path / "a.xlsx").exists()

    def test_the_same_name_twice_in_a_column_is_one_name(self, tmp_path: Path) -> None:
        assert list(tabs(write(tmp_path, {"billed": BILLED, "labels": pl.DataFrame({"month": ["Nov", "Nov"]})}))) == ["Billed in Nov"]

    def test_a_names_column_that_is_not_text_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="is text"):
            write(tmp_path, {"billed": BILLED, "labels": pl.DataFrame({"month": [11]})})

    @pytest.mark.parametrize(
        ("sheet", "says"),
        [
            pytest.param(entry(sheet="Billed"), "one '\\*'", id="no_star"),
            pytest.param(entry(sheet_name_from="platform"), "both", id="with_sheet_name_from"),
        ],
    )
    def test_a_setting_that_cannot_work_is_refused_at_load(self, tmp_path: Path, sheet: dict[str, Any], says: str) -> None:
        with pytest.raises(ConfigError, match=says):
            WriteExcel().validate_config({"path": str(tmp_path / "a.xlsx"), "sheets": [sheet], "overwrite": False, "template": None})


def test_each_port_is_declared_once_when_it_both_names_tabs_and_fills_one() -> None:
    config = {"sheets": [entry(), entry(port="paid", sheet="Paid in *"), {"port": "labels", "sheet": "Cover"}]}
    assert WriteExcel().input_ports_for(config) == ("billed", "paid", "labels")

"""Tests for get_api's column_names_at and column_name_key: records that are lists, named elsewhere in the answer.

Every request goes to a server on this computer. The rules pinned here, each with its mirror:

- With column_names_at, each record at records_at is a list of values, one row, its values in the
  names' order. The names are text (no key) or objects read by column_name_key.
- A row read from a list gives exactly the frame the same row as an object gives: types worked out
  the same way, a nested object as dotted columns, a list as JSON text, column_types by name, an
  exact Decimal from the digits written.
- Refused, naming the page (and request) and the row: a row with fewer values than names, and one
  with more; a record that is an object, not a list; rows that are an object, not a list.
- Refused, naming the page: names missing from an answer; names that are not a list, or empty; a
  name that is a number or null; a blank name; a name given twice (compared exactly, so 'Region'
  and 'region' are two names); a name object without the key; objects without column_name_key;
  text names with column_name_key.
- Every page and every request must give the same names: one that adds or drops a name is refused;
  the same names in another order are read by name.
- No rows with names present and allow_empty gives those columns; without allow_empty it is refused
  as any empty answer is; column_types missing a name, or naming a column the names do not have, is
  refused; a declared nested column under a name is accepted.
- Settings: column_names_at without records_at, column_name_key without column_names_at, and either
  with format: csv are refused. Left out, an answer whose records are lists is still refused.
- Landing keeps column_names_at and column_name_key in landing.json only when set, a replay gives
  the live frame, and a replay with other column settings is refused.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.get_api import GetApi

COLS = [{"name": "count", "base_type": "type/Integer"}, {"name": "region", "base_type": "type/Text"}]


def answer(rows: list[Any], cols: Any = None, **extra: Any) -> dict[str, Any]:
    """A query service's answer: the names under data.cols, the rows under data.rows."""
    return {"data": {"cols": COLS if cols is None else cols, "rows": rows}, "row_count": len(rows), "status": "completed", **extra}


def run(server: Any, target: str, inputs: Ports | None = None, **config: Any) -> pl.DataFrame:
    settings = {"url": server.url(target), "records_at": "data.rows", "column_names_at": "data.cols", "column_name_key": "name"}
    settings.update(config)
    settings = {key: value for key, value in settings.items() if value is not None}
    return run_tool(GetApi(), inputs or Ports({}), settings)["rows"]


def refused(server: Any, target: str, inputs: Ports | None = None, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        run(server, target, inputs, **config)
    return str(caught.value)


class TestReading:
    def test_each_list_is_a_row_in_the_names_order(self, api_server: Any) -> None:
        api_server.answer("/q", answer([[68, "North"], [12, "South"]]))
        frame = run(api_server, "/q")
        assert frame.columns == ["count", "region"]
        assert frame.schema == {"count": pl.Int64, "region": pl.String}
        assert frame.rows() == [(68, "North"), (12, "South")]

    def test_names_given_as_text_need_no_key(self, api_server: Any) -> None:
        api_server.answer("/q", answer([[68, "North"]], cols=["count", "region"]))
        frame = run(api_server, "/q", column_name_key=None)
        assert frame.rows() == [(68, "North")]

    def test_a_key_holding_dots_is_read_whole_for_both_paths(self, api_server: Any) -> None:
        api_server.answer("/q", {"result.cols": ["a"], "result.rows": [[1]]})
        frame = run(api_server, "/q", records_at="result.rows", column_names_at="result.cols", column_name_key=None)
        assert frame.rows() == [(1,)]

    def test_a_list_row_reads_exactly_as_the_same_object_record(self, api_server: Any) -> None:
        names = ["invoice", "amount", "rate", "tags", "note"]
        rows = [["INV-1", 1234.56, {"v": "1.3708"}, ["a", "b"], None], ["INV-2", 0.10, {"v": "1.3721"}, [], "late"]]
        api_server.answer("/lists", answer(rows, cols=names))
        api_server.answer("/objects", {"data": {"rows": [dict(zip(names, row)) for row in rows]}})
        types = [{"column": "amount", "type": "Decimal", "places": 2}, {"column": "rate.v", "type": "Decimal", "places": 4}]
        from_lists = run(api_server, "/lists", column_name_key=None, column_types=types)
        from_objects = run(api_server, "/objects", column_names_at=None, column_name_key=None, column_types=types)
        assert from_lists.equals(from_objects) and from_lists.schema == from_objects.schema
        assert from_lists.columns == ["invoice", "amount", "rate.v", "tags", "note"]
        assert from_lists["amount"].to_list() == [Decimal("1234.56"), Decimal("0.10")]
        assert from_lists["tags"].to_list() == ['["a", "b"]', "[]"]

    def test_undeclared_decimals_are_float64_as_in_object_records(self, api_server: Any) -> None:
        api_server.answer("/q", answer([[1.5, "North"], [2, "South"]]))
        assert run(api_server, "/q").schema["count"] == pl.Float64

    def test_without_column_names_at_lists_are_still_refused(self, api_server: Any) -> None:
        api_server.answer("/q", answer([[68, "North"]]))
        assert "each record must be an object" in refused(api_server, "/q", column_names_at=None, column_name_key=None)


class TestRefusedRows:
    @pytest.mark.parametrize("row", [[68], [68, "North", "extra"]])
    def test_a_row_whose_length_differs_from_the_names_is_refused(self, api_server: Any, row: list[Any]) -> None:
        api_server.answer("/q", answer([[1, "North"], row]))
        message = refused(api_server, "/q")
        assert f"found {len(row)} value(s) in row 2" in message
        assert "names 2 column(s) (count, region)" in message and "page 1" in message

    def test_a_record_that_is_an_object_is_refused(self, api_server: Any) -> None:
        api_server.answer("/q", answer([[1, "North"], {"count": 2, "region": "South"}]))
        message = refused(api_server, "/q")
        assert "found an object as row 2" in message and "records_at 'data.rows' on page 1" in message

    def test_rows_that_are_an_object_are_refused(self, api_server: Any) -> None:
        api_server.answer("/q", {"data": {"cols": COLS, "rows": {"count": 1, "region": "North"}}})
        assert "got an object at records_at 'data.rows'" in refused(api_server, "/q")

    def test_missing_rows_are_refused(self, api_server: Any) -> None:
        api_server.answer("/q", {"data": {"cols": COLS}})
        assert "found no 'data.rows' (records_at)" in refused(api_server, "/q")

    def test_a_bad_row_on_a_later_page_of_a_request_is_named(self, api_server: Any) -> None:
        api_server.answer("/q?w=a&page=1", answer([[1, "North"]]))
        api_server.answer("/q?w=a&page=2", answer([[2]]))
        plan = pl.DataFrame({"week": ["a"]})
        message = refused(
            api_server,
            "/q",
            Ports({"weeks": plan}),
            requests_from={"port": "weeks", "name_column": "week", "params": [{"name": "w", "column": "week"}]},
            request_column="week",
            paging={"page_param": "page"},
        )
        assert "row 1" in message and "page 2 of request 'a'" in message


class TestRefusedNames:
    def test_names_missing_from_an_answer_are_refused(self, api_server: Any) -> None:
        api_server.answer("/q", {"data": {"rows": [[1, "North"]]}})
        message = refused(api_server, "/q")
        assert "found no 'data.cols' (column_names_at) on page 1" in message and "it has: data" in message

    def test_names_missing_from_a_later_page_are_refused(self, api_server: Any) -> None:
        api_server.answer("/q?page=1", answer([[1, "North"]]))
        api_server.answer("/q?page=2", {"data": {"rows": []}})
        message = refused(api_server, "/q", paging={"page_param": "page"})
        assert "found no 'data.cols' (column_names_at) on page 2" in message

    @pytest.mark.parametrize(("cols", "said"), [({"name": "count"}, "got an object at column_names_at"), ("count", "got text at"), ([], "got an empty list at")])
    def test_names_that_are_not_a_list_of_names_are_refused(self, api_server: Any, cols: Any, said: str) -> None:
        api_server.answer("/q", answer([], cols=cols))
        assert said in refused(api_server, "/q", column_name_key=None)

    @pytest.mark.parametrize(("name", "said"), [(7, "got a whole number as the name of column 2"), (None, "got null as the name of column 2")])
    def test_a_name_that_is_not_text_is_refused(self, api_server: Any, name: Any, said: str) -> None:
        api_server.answer("/q", answer([[1, 2]], cols=[{"name": "count"}, {"name": name}]))
        assert said in refused(api_server, "/q")

    @pytest.mark.parametrize("name", ["", "  "])
    def test_a_blank_name_is_refused(self, api_server: Any, name: str) -> None:
        api_server.answer("/q", answer([[1, 2]], cols=["count", name]))
        assert "got a blank name for column 2" in refused(api_server, "/q", column_name_key=None)

    def test_a_name_given_twice_is_refused(self, api_server: Any) -> None:
        api_server.answer("/q", answer([[1, 2]], cols=["count", "count"]))
        assert "got column name 'count' twice" in refused(api_server, "/q", column_name_key=None)

    def test_names_differing_only_in_capitals_are_two_names(self, api_server: Any) -> None:
        # Compared exactly, as every other column name in a table is.
        api_server.answer("/q", answer([[1, 2]], cols=["Region", "region"]))
        assert run(api_server, "/q", column_name_key=None).columns == ["Region", "region"]

    def test_a_name_object_without_the_key_is_refused(self, api_server: Any) -> None:
        api_server.answer("/q", answer([[1, 2]], cols=[{"name": "count"}, {"display_name": "Region"}]))
        message = refused(api_server, "/q")
        assert "found no 'name' (column_name_key) in column 2" in message and "it has: display_name" in message

    def test_objects_without_column_name_key_are_refused(self, api_server: Any) -> None:
        api_server.answer("/q", answer([[1, "North"]]))
        message = refused(api_server, "/q", column_name_key=None)
        assert "got an object as column 1" in message and "column_name_key" in message

    def test_text_names_with_column_name_key_are_refused(self, api_server: Any) -> None:
        api_server.answer("/q", answer([[1, "North"]], cols=["count", "region"]))
        message = refused(api_server, "/q")
        assert "got text as column 1" in message and "leave column_name_key out" in message


class TestSameNamesEverywhere:
    def test_a_page_naming_other_columns_is_refused(self, api_server: Any) -> None:
        api_server.answer("/q?page=1", answer([[1, "North"]]))
        api_server.answer("/q?page=2", answer([[2, "South"]], cols=[{"name": "count"}, {"name": "area"}]))
        api_server.answer("/q?page=3", answer([], cols=[{"name": "count"}, {"name": "area"}]))
        message = refused(api_server, "/q", paging={"page_param": "page"})
        assert "column names (count, area) on page 2" in message and "page 1 (count, region)" in message

    def test_a_page_dropping_a_column_is_refused(self, api_server: Any) -> None:
        api_server.answer("/q?page=1", answer([[1, "North"]]))
        api_server.answer("/q?page=2", answer([], cols=[{"name": "count"}]))
        assert "on page 2 that differ" in refused(api_server, "/q", paging={"page_param": "page"})

    def test_the_same_names_in_another_order_are_read_by_name(self, api_server: Any) -> None:
        api_server.answer("/q?page=1", answer([[1, "North"]]))
        api_server.answer("/q?page=2", answer([["South", 2]], cols=list(reversed(COLS))))
        api_server.answer("/q?page=3", answer([]))
        frame = run(api_server, "/q", paging={"page_param": "page"})
        assert frame.columns == ["count", "region"] and frame.rows() == [(1, "North"), (2, "South")]

    def test_a_request_naming_other_columns_is_refused(self, api_server: Any) -> None:
        api_server.answer("/q?w=a", answer([[1, "North"]]))
        api_server.answer("/q?w=b", answer([[2, "South"]], cols=[{"name": "count"}, {"name": "area"}]))
        plan = {"port": "weeks", "name_column": "week", "params": [{"name": "w", "column": "week"}]}
        weeks = Ports({"weeks": pl.DataFrame({"week": ["a", "b"]})})
        message = refused(api_server, "/q", weeks, requests_from=plan, request_column="week")
        assert "page 1 of request 'b'" in message and "page 1 of request 'a' (count, region)" in message

    def test_requests_naming_the_same_columns_are_stacked(self, api_server: Any) -> None:
        api_server.answer("/q?w=a", answer([[1, "North"]]))
        api_server.answer("/q?w=b", answer([[2, "South"]]))
        plan = {"port": "weeks", "name_column": "week", "params": [{"name": "w", "column": "week"}]}
        weeks = Ports({"weeks": pl.DataFrame({"week": ["a", "b"]})})
        frame = run(api_server, "/q", weeks, requests_from=plan, request_column="week")
        assert frame.rows() == [(1, "North", "a"), (2, "South", "b")]


class TestNoRows:
    TYPES = [{"column": "count", "type": "Int64"}, {"column": "region", "type": "String"}]

    def test_no_rows_with_allow_empty_gives_the_named_columns(self, api_server: Any) -> None:
        api_server.answer("/q", answer([]))
        frame = run(api_server, "/q", allow_empty=True, column_types=self.TYPES)
        assert frame.height == 0 and frame.schema == {"count": pl.Int64, "region": pl.String}

    def test_no_rows_without_allow_empty_is_refused(self, api_server: Any) -> None:
        api_server.answer("/q", answer([]))
        assert "got no records" in refused(api_server, "/q")

    def test_a_name_column_types_does_not_list_is_refused(self, api_server: Any) -> None:
        api_server.answer("/q", answer([]))
        message = refused(api_server, "/q", allow_empty=True, column_types=self.TYPES[:1])
        assert "needs every column in column_types" in message and "not listed: region" in message

    def test_a_declared_column_the_names_do_not_have_is_refused(self, api_server: Any) -> None:
        api_server.answer("/q", answer([]))
        message = refused(api_server, "/q", allow_empty=True, column_types=[*self.TYPES, {"column": "amount", "type": "Float64"}])
        assert "column(s) amount that the column names do not have" in message

    def test_a_declared_nested_column_under_a_name_is_accepted(self, api_server: Any) -> None:
        api_server.answer("/q", answer([], cols=["rate"]))
        types = [{"column": "rate.v", "type": "Decimal", "places": 4}]
        frame = run(api_server, "/q", column_name_key=None, allow_empty=True, column_types=types)
        assert frame.columns == ["rate.v"] and frame.height == 0


class TestSettings:
    def test_column_names_at_without_records_at_is_refused(self, api_server: Any) -> None:
        assert "with 'column_names_at' needs 'records_at'" in refused(api_server, "/q", records_at=None)

    def test_column_name_key_without_column_names_at_is_refused(self, api_server: Any) -> None:
        assert "'column_name_key' only with 'column_names_at'" in refused(api_server, "/q", column_names_at=None)

    @pytest.mark.parametrize("key", [None, "name"])
    def test_column_names_at_with_csv_is_refused(self, api_server: Any, key: str | None) -> None:
        message = refused(api_server, "/q", format="csv", column_name_key=key)
        assert "with format: csv has no 'column_names_at'" in message and "header line names its columns" in message

    def test_column_name_key_with_csv_is_refused(self, api_server: Any) -> None:
        message = refused(api_server, "/q", format="csv", records_at=None, column_names_at=None)
        assert "'column_name_key' only with 'column_names_at'" in message


class TestLandingAndReplay:
    def config(self, server: Any, folder: Path, **extra: Any) -> dict[str, Any]:
        server.answer("/q?page=1", answer([[68, "North"]]))
        server.answer("/q?page=2", answer([[12, "South"]]))
        server.answer("/q?page=3", answer([]))
        return {"paging": {"page_param": "page"}, "land_to": str(folder), **extra}

    def test_landing_keeps_the_column_settings_and_a_replay_gives_the_live_frame(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        config = self.config(api_server, folder)
        live = run(api_server, "/q", **config)
        settings = json.loads((folder / "landing.json").read_bytes())
        assert settings["column_names_at"] == "data.cols" and settings["column_name_key"] == "name"
        assert "total_at" not in settings
        replayed = run(api_server, "/q", paging={"page_param": "page"}, replay_from=str(folder))
        assert replayed.equals(live) and replayed.schema == live.schema

    def test_a_landing_without_them_does_not_name_them(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        api_server.answer("/x", {"data": [{"a": 1}]})
        run_tool(GetApi(), Ports({}), {"url": api_server.url("/x"), "records_at": "data", "land_to": str(folder)})
        settings = json.loads((folder / "landing.json").read_bytes())
        assert list(settings) == ["kind", "version", "method", "format", "records_at", "requests"]

    @pytest.mark.parametrize(
        ("change", "said"),
        [
            ({"column_names_at": "data.names"}, "landed with column_names_at 'data.cols'"),
            ({"column_name_key": "display_name"}, "landed with column_name_key 'name'"),
        ],
    )
    def test_a_replay_with_other_column_settings_is_refused(
        self, api_server: Any, tmp_path: Path, change: dict[str, Any], said: str
    ) -> None:
        folder = tmp_path / "landed"
        run(api_server, "/q", **self.config(api_server, folder))
        assert said in refused(api_server, "/q", paging={"page_param": "page"}, replay_from=str(folder), **change)

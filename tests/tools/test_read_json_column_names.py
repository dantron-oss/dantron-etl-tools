"""Tests for read_json's column_names_at and column_name_key: a file whose records are lists, named elsewhere.

They mirror get_api's, since the two share the code. The rules pinned here, each with its mirror:

- With column_names_at, each record at records_at is a list of values, one row, in the names'
  order; the names are text, or objects read by column_name_key. A list row reads exactly as the
  same row written as an object: types, a nested object, a list, column_types and exact Decimals.
- Refused, naming the file and the row: a row with fewer values than names, and one with more; a
  record that is not a list; rows that are not a list; rows missing.
- Refused, naming the file: names missing; names not a list, or empty; a name not text; a blank
  name; a name given twice; a name object without the key; objects without column_name_key; text
  names with column_name_key.
- No rows with names present and allow_empty gives those columns; without it, refused as empty.
- Settings: column_names_at without records_at, column_name_key without column_names_at, and
  column_names_at with key_column are refused.
- An answer get_api landed reads with read_json to the frame get_api gave.
- paths_matching: files naming other columns are refused as files with other columns are.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.get_api import GetApi
from dantron_etl.tools.read_json import ReadJson

COLS = [{"name": "count"}, {"name": "region"}]


def write(folder: Path, document: Any, name: str = "answer.json") -> Path:
    path = folder / name
    path.write_bytes(json.dumps(document).encode())
    return path


def answer(rows: list[Any], cols: Any = None) -> dict[str, Any]:
    return {"data": {"cols": COLS if cols is None else cols, "rows": rows}, "status": "completed"}


def read(path: Path, **config: Any) -> pl.DataFrame:
    settings = {"path": str(path), "records_at": "data.rows", "column_names_at": "data.cols", "column_name_key": "name"}
    settings.update(config)
    settings = {key: value for key, value in settings.items() if value is not None}
    return run_tool(ReadJson(), Ports({}), settings)["rows"]


def refused(path: Path, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        read(path, **config)
    return str(caught.value)


class TestReading:
    def test_each_list_is_a_row_in_the_names_order(self, tmp_path: Path) -> None:
        frame = read(write(tmp_path, answer([[68, "North"], [12, "South"]])))
        assert frame.schema == {"count": pl.Int64, "region": pl.String}
        assert frame.rows() == [(68, "North"), (12, "South")]

    def test_names_given_as_text_need_no_key(self, tmp_path: Path) -> None:
        frame = read(write(tmp_path, answer([[68, "North"]], cols=["count", "region"])), column_name_key=None)
        assert frame.rows() == [(68, "North")]

    def test_a_list_row_reads_exactly_as_the_same_object_record(self, tmp_path: Path) -> None:
        names = ["invoice", "amount", "rate", "tags"]
        rows = [["INV-1", 1234.56, {"v": "1.3708"}, ["a"]], ["INV-2", 0.10, {"v": "1.3721"}, None]]
        lists = write(tmp_path, answer(rows, cols=names), "lists.json")
        objects = write(tmp_path, {"data": {"rows": [dict(zip(names, row)) for row in rows]}}, "objects.json")
        types = [{"column": "amount", "type": "Decimal", "places": 2}]
        from_lists = read(lists, column_name_key=None, column_types=types)
        from_objects = read(objects, column_names_at=None, column_name_key=None, column_types=types)
        assert from_lists.equals(from_objects) and from_lists.schema == from_objects.schema
        assert from_lists["amount"].to_list() == [Decimal("1234.56"), Decimal("0.10")]
        assert from_lists.columns == ["invoice", "amount", "rate.v", "tags"]


class TestRefused:
    @pytest.mark.parametrize("row", [[68], [68, "North", "extra"]])
    def test_a_row_whose_length_differs_is_refused(self, tmp_path: Path, row: list[Any]) -> None:
        message = refused(write(tmp_path, answer([[1, "North"], row])))
        assert f"found {len(row)} value(s) in row 2 at records_at 'data.rows' in '" in message and "answer.json" in message

    def test_a_record_that_is_not_a_list_is_refused(self, tmp_path: Path) -> None:
        assert "found an object as row 1" in refused(write(tmp_path, answer([{"count": 1, "region": "North"}])))

    def test_rows_that_are_not_a_list_are_refused(self, tmp_path: Path) -> None:
        document = {"data": {"cols": COLS, "rows": "none"}}
        assert "got text at records_at 'data.rows'" in refused(write(tmp_path, document))

    def test_rows_missing_are_refused(self, tmp_path: Path) -> None:
        assert "found no 'data.rows' (records_at)" in refused(write(tmp_path, {"data": {"cols": COLS}}))

    @pytest.mark.parametrize(
        ("document", "key", "said"),
        [
            ({"data": {"rows": []}}, "name", "found no 'data.cols' (column_names_at)"),
            (answer([], cols={"name": "count"}), None, "got an object at column_names_at"),
            (answer([], cols=[]), None, "got an empty list"),
            (answer([[1]], cols=[7]), None, "got a whole number as the name of column 1"),
            (answer([[1]], cols=[" "]), None, "got a blank name for column 1"),
            (answer([[1, 2]], cols=["a", "a"]), None, "got column name 'a' twice"),
            (answer([[1]], cols=[{"label": "a"}]), "name", "found no 'name' (column_name_key) in column 1"),
            (answer([[1]], cols=[{"name": "a"}]), None, "got an object as column 1"),
            (answer([[1]], cols=["a"]), "name", "got text as column 1"),
        ],
    )
    def test_bad_names_are_refused(self, tmp_path: Path, document: Any, key: str | None, said: str) -> None:
        message = refused(write(tmp_path, document), column_name_key=key)
        assert said in message and "answer.json" in message


class TestNoRows:
    def test_no_rows_with_allow_empty_gives_the_named_columns(self, tmp_path: Path) -> None:
        types = [{"column": "count", "type": "Int64"}, {"column": "region", "type": "String"}]
        frame = read(write(tmp_path, answer([])), allow_empty=True, column_types=types)
        assert frame.height == 0 and frame.schema == {"count": pl.Int64, "region": pl.String}

    def test_no_rows_with_allow_empty_and_a_name_not_declared_is_refused(self, tmp_path: Path) -> None:
        message = refused(write(tmp_path, answer([])), allow_empty=True, column_types=[{"column": "count", "type": "Int64"}])
        assert "not listed: region" in message

    def test_no_rows_without_allow_empty_is_refused(self, tmp_path: Path) -> None:
        assert "found no records" in refused(write(tmp_path, answer([])))


class TestSettings:
    def test_column_names_at_without_records_at_is_refused(self, tmp_path: Path) -> None:
        assert "with 'column_names_at' needs 'records_at'" in refused(write(tmp_path, answer([])), records_at=None)

    def test_column_name_key_without_column_names_at_is_refused(self, tmp_path: Path) -> None:
        assert "'column_name_key' only with 'column_names_at'" in refused(write(tmp_path, answer([])), column_names_at=None)

    def test_column_names_at_with_key_column_is_refused(self, tmp_path: Path) -> None:
        assert "'key_column' or 'column_names_at', not both" in refused(write(tmp_path, answer([])), key_column="file")


class TestSharedWithGetApi:
    def test_a_landed_answer_reads_to_the_frame_get_api_gave(self, api_server: Any, tmp_path: Path) -> None:
        api_server.answer("/q", answer([[68, "North"], [12, "South"]]))
        folder = tmp_path / "landed"
        settings = {"records_at": "data.rows", "column_names_at": "data.cols", "column_name_key": "name"}
        live = run_tool(GetApi(), Ports({}), {"url": api_server.url("/q"), "land_to": str(folder), **settings})["rows"]
        assert read(folder / "page-0001.json").equals(live)

    def test_files_naming_other_columns_are_refused(self, tmp_path: Path) -> None:
        write(tmp_path, answer([[1, "North"]]), "a.json")
        write(tmp_path, answer([[2, "South"]], cols=[{"name": "count"}, {"name": "area"}]), "b.json")
        settings = {"paths_matching": str(tmp_path / "*.json"), "file_column": "file", "records_at": "data.rows", "column_names_at": "data.cols"}
        with pytest.raises(DataError) as caught:
            run_tool(ReadJson(), Ports({}), {**settings, "column_name_key": "name"})
        assert "b.json" in str(caught.value)

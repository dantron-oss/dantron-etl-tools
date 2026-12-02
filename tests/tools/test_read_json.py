"""Tests for read_json: a JSON file becomes a table, one row per record.

The rules pinned here, each with its mirror:

- Exactly one of 'path' and 'paths_matching'. A path or pattern not ending in .json is refused; .JSON
  is accepted. A missing file and an empty file are refused before the run.
- Text that is not JSON is refused naming the file, the line and the column; so is text that is not
  UTF-8. A byte order mark is accepted. An object naming one key twice is refused, at the top and
  nested; the same key in two different objects is accepted. NaN is refused.
- 'records_at' finds the list, stepping into keys, and reads a key holding dots whole. A missing path
  is refused naming the keys the file has; a path holding text is refused. Left out, a top-level list
  is the records.
- One object is one record, one row, at 'records_at' or as the whole file, with nested objects as
  dotted columns and column_types applied. The mirrors: an object whose values are all objects is
  still refused without key_column, at the top and at 'records_at'; an empty object is refused.
- An object holding a list that is empty or holds an object, at any depth, is refused, as the whole
  file and at 'records_at' alike, naming each such list's path from the top of the file for
  records_at: records nested one level down, an empty list of records, an empty list two levels
  down, a list of objects at the top, and two such lists at once. The path named reads the records.
  Mirrors: a list of plain values, at the top or nested, is one row, kept as JSON text; an object of
  objects still needs key_column even when an inner object holds an empty list; a status card at
  'records_at' beside other cards is one row.
- A record that is not an object is refused, naming its place.
- 'key_column': an object of objects becomes one row per key, the key first, in the file's order,
  at the top or at 'records_at'. Without it an object of objects is refused, saying to name one. With
  a list it is refused, even an empty list. A value under a key that is not an object is refused. A
  key column equal to a field, or a parent or child of one with a dot, is refused; another name is
  accepted. key_column equal to file_column is refused.
- Nested objects become dotted columns; a list is kept as its JSON text; a missing key is null.
- Types are worked out from every record; a column mixing numbers and text is refused, and declaring
  it String accepts it. A declared Decimal is built from the number's digits (three 0.1 sum to 0.30);
  undeclared it is Float64; more places than declared is refused. A column_types entry no record has
  is refused. The key column can be typed too.
- No records is refused; allow_empty needs column_types, and gives the declared columns; a column it
  does not list is refused.
- Saved runs record the file read, by name, rows and SHA-256, for one path and for each file of a
  pattern. A pattern stacks in name order with file_column; a file with other columns is refused; a
  field with file_column's name is refused.
- The shared parser keeps get_api as it was: a repeated key is refused only where asked for.
"""

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.registry import get_tool
from dantron_etl.tools._json_records import RepeatedKey, parse

MANIFEST = (
    b'{"prior.xlsx": {"source": "Report_v27.xlsx", "sha256": "ab12"},\n'
    b' "current.xlsx": {"source": "Report_v28.xlsx", "sha256": "cd34"}}\n'
)


def write(folder: Path, name: str, content: Any) -> Path:
    """Write ``content`` (bytes, or a value written as JSON) to ``folder/name``."""
    path = folder / name
    path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
    return path


def run(config: dict[str, Any]) -> Ports:
    return run_tool(get_tool("read_json"), Ports({}), config)


def rows(folder: Path, content: Any, **config: Any) -> pl.DataFrame:
    return run({"path": str(write(folder, "in.json", content)), **config})["rows"]


def refused(error: type[Exception], folder: Path, content: Any, **config: Any) -> str:
    with pytest.raises(error) as caught:
        rows(folder, content, **config)
    return str(caught.value)


class TestWhichFile:
    def test_path_and_paths_matching_both_or_neither_are_refused(self, tmp_path: Path) -> None:
        for config in ({}, {"path": "a.json", "paths_matching": "*.json", "file_column": "file"}):
            with pytest.raises(ConfigError, match="exactly one of config fields 'path', 'paths_matching' and 'paths_from'"):
                run(config)

    def test_a_path_not_ending_in_json_is_refused_and_capitals_are_accepted(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="only reads .json files; got path"):
            run({"path": str(write(tmp_path, "in.csv", [{"a": 1}]))})
        assert run({"path": str(write(tmp_path, "IN.JSON", [{"a": 1}]))})["rows"]["a"].to_list() == [1]

    def test_a_pattern_not_ending_in_json_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match=r"reads only \.json files"):
            run({"paths_matching": str(tmp_path / "*.txt"), "file_column": "file"})

    def test_a_missing_file_and_an_empty_file_are_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="found no file at"):
            run({"path": str(tmp_path / "none.json")})
        with pytest.raises(ConfigError, match="found no bytes in"):
            run({"path": str(write(tmp_path, "empty.json", b""))})


class TestReadingTheText:
    def test_text_that_is_not_json_is_refused_naming_the_file_line_and_column(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, b'[\n  {"a": 1}\n  {"a": 2}\n]')
        assert "'" + str(tmp_path / "in.json") + "'" in message
        assert "not valid JSON" in message and "line 3, column 3" in message

    def test_text_that_is_not_utf8_is_refused_and_a_byte_order_mark_is_accepted(self, tmp_path: Path) -> None:
        assert "not UTF-8 text" in refused(ConfigError, tmp_path, '[{"a": "café"}]'.encode("latin-1"))
        assert rows(tmp_path, b'\xef\xbb\xbf[{"a": "caf\xc3\xa9"}]')["a"].to_list() == ["café"]

    def test_a_key_named_twice_in_one_object_is_refused_at_the_top_and_nested(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, b'{"a.csv": {"rows": 1}, "a.csv": {"rows": 2}}', key_column="file")
        assert "names the key 'a.csv' twice" in message
        assert "names the key 'rows' twice" in refused(ConfigError, tmp_path, b'[{"rows": 1, "rows": 2}]')

    def test_the_same_key_in_two_objects_is_accepted(self, tmp_path: Path) -> None:
        assert rows(tmp_path, b'[{"rows": 1}, {"rows": 2}]')["rows"].to_list() == [1, 2]

    def test_nan_is_refused(self, tmp_path: Path) -> None:
        assert "NaN is not a number JSON allows" in refused(ConfigError, tmp_path, b'[{"a": NaN}]')

    def test_the_shared_parser_refuses_a_repeated_key_only_where_asked(self) -> None:
        # get_api parses without unique_keys, so its answers are read as they always were.
        assert parse(b'{"a": 1, "a": 2}') == {"a": 2}
        with pytest.raises(RepeatedKey):
            parse(b'{"a": 1, "a": 2}', unique_keys=True)


class TestWhereTheRecordsAre:
    def test_records_at_steps_into_each_key(self, tmp_path: Path) -> None:
        assert rows(tmp_path, {"data": {"items": [{"a": 1}]}}, records_at="data.items")["a"].to_list() == [1]

    def test_a_key_holding_dots_is_read_whole(self, tmp_path: Path) -> None:
        assert rows(tmp_path, {"data.items": [{"a": 2}]}, records_at="data.items")["a"].to_list() == [2]

    def test_a_missing_path_is_refused_naming_the_keys_the_file_has(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, {"data": [], "meta": {}}, records_at="items")
        assert "found no 'items' (records_at)" in message and "the file has: data, meta" in message

    def test_a_path_holding_text_is_refused(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, {"data": "x"}, records_at="data")
        assert "found text at records_at 'data'" in message and "not a list of records or one record" in message

    def test_left_out_a_top_level_list_is_the_records(self, tmp_path: Path) -> None:
        assert rows(tmp_path, [{"region": "North"}, {"region": "South"}])["region"].to_list() == ["North", "South"]

    def test_left_out_an_object_holding_a_list_of_objects_is_refused_pointing_at_records_at(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, {"count": 1, "data": [{"a": 1}]})
        assert "the list at 'data' is empty or holds objects" in message and "records_at: data" in message
        assert "keys: count, data" in message

    def test_a_top_level_number_is_refused(self, tmp_path: Path) -> None:
        assert "found a whole number at" in refused(ConfigError, tmp_path, b"5")

    def test_a_record_that_is_not_an_object_is_refused_naming_its_place(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, {"data": [{"a": 1}, 5]}, records_at="data")
        assert "found a whole number as record 2 at records_at 'data'" in message


class TestOneObjectIsOneRecord:
    def test_records_at_holding_one_object_gives_one_row(self, tmp_path: Path) -> None:
        content = {"card.csv": {"landed_at": "2026-01-02T10:00:00", "rows": 3}, "other.csv": {"rows": 5}}
        frame = rows(tmp_path, content, records_at="card.csv")
        assert frame.to_dicts() == [{"landed_at": "2026-01-02T10:00:00", "rows": 3}]

    def test_the_whole_file_as_one_object_gives_one_row_with_nested_keys_as_dotted_columns(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, {"invoice": "INV-1", "partner": {"name": "Partner A"}, "tags": ["a", "b"]})
        assert frame.to_dicts() == [{"invoice": "INV-1", "partner.name": "Partner A", "tags": '["a", "b"]'}]

    def test_column_types_apply_to_the_one_record(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, b'{"total": 1234.56}', column_types=[{"column": "total", "type": "Decimal", "places": 2}])
        assert frame["total"].to_list() == [Decimal("1234.56")]

    @pytest.mark.parametrize("records_at", [None, "data"])
    def test_an_object_whose_values_are_all_objects_is_still_refused_without_key_column(
        self, tmp_path: Path, records_at: str | None
    ) -> None:
        inner = {"partner": {"name": "Partner A"}, "region": {"name": "North"}}
        content = inner if records_at is None else {"data": inner}
        message = refused(ConfigError, tmp_path, content, records_at=records_at)
        assert "found an object of objects" in message and "key_column" in message

    @pytest.mark.parametrize("records_at", [None, "data"])
    def test_an_empty_object_is_refused(self, tmp_path: Path, records_at: str | None) -> None:
        content = {} if records_at is None else {"data": {}}
        assert "found an empty object" in refused(ConfigError, tmp_path, content, records_at=records_at)

    @pytest.mark.parametrize(
        ("content", "path"),
        [
            ({"status": "ok", "result": {"items": [{"partner": "Partner A"}, {"partner": "Partner B"}], "total": 2}}, "result.items"),
            ({"count": 0, "items": []}, "items"),
            ({"status": "ok", "result": {"page": {"items": []}}}, "result.page.items"),
        ],
        ids=["records_one_level_down", "an_empty_list", "an_empty_list_two_levels_down"],
    )
    @pytest.mark.parametrize("records_at", [None, "answer"])
    def test_an_object_holding_a_list_of_records_at_any_depth_is_refused_naming_its_path(
        self, tmp_path: Path, content: dict[str, Any], path: str, records_at: str | None
    ) -> None:
        document = content if records_at is None else {"answer": content}
        message = refused(ConfigError, tmp_path, document, records_at=records_at)
        named = path if records_at is None else f"{records_at}.{path}"
        assert f"the list at {named!r} is empty or holds objects" in message and f"records_at: {named}" in message

    def test_the_path_named_reads_the_records(self, tmp_path: Path) -> None:
        content = {"status": "ok", "result": {"items": [{"partner": "Partner A"}, {"partner": "Partner B"}]}}
        assert rows(tmp_path, content, records_at="result.items")["partner"].to_list() == ["Partner A", "Partner B"]

    def test_every_list_of_records_is_named(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, {"count": 1, "lines": [{"a": 1}], "meta": {"notes": []}})
        assert "the lists at 'lines', 'meta.notes' are empty or hold objects" in message

    @pytest.mark.parametrize("records_at", [None, "data"])
    def test_a_list_of_plain_values_at_any_depth_is_one_row_kept_as_text(self, tmp_path: Path, records_at: str | None) -> None:
        inner = {"count": 2, "ids": [1, 2], "meta": {"tags": ["a", "b"]}}
        frame = rows(tmp_path, inner if records_at is None else {"data": inner}, records_at=records_at)
        assert frame.to_dicts() == [{"count": 2, "ids": "[1, 2]", "meta.tags": '["a", "b"]'}]

    def test_an_object_of_objects_holding_an_empty_list_still_needs_key_column(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, {"a.csv": {"rows": 0, "lines": []}, "b.csv": {"rows": 1}})
        assert "found an object of objects" in message and "key_column" in message

    def test_each_file_a_pattern_matches_gives_its_one_row(self, tmp_path: Path) -> None:
        write(tmp_path, "card_a.json", {"rows": 3})
        write(tmp_path, "card_b.json", {"rows": 5})
        frame = run({"paths_matching": str(tmp_path / "card_*.json"), "file_column": "file"})["rows"]
        assert frame.to_dict(as_series=False) == {"rows": [3, 5], "file": ["card_a.json", "card_b.json"]}


class TestKeyColumn:
    def test_an_object_of_objects_is_one_row_per_key_in_the_files_order(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, MANIFEST, key_column="file")
        assert frame.to_dict(as_series=False) == {
            "file": ["prior.xlsx", "current.xlsx"],
            "source": ["Report_v27.xlsx", "Report_v28.xlsx"],
            "sha256": ["ab12", "cd34"],
        }

    def test_an_object_of_objects_at_records_at_is_read_the_same_way(self, tmp_path: Path) -> None:
        content = {"files": {"b.csv": {"rows": 5}, "a.csv": {"rows": 3}}}
        frame = rows(tmp_path, content, records_at="files", key_column="file")
        assert frame.to_dict(as_series=False) == {"file": ["b.csv", "a.csv"], "rows": [5, 3]}

    def test_without_key_column_an_object_of_objects_is_refused_saying_to_name_one(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, MANIFEST)
        assert "found an object of objects" in message and "key_column" in message
        assert "prior.xlsx, current.xlsx" in message

    def test_key_column_with_a_list_is_refused_even_an_empty_one(self, tmp_path: Path) -> None:
        for content in ([{"a": 1}], []):
            message = refused(ConfigError, tmp_path, content, key_column="file")
            assert "has key_column 'file', but the records" in message and "are a list" in message

    def test_a_value_under_a_key_that_is_not_an_object_is_refused(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, {"a.csv": {"rows": 1}, "b.csv": 7}, key_column="file")
        assert "found a whole number under key 'b.csv'" in message

    @pytest.mark.parametrize(
        ("content", "field"),
        [
            ({"a.csv": {"rows": 1}, "b.csv": {"file": "x"}}, "file"),
            ({"a.csv": {"file": {"name": "x"}}}, "file.name"),
            ({"a.csv": {"file.name": "x"}}, "file.name"),
        ],
    )
    def test_a_key_column_that_is_a_field_or_its_parent_is_refused(self, tmp_path: Path, content: Any, field: str) -> None:
        message = refused(ConfigError, tmp_path, content, key_column="file")
        assert f"key_column 'file' clashes with field {field!r}" in message

    def test_a_key_column_below_a_field_is_refused(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, {"a.csv": {"file": "x"}}, key_column="file.name")
        assert "key_column 'file.name' clashes with field 'file'" in message

    def test_a_key_column_near_a_field_but_not_on_it_is_accepted(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, {"a.csv": {"filename": "x", "file_size": 1}}, key_column="file")
        assert frame.columns == ["file", "filename", "file_size"]

    def test_key_column_equal_to_file_column_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="'key_column' and 'file_column' both name 'file'"):
            run({"paths_matching": str(tmp_path / "*.json"), "file_column": "file", "key_column": "file"})

    def test_an_empty_object_with_key_column_has_no_records(self, tmp_path: Path) -> None:
        assert "found no records in" in refused(ConfigError, tmp_path, {}, key_column="file")
        frame = rows(tmp_path, {}, key_column="file", allow_empty=True, column_types=[{"column": "file", "type": "String"}])
        assert frame.schema == pl.Schema({"file": pl.String}) and frame.height == 0

    def test_the_key_column_can_be_typed(self, tmp_path: Path) -> None:
        content = {"2026-01-31": {"amount": 1}, "2026-02-28": {"amount": 2}}
        frame = rows(tmp_path, content, key_column="month_end", column_types=[{"column": "month_end", "type": "Date"}])
        assert frame["month_end"].dtype == pl.Date


class TestColumnsAndTypes:
    def test_nested_objects_become_dotted_columns_lists_stay_text_and_a_missing_key_is_null(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, b'[{"a": {"b": 1}, "tags": ["x", 1.10]}, {"c": true}]')
        assert frame.to_dict(as_series=False) == {"a.b": [1, None], "tags": ['["x", 1.10]', None], "c": [None, True]}

    def test_types_are_worked_out_from_every_record(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, b'[{"n": 1, "f": 1, "b": true, "s": "x"}, {"n": 2, "f": 2.5, "b": false, "s": "y"}]')
        assert frame.schema == pl.Schema({"n": pl.Int64, "f": pl.Float64, "b": pl.Boolean, "s": pl.String})

    def test_numbers_and_text_in_one_column_are_refused_and_declaring_string_accepts_them(self, tmp_path: Path) -> None:
        content = b'[{"code": 1}, {"code": "A1"}]'
        assert "cannot work out the type of column 'code'" in refused(DataError, tmp_path, content)
        frame = rows(tmp_path, content, column_types=[{"column": "code", "type": "String"}])
        assert frame["code"].to_list() == ["1", "A1"]

    def test_a_declared_decimal_is_built_from_the_digits_and_undeclared_is_float(self, tmp_path: Path) -> None:
        content = b'[{"amount": 0.1}, {"amount": 0.1}, {"amount": 0.1}]'
        exact = rows(tmp_path, content, column_types=[{"column": "amount", "type": "Decimal", "places": 2}])
        assert exact["amount"].dtype == pl.Decimal(38, 2) and exact["amount"].sum() == Decimal("0.30")
        assert rows(tmp_path, content)["amount"].dtype == pl.Float64

    def test_a_decimal_with_more_places_than_declared_is_refused(self, tmp_path: Path) -> None:
        content = b'[{"amount": 1.005}]'
        message = refused(DataError, tmp_path, content, column_types=[{"column": "amount", "type": "Decimal", "places": 2}])
        assert "with 2 places" in message and "Correct the file" in message
        frame = rows(tmp_path, content, column_types=[{"column": "amount", "type": "Decimal", "places": 3}])
        assert frame["amount"].to_list() == [Decimal("1.005")]

    def test_a_column_type_no_record_has_is_refused(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, [{"a": 1}], column_types=[{"column": "b", "type": "String"}])
        assert "column(s) b that no record has" in message


class TestNoRecords:
    def test_no_records_is_refused(self, tmp_path: Path) -> None:
        assert "found no records in" in refused(ConfigError, tmp_path, {"data": []}, records_at="data")

    def test_allow_empty_needs_column_types(self, tmp_path: Path) -> None:
        message = refused(ConfigError, tmp_path, [], allow_empty=True)
        assert "allow_empty: true needs 'column_types'" in message

    def test_allow_empty_gives_the_declared_columns(self, tmp_path: Path) -> None:
        declared = [{"column": "invoice", "type": "String"}, {"column": "amount", "type": "Decimal", "places": 2}]
        frame = rows(tmp_path, [], allow_empty=True, column_types=declared)
        assert frame.schema == pl.Schema({"invoice": pl.String, "amount": pl.Decimal(38, 2)}) and frame.height == 0

    def test_allow_empty_refuses_a_column_it_does_not_list_even_with_records(self, tmp_path: Path) -> None:
        declared = [{"column": "invoice", "type": "String"}]
        message = refused(ConfigError, tmp_path, [{"invoice": "INV-1", "amount": 1}], allow_empty=True, column_types=declared)
        assert "not listed: amount" in message


class TestFilesRead:
    def test_one_file_is_recorded_with_its_rows_and_hash(self, tmp_path: Path) -> None:
        path = write(tmp_path, "manifest.json", MANIFEST)
        result = run({"path": str(path), "key_column": "file"})
        assert [(one.name, one.sha256, one.rows) for one in result.files_read] == [
            (str(path), hashlib.sha256(MANIFEST).hexdigest(), 2)
        ]

    def test_a_pattern_stacks_in_name_order_and_records_each_file(self, tmp_path: Path) -> None:
        february, january = b'[{"amount": 2.5}]', b'[{"amount": 1}]'
        write(tmp_path, "orders_2026-02.json", february)
        write(tmp_path, "orders_2026-01.json", january)
        write(tmp_path, "notes.json", b"not read")
        result = run({"paths_matching": str(tmp_path / "orders_*.json"), "file_column": "file"})
        assert result["rows"].to_dict(as_series=False) == {
            "amount": [1.0, 2.5],
            "file": ["orders_2026-01.json", "orders_2026-02.json"],
        }
        assert [(one.name, one.sha256, one.rows) for one in result.files_read] == [
            ("orders_2026-01.json", hashlib.sha256(january).hexdigest(), 1),
            ("orders_2026-02.json", hashlib.sha256(february).hexdigest(), 1),
        ]

    def test_a_file_with_other_columns_is_refused(self, tmp_path: Path) -> None:
        write(tmp_path, "a.json", [{"amount": 1}])
        write(tmp_path, "b.json", [{"total": 1}])
        with pytest.raises(DataError, match="refuses file 'b.json': its columns differ"):
            run({"paths_matching": str(tmp_path / "*.json"), "file_column": "file"})

    def test_a_field_named_as_the_file_column_is_refused(self, tmp_path: Path) -> None:
        write(tmp_path, "a.json", [{"file": "x"}])
        with pytest.raises(ConfigError, match="'file_column' names output column 'file'"):
            run({"paths_matching": str(tmp_path / "*.json"), "file_column": "file"})

"""Tests for read_json's 'fields': read only the keys named, from a list of records or one object.

The rules pinned here, each with its mirror:

- One object that holds lists of objects is one row with 'fields', holding just the fields named;
  without 'fields' it is still refused, in the same words as before.
- With a list of records, 'fields' picks those keys; without it every key is a column.
- The columns come in the order of 'fields', not the file's, named as written.
- A dotted field reaches into a nested object; a key holding dots is read whole when present.
- A field holding an object is refused, naming the field, the record and its keys; a nested key
  named under it is read. A field holding a list is kept as its JSON text, whatever it holds, so a
  list of records reaches json_to_rows even when records leave keys out (fields with fill_blank).
- A field missing from a record is refused, naming the field, the record number and the keys the
  record has; a field present and null is a null, not a refusal.
- column_types types a field by its name; one naming a column not in 'fields' is refused at load.
- With allow_empty, every field must be in column_types (refused at load otherwise), and an empty
  list of records gives exactly the fields as columns, in their order, with the declared types.
- Refused at load: an empty 'fields', a blank entry, a name given twice, 'fields' with
  column_names_at, and 'fields' naming the key_column. 'fields' with key_column is read (the rules for
  that pair are in test_read_json_keyed_fields.py).
- Each file a pattern matches is read by the same fields.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl import get_tool
from dantron_etl.authoring import ConfigError, Ports, run_tool

REPORT = {"id": 7, "database_id": 2, "parameters": [], "result_metadata": [{"name": "a"}], "owner": {"name": "Partner A"}}


def rows(folder: Path, content: Any, **config: Any) -> pl.DataFrame:
    path = folder / "in.json"
    path.write_bytes(json.dumps(content).encode())
    settings = {"path": str(path), **{key: value for key, value in config.items() if value is not None}}
    return run_tool(get_tool("read_json"), Ports({}), settings)["rows"]


def refused(folder: Path, content: Any, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        rows(folder, content, **config)
    return str(caught.value)


class TestOneObject:
    @pytest.mark.parametrize("records_at", [None, "card"])
    def test_an_object_holding_lists_of_objects_is_one_row_of_the_fields_named(
        self, tmp_path: Path, records_at: str | None
    ) -> None:
        content = REPORT if records_at is None else {"card": REPORT}
        frame = rows(tmp_path, content, records_at=records_at, fields=["id", "database_id"])
        assert frame.to_dicts() == [{"id": 7, "database_id": 2}]
        assert frame.schema == {"id": pl.Int64, "database_id": pl.Int64}

    @pytest.mark.parametrize("records_at", [None, "card"])
    def test_without_fields_the_same_object_is_still_refused(self, tmp_path: Path, records_at: str | None) -> None:
        content = REPORT if records_at is None else {"card": REPORT}
        message = refused(tmp_path, content, records_at=records_at)
        named = "'parameters', 'result_metadata'" if records_at is None else "'card.parameters', 'card.result_metadata'"
        assert f"the lists at {named} are empty or hold objects, so they look like the records" in message

    def test_an_object_of_objects_is_one_row_with_fields(self, tmp_path: Path) -> None:
        content = {"partner": {"name": "Partner A"}, "region": {"name": "North"}}
        assert rows(tmp_path, content, fields=["region.name"]).to_dicts() == [{"region.name": "North"}]

    def test_an_empty_object_is_refused_naming_the_missing_field(self, tmp_path: Path) -> None:
        message = refused(tmp_path, {"card": {}}, records_at="card", fields=["id"])
        assert "found no 'id' (fields) in record 1 at records_at 'card'" in message and "no keys" in message


class TestListOfRecords:
    RECORDS = [
        {"invoice": "INV-1", "amount": 1234.56, "partner": {"name": "Partner A", "id": 1}, "lines": [{"n": 1}]},
        {"invoice": "INV-2", "amount": 100.1, "partner": {"name": "Partner B", "id": 2}, "lines": []},
    ]

    def test_fields_picks_those_columns(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, {"data": self.RECORDS}, records_at="data", fields=["invoice", "amount"])
        assert frame.to_dict(as_series=False) == {"invoice": ["INV-1", "INV-2"], "amount": [1234.56, 100.1]}

    def test_without_fields_every_key_is_a_column(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, {"data": self.RECORDS}, records_at="data")
        assert frame.columns == ["invoice", "amount", "partner.name", "partner.id", "lines"]

    def test_the_columns_follow_the_order_of_fields(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, {"data": self.RECORDS}, records_at="data", fields=["partner.id", "invoice"])
        assert frame.columns == ["partner.id", "invoice"]
        assert frame.rows() == [(1, "INV-1"), (2, "INV-2")]

    def test_a_dotted_field_reads_a_nested_key(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, {"data": self.RECORDS}, records_at="data", fields=["partner.name"])
        assert frame["partner.name"].to_list() == ["Partner A", "Partner B"]

    def test_a_key_holding_dots_is_read_whole_when_present(self, tmp_path: Path) -> None:
        content = [{"partner.name": "whole", "partner": {"name": "nested"}}, {"partner": {"name": "Partner B"}}]
        assert rows(tmp_path, content, fields=["partner.name"])["partner.name"].to_list() == ["whole", "Partner B"]

    def test_a_field_holding_an_object_is_refused_naming_its_keys(self, tmp_path: Path) -> None:
        message = refused(tmp_path, {"data": self.RECORDS}, records_at="data", fields=["invoice", "partner"])
        assert "found an object in field 'partner' of record 1 at records_at 'data'" in message
        assert "(keys: name, id)" in message and "such as partner.name" in message

    def test_a_field_holding_a_list_of_objects_is_kept_as_its_json_text(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, {"data": self.RECORDS}, records_at="data", fields=["invoice", "lines"])
        assert frame.rows() == [("INV-1", '[{"n": 1}]'), ("INV-2", "[]")]
        assert frame.schema["lines"] == pl.String

    def test_sparse_records_keep_their_lists_for_json_to_rows(self, tmp_path: Path) -> None:
        # Records that leave keys out need fields and fill_blank; the list still reaches json_to_rows.
        content = {"orders": [{"id": 1, "lines": [{"sku": "A"}]}, {"id": 2, "note": "x", "lines": []}, {"id": 3}]}
        frame = rows(tmp_path, content, records_at="orders", fields=["id", "lines"], missing_columns="fill_blank")
        assert frame.rows() == [(1, '[{"sku": "A"}]'), (2, "[]"), (3, None)]
        out = run_tool(get_tool("json_to_rows"), Ports({"rows": frame}), {"column": "lines", "keep": ["id"]})
        assert out["rows"].rows() == [(1, "A")]
        assert out["no_items"]["id"].to_list() == [2, 3]

    def test_a_list_of_objects_in_one_object_is_kept_as_text(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, {"card": REPORT}, records_at="card", fields=["result_metadata"])
        assert frame.schema["result_metadata"] == pl.String

    def test_a_list_of_plain_values_and_an_empty_list_are_kept_as_text(self, tmp_path: Path) -> None:
        content = [{"tags": ["a", "b"]}, {"tags": []}, {"tags": None}]
        frame = rows(tmp_path, content, fields=["tags"])
        assert frame["tags"].to_list() == ['["a", "b"]', "[]", None]
        assert frame.schema["tags"] == pl.String

    def test_a_missing_field_is_refused_naming_the_record_and_its_keys(self, tmp_path: Path) -> None:
        content = [{"invoice": "INV-1", "amount": 1}, {"invoice": "INV-2"}]
        message = refused(tmp_path, content, fields=["invoice", "amount"])
        assert "found no 'amount' (fields) in record 2" in message and "the record has: invoice" in message

    def test_a_missing_nested_key_is_refused(self, tmp_path: Path) -> None:
        message = refused(tmp_path, [{"partner": {"id": 1}}], fields=["partner.name"])
        assert "found no 'partner.name' (fields) in record 1" in message and "the record has: partner" in message

    def test_a_field_present_and_null_is_a_null(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, [{"a": 1, "b": None}, {"a": 2, "b": "x"}], fields=["b"])
        assert frame["b"].to_list() == [None, "x"]

    def test_a_field_and_a_dotted_field_under_it_are_two_columns(self, tmp_path: Path) -> None:
        frame = rows(tmp_path, [{"a": None, "a.b": 1}], fields=["a", "a.b"])
        assert frame.columns == ["a", "a.b"] and frame.rows() == [(None, 1)]


class TestTypes:
    def test_column_types_types_a_field_by_its_name(self, tmp_path: Path) -> None:
        path = tmp_path / "in.json"
        path.write_bytes(b'[{"amount": 1234.56, "other": [{"x": 1}]}]')
        frame = run_tool(
            get_tool("read_json"),
            Ports({}),
            {"path": str(path), "fields": ["amount"], "column_types": [{"column": "amount", "type": "Decimal", "places": 2}]},
        )["rows"]
        assert frame["amount"].to_list() == [Decimal("1234.56")]

    def test_column_types_naming_a_column_not_in_fields_is_refused(self, tmp_path: Path) -> None:
        message = refused(tmp_path, [{"a": 1}], fields=["a"], column_types=[{"column": "b", "type": "String"}])
        assert "declares column_types for column(s) b that 'fields' does not name; fields: a" in message

    def test_allow_empty_needs_every_field_in_column_types(self, tmp_path: Path) -> None:
        message = refused(
            tmp_path, [{"a": 1, "b": 2}], fields=["a", "b"], allow_empty=True, column_types=[{"column": "a", "type": "Int64"}]
        )
        assert "needs every field in column_types" in message and "not listed: b" in message

    def test_no_records_with_allow_empty_gives_exactly_the_fields(self, tmp_path: Path) -> None:
        types = [{"column": "b", "type": "String"}, {"column": "a", "type": "Int64"}]
        frame = rows(tmp_path, {"data": []}, records_at="data", fields=["a", "b"], allow_empty=True, column_types=types)
        assert frame.height == 0 and frame.schema == {"a": pl.Int64, "b": pl.String}

    def test_records_with_allow_empty_give_the_same_columns_as_none(self, tmp_path: Path) -> None:
        types = [{"column": "b", "type": "String"}, {"column": "a", "type": "Int64"}]
        frame = rows(tmp_path, [{"b": "x", "a": 1, "c": 3}], fields=["a", "b"], allow_empty=True, column_types=types)
        assert frame.schema == {"a": pl.Int64, "b": pl.String} and frame.rows() == [(1, "x")]

    def test_no_records_without_allow_empty_is_refused(self, tmp_path: Path) -> None:
        assert "found no records" in refused(tmp_path, [], fields=["a"])


class TestSettings:
    @pytest.mark.parametrize("fields", [[], [""]], ids=["empty", "blank_entry"])
    def test_an_empty_list_or_a_blank_entry_is_refused(self, tmp_path: Path, fields: list[str]) -> None:
        assert "fields" in refused(tmp_path, [{"a": 1}], fields=fields)

    def test_a_name_given_twice_is_refused(self, tmp_path: Path) -> None:
        message = refused(tmp_path, [{"a": 1}], fields=["a", "b", "a"])
        assert "config field 'fields' names 'a' twice, as entries 1 and 3" in message

    def test_fields_with_column_names_at_is_refused(self, tmp_path: Path) -> None:
        message = refused(
            tmp_path, {"cols": ["a"], "rows": [[1]]}, records_at="rows", column_names_at="cols", fields=["a"]
        )
        assert "takes 'fields' or 'column_names_at', not both" in message

    def test_fields_naming_the_key_column_is_refused(self, tmp_path: Path) -> None:
        message = refused(tmp_path, {"a.csv": {"rows": 1}}, key_column="file", fields=["rows", "file"])
        assert "config field 'fields' names 'file', which config field 'key_column' also names" in message

    def test_the_mirror_fields_with_another_key_column_is_read(self, tmp_path: Path) -> None:
        assert rows(tmp_path, {"a.csv": {"rows": 1}}, key_column="file", fields=["rows"]).rows() == [("a.csv", 1)]

    def test_each_file_a_pattern_matches_is_read_by_the_same_fields(self, tmp_path: Path) -> None:
        (tmp_path / "card_a.json").write_bytes(json.dumps(REPORT).encode())
        (tmp_path / "card_b.json").write_bytes(json.dumps({**REPORT, "id": 8, "database_id": 3}).encode())
        config = {"paths_matching": str(tmp_path / "card_*.json"), "file_column": "file", "fields": ["database_id"]}
        frame = run_tool(get_tool("read_json"), Ports({}), config)["rows"]
        assert frame.to_dict(as_series=False) == {"database_id": [2, 3], "file": ["card_a.json", "card_b.json"]}

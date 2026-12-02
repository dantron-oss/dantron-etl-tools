"""Tests for get_api's 'fields': read only the keys named from each answer's records.

Every request goes to a server on this computer. The rules pinned here, each with its mirror:

- An answer that is one object holding lists of objects, such as a saved report's description, is
  one row with 'fields', holding just the fields named; without 'fields' it is still refused in the
  same words as before.
- With a list of records, 'fields' picks those keys, in the order of 'fields'; without it every key
  is a column. A dotted field reads a nested key.
- A field holding an object, or a list with an object in it, is refused naming the page; a list of
  plain values is kept as JSON text. A field missing from a record is refused, naming the record and
  the page.
- The same fields apply to every page of paging and every request of requests_from; a field missing
  on a later page is refused naming that page. column_types types a field by its name.
- No records with allow_empty gives exactly the fields as columns, with their declared types.
- Refused at load: 'fields' with format: csv, with column_names_at, a name given twice, and
  column_types naming a column that is not a field.
- get_api and read_json give the same table from the same JSON: an answer landed by get_api and
  read by read_json with the same fields.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.get_api import GetApi
from dantron_etl.tools.read_json import ReadJson

REPORT = {"id": 7, "database_id": 2, "parameters": [], "result_metadata": [{"name": "a"}], "owner": {"name": "Partner A"}}
INVOICES = [
    {"invoice": "INV-1", "amount": 1234.56, "partner": {"name": "Partner A"}, "lines": [{"n": 1}], "tags": ["a"]},
    {"invoice": "INV-2", "amount": 100.1, "partner": {"name": "Partner B"}, "lines": [], "tags": []},
]


def run(server: Any, target: str, inputs: Ports | None = None, **config: Any) -> pl.DataFrame:
    settings = {"url": server.url(target), **{key: value for key, value in config.items() if value is not None}}
    return run_tool(GetApi(), inputs or Ports({}), settings)["rows"]


def refused(server: Any, target: str, inputs: Ports | None = None, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        run(server, target, inputs, **config)
    return str(caught.value)


class TestOneObject:
    def test_a_saved_report_description_is_one_row_of_the_fields_named(self, api_server: Any) -> None:
        api_server.answer("/card/7", REPORT)
        frame = run(api_server, "/card/7", fields=["id", "database_id"])
        assert frame.to_dicts() == [{"id": 7, "database_id": 2}]

    def test_without_fields_the_same_answer_is_still_refused_in_the_same_words(self, api_server: Any) -> None:
        api_server.answer("/card/7", REPORT)
        message = refused(api_server, "/card/7")
        assert (
            "got an object at page 1" in message
            and "not a list of records, and it cannot be one record: the lists at 'parameters', 'result_metadata' "
            "are empty or hold objects, so they look like the records. Name where the records are in records_at, "
            "such as records_at: parameters" in message
        )

    def test_one_object_at_records_at_is_one_row(self, api_server: Any) -> None:
        api_server.answer("/card/7", {"status": "ok", "card": REPORT})
        frame = run(api_server, "/card/7", records_at="card", fields=["database_id", "owner.name"])
        assert frame.to_dicts() == [{"database_id": 2, "owner.name": "Partner A"}]

    def test_a_list_of_objects_named_in_fields_is_refused_naming_its_path(self, api_server: Any) -> None:
        api_server.answer("/card/7", {"card": REPORT})
        message = refused(api_server, "/card/7", records_at="card", fields=["id", "result_metadata"])
        assert "found a list holding objects in field 'result_metadata' of record 1" in message
        assert "page 1" in message and "records_at: card.result_metadata" in message

    def test_an_object_named_in_fields_is_refused(self, api_server: Any) -> None:
        api_server.answer("/card/7", REPORT)
        message = refused(api_server, "/card/7", fields=["owner"])
        assert "found an object in field 'owner' of record 1 at page 1" in message and "such as owner.name" in message

    def test_an_empty_list_named_in_fields_is_kept_as_text(self, api_server: Any) -> None:
        api_server.answer("/card/7", REPORT)
        assert run(api_server, "/card/7", fields=["parameters"]).to_dicts() == [{"parameters": "[]"}]


class TestListOfRecords:
    def test_fields_picks_those_columns_in_their_order(self, api_server: Any) -> None:
        api_server.answer("/inv", {"data": INVOICES})
        frame = run(api_server, "/inv", records_at="data", fields=["partner.name", "invoice"])
        assert frame.columns == ["partner.name", "invoice"]
        assert frame.rows() == [("Partner A", "INV-1"), ("Partner B", "INV-2")]

    def test_without_fields_every_key_is_a_column(self, api_server: Any) -> None:
        api_server.answer("/inv", {"data": INVOICES})
        assert run(api_server, "/inv", records_at="data").columns == ["invoice", "amount", "partner.name", "lines", "tags"]

    def test_a_list_of_plain_values_is_kept_as_text(self, api_server: Any) -> None:
        api_server.answer("/inv", {"data": INVOICES})
        assert run(api_server, "/inv", records_at="data", fields=["tags"])["tags"].to_list() == ['["a"]', "[]"]

    def test_a_list_of_objects_in_a_record_is_refused(self, api_server: Any) -> None:
        api_server.answer("/inv", {"data": INVOICES})
        message = refused(api_server, "/inv", records_at="data", fields=["lines"])
        assert "found a list holding objects in field 'lines' of record 1 at records_at 'data' on page 1" in message

    def test_a_missing_field_is_refused_naming_the_record(self, api_server: Any) -> None:
        api_server.answer("/inv", {"data": [{"invoice": "INV-1", "amount": 1}, {"invoice": "INV-2"}]})
        message = refused(api_server, "/inv", records_at="data", fields=["invoice", "amount"])
        assert "found no 'amount' (fields) in record 2 at records_at 'data' on page 1" in message
        assert "the record has: invoice" in message

    def test_column_types_types_a_field_by_its_name(self, api_server: Any) -> None:
        api_server.answer("/inv", {"data": INVOICES})
        types = [{"column": "amount", "type": "Decimal", "places": 2}]
        frame = run(api_server, "/inv", records_at="data", fields=["amount"], column_types=types)
        assert frame["amount"].to_list() == [Decimal("1234.56"), Decimal("100.10")]


class TestPagesAndRequests:
    def test_every_page_is_read_by_the_same_fields(self, api_server: Any) -> None:
        api_server.answer("/inv?page=1", {"data": [INVOICES[0]]})
        api_server.answer("/inv?page=2", {"data": [INVOICES[1]]})
        api_server.answer("/inv?page=3", {"data": []})
        frame = run(api_server, "/inv", records_at="data", fields=["invoice"], paging={"page_param": "page"})
        assert frame["invoice"].to_list() == ["INV-1", "INV-2"]

    def test_a_field_missing_on_a_later_page_is_refused_naming_it(self, api_server: Any) -> None:
        api_server.answer("/inv?page=1", {"data": [INVOICES[0]]})
        api_server.answer("/inv?page=2", {"data": [{"amount": 1}]})
        message = refused(api_server, "/inv", records_at="data", fields=["invoice"], paging={"page_param": "page"})
        assert "found no 'invoice' (fields) in record 1 at records_at 'data' on page 2" in message

    def test_each_request_of_a_plan_is_read_by_the_same_fields(self, api_server: Any) -> None:
        api_server.answer("/card/7", REPORT)
        api_server.answer("/card/8", {**REPORT, "id": 8, "database_id": 3})
        plan = pl.DataFrame({"card": ["7", "8"]})
        frame = run(
            api_server,
            "/card",
            Ports({"cards": plan}),
            requests_from={"port": "cards", "name_column": "card", "url_path_column": "card"},
            request_column="card",
            fields=["database_id"],
        )
        assert frame.to_dict(as_series=False) == {"database_id": [2, 3], "card": ["7", "8"]}

    def test_no_records_with_allow_empty_gives_exactly_the_fields(self, api_server: Any) -> None:
        api_server.answer("/inv", {"data": []})
        types = [{"column": "invoice", "type": "String"}, {"column": "amount", "type": "Decimal", "places": 2}]
        frame = run(
            api_server, "/inv", records_at="data", fields=["amount", "invoice"], allow_empty=True, column_types=types
        )
        assert frame.height == 0 and frame.schema == {"amount": pl.Decimal(38, 2), "invoice": pl.String}


class TestSettings:
    def test_fields_with_format_csv_is_refused(self, api_server: Any) -> None:
        message = refused(api_server, "/x.csv", format="csv", fields=["a"])
        assert "with format: csv has no 'fields'" in message and "select_columns" in message

    def test_fields_with_column_names_at_is_refused(self, api_server: Any) -> None:
        message = refused(api_server, "/q", records_at="data.rows", column_names_at="data.cols", fields=["a"])
        assert "takes 'fields' or 'column_names_at', not both" in message

    def test_a_name_given_twice_is_refused(self, api_server: Any) -> None:
        assert "names 'id' twice" in refused(api_server, "/card/7", fields=["id", "id"])

    def test_column_types_naming_a_column_not_in_fields_is_refused(self, api_server: Any) -> None:
        message = refused(api_server, "/card/7", fields=["id"], column_types=[{"column": "owner.name", "type": "String"}])
        assert "column(s) owner.name that 'fields' does not name" in message

    def test_nothing_is_asked_of_the_server_when_the_settings_are_refused(self, api_server: Any) -> None:
        api_server.answer("/card/7", REPORT)
        refused(api_server, "/card/7", fields=["id", "id"])
        assert api_server.requests == []


class TestSameAsReadJson:
    @pytest.mark.parametrize(
        ("answer", "records_at", "fields"),
        [
            (REPORT, None, ["id", "database_id", "owner.name", "parameters"]),
            ({"data": INVOICES}, "data", ["amount", "invoice", "partner.name", "tags"]),
        ],
        ids=["one_object", "a_list_of_records"],
    )
    def test_a_landed_answer_read_by_read_json_gives_the_same_table(
        self, api_server: Any, tmp_path: Path, answer: Any, records_at: str | None, fields: list[str]
    ) -> None:
        api_server.answer("/a", answer)
        landed = tmp_path / "landed"
        settings = {"records_at": records_at, "fields": fields}
        live = run(api_server, "/a", land_to=str(landed), **settings)
        config = {"path": str(landed / "page-0001.json"), **{k: v for k, v in settings.items() if v is not None}}
        read = run_tool(ReadJson(), Ports({}), config)["rows"]
        assert live.equals(read) and live.schema == read.schema
        assert live.columns == fields
        assert json.loads((landed / "page-0001.json").read_bytes()) == answer

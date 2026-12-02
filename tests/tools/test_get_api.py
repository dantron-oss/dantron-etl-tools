"""Tests for get_api: records from a JSON web API become a table.

Every request goes to a server on this computer (the ``api_server`` fixture); no test reaches the
internet. The rules pinned here, each with its mirror:

- ``records_at`` finds the list in each answer; left out, the answer itself is the list (a top
  level JSON array is the records). A missing path, or one holding text, is refused naming the path
  and the page.
- One object is one record, one row, at ``records_at`` or as the whole answer, read_json's rule. The
  mirrors: an object of objects and an empty object are refused at both. An object holding a list
  that is empty or holds an object, at any depth, is refused at both, naming its path from the top
  of the answer for ``records_at``: records one level down, an empty page of records, a list of
  objects at the top. A list of plain values, at the top or nested, does not stop one record and is
  kept as JSON text.
- A record that is not an object is refused, naming its position and page.
- A nested object becomes columns joined with '.'; a key missing from a record is null; an object
  null in one record and present in another gives null columns there, while a key holding a value
  in one record and an object in another is refused.
- A list is kept as its JSON text, numbers exactly as written.
- Undeclared types are worked out from every value: Int64, Float64 (whole and decimal mixed),
  Boolean, String; a column mixing text and numbers is refused, and declaring it String accepts it.
- A declared Decimal is built from the number's text, never through a float: three 0.1 sum to exactly
  0.30; a value with more places than declared is refused. Undeclared, 0.1 is Float64.
- Text values convert to Date and Decimal as declared (the Bank of Canada shape).
- A column_types entry no record has is refused.
- No records is refused; with allow_empty the table has column_types' columns and types, and a
  column not listed is refused even when there are records.
- An HTTP error, and an answer that is not JSON, are refused naming the status, the address with its
  query values hidden, and the start of the body.
- Each page is recorded in files_read, with its records and the SHA-256 of its body.
"""

import hashlib
import json
from decimal import Decimal
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.get_api import GetApi


def get(server: Any, target: str, **config: Any) -> Ports:
    return run_tool(GetApi(), Ports({}), {"url": server.url(target), **config})


def rows(server: Any, target: str, **config: Any) -> pl.DataFrame:
    return get(server, target, **config)["rows"]


def refusal(error_type: type[Exception], server: Any, target: str, **config: Any) -> str:
    with pytest.raises(error_type) as caught:
        get(server, target, **config)
    return str(caught.value)


VALET = {
    "seriesDetail": {"FXUSDCAD": {"label": "USD/CAD"}, "FXEURCAD": {"label": "EUR/CAD"}},
    "observations": [
        {"d": "2026-01-02", "FXUSDCAD": {"v": "1.3708"}, "FXEURCAD": {"v": "1.6012"}},
        {"d": "2026-01-05", "FXUSDCAD": {"v": "1.3721"}, "FXEURCAD": {"v": "1.6034"}},
    ],
}


class TestWhereTheRecordsAre:
    def test_records_at_finds_the_list_and_nested_objects_become_dotted_columns(self, api_server: Any) -> None:
        api_server.answer("/rates", VALET)
        frame = rows(api_server, "/rates", records_at="observations")
        assert frame.columns == ["d", "FXUSDCAD.v", "FXEURCAD.v"]
        assert frame["FXUSDCAD.v"].to_list() == ["1.3708", "1.3721"]

    def test_a_dotted_path_steps_into_each_key(self, api_server: Any) -> None:
        api_server.answer("/x", {"data": {"items": [{"a": 1}]}})
        assert rows(api_server, "/x", records_at="data.items")["a"].to_list() == [1]

    def test_left_out_a_top_level_array_is_the_records(self, api_server: Any) -> None:
        api_server.answer("/x", [{"region": "North", "amount": 1}, {"region": "South", "amount": 2}])
        assert rows(api_server, "/x").to_dicts() == [{"region": "North", "amount": 1}, {"region": "South", "amount": 2}]

    def test_left_out_an_object_answer_is_refused_naming_its_keys(self, api_server: Any) -> None:
        api_server.answer("/x", VALET)
        message = refusal(ConfigError, api_server, "/x")
        assert "not a list of records" in message and "records_at" in message
        assert "seriesDetail, observations" in message and "page 1" in message

    def test_a_missing_path_is_refused_naming_it_and_the_page(self, api_server: Any) -> None:
        api_server.answer("/x", {"data": []})
        message = refusal(ConfigError, api_server, "/x", records_at="data.items")
        assert "'data.items'" in message and "page 1" in message and "data" in message

    def test_a_path_holding_text_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", {"data": "x"})
        message = refusal(ConfigError, api_server, "/x", records_at="data")
        assert "text at records_at 'data'" in message and "not a list of records or one record" in message


class TestOneObjectIsOneRecord:
    """read_json's rule, shared: an object whose values are all objects is refused; any other object is one row."""

    def test_a_path_holding_one_object_gives_one_row(self, api_server: Any) -> None:
        api_server.answer("/x", {"data": {"a": 1, "rate": {"v": "1.5"}, "codes": ["b", "c"]}})
        assert rows(api_server, "/x", records_at="data").to_dicts() == [{"a": 1, "rate.v": "1.5", "codes": '["b", "c"]'}]

    @pytest.mark.parametrize(
        ("answer", "path"),
        [
            ({"status": "ok", "result": {"items": [{"partner": "Partner A"}, {"partner": "Partner B"}], "total": 2}}, "result.items"),
            ({"count": 0, "items": []}, "items"),
            ({"count": 1, "lines": [{"b": 2}]}, "lines"),
        ],
        ids=["records_one_level_down", "an_empty_page", "a_list_of_objects_at_the_top"],
    )
    @pytest.mark.parametrize("records_at", [None, "data"])
    def test_an_object_holding_a_list_of_records_at_any_depth_is_refused_naming_its_path(
        self, api_server: Any, answer: dict[str, Any], path: str, records_at: str | None
    ) -> None:
        api_server.answer("/x", answer if records_at is None else {"data": answer})
        message = refusal(ConfigError, api_server, "/x", records_at=records_at)
        named = path if records_at is None else f"{records_at}.{path}"
        assert f"the list at {named!r} is empty or holds objects" in message and f"records_at: {named}" in message

    def test_a_whole_answer_that_is_one_object_gives_one_row(self, api_server: Any) -> None:
        api_server.answer("/status", {"status": "ok", "count": 3, "ids": [1, 2]})
        assert rows(api_server, "/status").to_dicts() == [{"status": "ok", "count": 3, "ids": "[1, 2]"}]

    def test_a_whole_answer_holding_a_list_of_objects_is_refused_naming_its_key(self, api_server: Any) -> None:
        api_server.answer("/x", {"count": 1, "items": [{"a": 1}]})
        message = refusal(ConfigError, api_server, "/x")
        assert "the list at 'items' is empty or holds objects" in message and "records_at: items" in message

    @pytest.mark.parametrize("records_at", [None, "data"])
    def test_an_object_of_objects_is_refused(self, api_server: Any, records_at: str | None) -> None:
        inner = {"North": {"amount": 1}, "South": {"amount": 2}}
        api_server.answer("/x", inner if records_at is None else {"data": inner})
        message = refusal(ConfigError, api_server, "/x", records_at=records_at)
        assert "an object of objects" in message and "North, South" in message

    @pytest.mark.parametrize("records_at", [None, "data"])
    def test_an_empty_object_is_refused(self, api_server: Any, records_at: str | None) -> None:
        api_server.answer("/x", {} if records_at is None else {"data": {}})
        assert "an empty object" in refusal(ConfigError, api_server, "/x", records_at=records_at)

    def test_a_key_holding_dots_is_read_whole(self, api_server: Any) -> None:
        api_server.answer("/x", {"@odata.value": [{"a": 1}]})
        assert rows(api_server, "/x", records_at="@odata.value")["a"].to_list() == [1]

    def test_a_record_that_is_not_an_object_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", [{"a": 1}, 2])
        message = refusal(ConfigError, api_server, "/x")
        assert "a whole number as record 2 on page 1" in message


class TestColumns:
    def test_a_missing_key_is_null_and_columns_keep_first_appearance_order(self, api_server: Any) -> None:
        api_server.answer("/x", [{"a": 1}, {"b": "x", "a": 2}, {"a": 3}])
        frame = rows(api_server, "/x")
        assert frame.columns == ["a", "b"]
        assert frame["b"].to_list() == [None, "x", None]

    def test_an_object_null_in_one_record_gives_nulls_in_its_columns(self, api_server: Any) -> None:
        api_server.answer("/x", [{"rate": None}, {"rate": {"v": "1.5"}}])
        frame = rows(api_server, "/x")
        assert frame.columns == ["rate.v"]
        assert frame["rate.v"].to_list() == [None, "1.5"]

    def test_a_value_in_one_record_and_an_object_in_another_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", [{"rate": 1}, {"rate": {"v": "1.5"}}])
        message = refusal(DataError, api_server, "/x")
        assert "'rate'" in message and "'rate.v'" in message

    def test_a_list_is_kept_as_its_json_text_with_numbers_as_written(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b'[{"tags": ["a", "b"], "parts": [1.50, {"k": null}]}, {"tags": null}]')
        frame = rows(api_server, "/x")
        assert frame.schema["tags"] == pl.String
        assert frame["tags"].to_list() == ['["a", "b"]', None]
        assert frame["parts"].to_list() == ['[1.50, {"k": null}]', None]


class TestWorkedOutTypes:
    def test_each_kind_of_value_gets_its_type(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b'[{"n": 1, "f": 1, "b": true, "s": "x", "z": null}, {"n": 2, "f": 2.5, "b": false, "s": "y", "z": null}]')
        frame = rows(api_server, "/x")
        assert frame.schema == pl.Schema({"n": pl.Int64, "f": pl.Float64, "b": pl.Boolean, "s": pl.String, "z": pl.String})
        assert frame["f"].to_list() == [1.0, 2.5]

    def test_text_and_numbers_in_one_column_are_refused(self, api_server: Any) -> None:
        api_server.answer("/x", [{"code": 1}, {"code": "A1"}])
        message = refusal(DataError, api_server, "/x")
        assert "'code'" in message and "text" in message and "a whole number" in message and "column_types" in message

    def test_declared_string_accepts_text_and_numbers(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b'[{"code": 1}, {"code": "A1"}, {"code": 2.50}, {"code": true}]')
        frame = rows(api_server, "/x", column_types=[{"column": "code", "type": "String"}])
        assert frame["code"].to_list() == ["1", "A1", "2.50", "true"]

    def test_a_whole_number_too_big_for_int64_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b'[{"id": 99999999999999999999}]')
        assert "too big for Int64" in refusal(DataError, api_server, "/x")

    def test_a_whole_number_too_big_for_int64_reads_exactly_as_declared_decimal(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b'[{"id": 99999999999999999999}]')
        frame = rows(api_server, "/x", column_types=[{"column": "id", "type": "Decimal", "places": 0}])
        assert frame["id"].to_list() == [Decimal("99999999999999999999")]


class TestExactDecimals:
    def test_three_tenths_declared_decimal_sum_to_exactly_thirty_hundredths(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b'[{"amount": 0.1}, {"amount": 0.1}, {"amount": 0.1}]')
        frame = rows(api_server, "/x", column_types=[{"column": "amount", "type": "Decimal", "places": 2}])
        assert frame.schema["amount"] == pl.Decimal(38, 2)
        assert frame["amount"].sum() == Decimal("0.30")

    def test_undeclared_a_tenth_is_float64(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b'[{"amount": 0.1}]')
        frame = rows(api_server, "/x")
        assert frame.schema["amount"] == pl.Float64
        assert frame["amount"].to_list() == [0.1]

    def test_more_places_than_declared_is_refused_not_rounded(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b'[{"amount": 1234567.895}]')
        message = refusal(DataError, api_server, "/x", column_types=[{"column": "amount", "type": "Decimal", "places": 2}])
        assert "'amount'" in message and "2 places" in message and "1234567.895" in message
        assert "Correct the response" in message

    def test_the_same_value_at_enough_places_is_kept_exactly(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b'[{"amount": 1234567.895}]')
        frame = rows(api_server, "/x", column_types=[{"column": "amount", "type": "Decimal", "places": 3}])
        assert frame["amount"].to_list() == [Decimal("1234567.895")]

    def test_a_decimal_beyond_float_precision_keeps_every_digit(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b'[{"amount": 12345678901234567.89}]')
        frame = rows(api_server, "/x", column_types=[{"column": "amount", "type": "Decimal", "places": 2}])
        assert frame["amount"].to_list() == [Decimal("12345678901234567.89")]


class TestDeclaredTypes:
    def test_text_dates_and_rates_convert_as_declared(self, api_server: Any) -> None:
        api_server.answer("/rates", VALET)
        frame = rows(
            api_server,
            "/rates",
            records_at="observations",
            column_types=[
                {"column": "d", "type": "Date"},
                {"column": "FXUSDCAD.v", "type": "Decimal", "places": 4},
                {"column": "FXEURCAD.v", "type": "Float64"},
            ],
        )
        assert frame.schema == pl.Schema({"d": pl.Date, "FXUSDCAD.v": pl.Decimal(38, 4), "FXEURCAD.v": pl.Float64})
        assert frame["FXUSDCAD.v"].to_list() == [Decimal("1.3708"), Decimal("1.3721")]

    def test_a_value_that_will_not_convert_is_refused_naming_it(self, api_server: Any) -> None:
        api_server.answer("/x", [{"d": "02/01/2026"}])
        message = refusal(DataError, api_server, "/x", column_types=[{"column": "d", "type": "Date"}])
        assert "'d'" in message and "02/01/2026" in message

    def test_a_declared_column_no_record_has_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", [{"a": 1}])
        message = refusal(ConfigError, api_server, "/x", column_types=[{"column": "b", "type": "String"}])
        assert "column(s) b that no record has" in message and "have: a" in message

    def test_a_column_declared_twice_is_refused(self, api_server: Any) -> None:
        entries = [{"column": "a", "type": "String"}, {"column": "a", "type": "Int64"}]
        assert "more than once" in refusal(ConfigError, api_server, "/x", column_types=entries)


class TestNoRecords:
    def test_no_records_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", [])
        message = refusal(ConfigError, api_server, "/x")
        assert "got no records" in message and "allow_empty" in message

    def test_with_allow_empty_the_table_has_the_declared_columns_and_types(self, api_server: Any) -> None:
        api_server.answer("/x", [])
        declared = [{"column": "amount", "type": "Decimal", "places": 2}, {"column": "region", "type": "String"}]
        frame = rows(api_server, "/x", allow_empty=True, column_types=declared)
        assert frame.height == 0
        assert frame.schema == pl.Schema({"amount": pl.Decimal(38, 2), "region": pl.String})

    def test_with_records_allow_empty_gives_the_same_columns_in_the_same_order(self, api_server: Any) -> None:
        api_server.answer("/x", [{"region": "North", "amount": "1.50"}])
        declared = [{"column": "amount", "type": "Decimal", "places": 2}, {"column": "region", "type": "String"}]
        frame = rows(api_server, "/x", allow_empty=True, column_types=declared)
        assert frame.schema == pl.Schema({"amount": pl.Decimal(38, 2), "region": pl.String})

    def test_allow_empty_refuses_a_column_not_listed_even_with_records(self, api_server: Any) -> None:
        api_server.answer("/x", [{"region": "North", "amount": "1.50"}])
        declared = [{"column": "region", "type": "String"}]
        message = refusal(ConfigError, api_server, "/x", allow_empty=True, column_types=declared)
        assert "not listed: amount" in message

    def test_allow_empty_without_column_types_is_refused_at_load(self, api_server: Any) -> None:
        assert "needs 'column_types'" in refusal(ConfigError, api_server, "/x", allow_empty=True)


class TestRefusedAnswers:
    def test_an_http_error_names_the_status_the_address_without_query_values_and_the_body(self, api_server: Any) -> None:
        api_server.answer("/x?key=letmein&region=North", {"error": "no such series"}, status=404)
        message = refusal(ConfigError, api_server, "/x?key=letmein&region=North")
        assert "HTTP 404" in message and "no such series" in message
        assert "/x?key=...&region=..." in message
        assert "letmein" not in message and "North" not in message

    def test_a_long_body_is_cut(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b"E" * 5000, status=400)
        message = refusal(ConfigError, api_server, "/x")
        assert "E" * 300 + "..." in message and "E" * 301 not in message

    def test_an_answer_that_is_not_json_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b"<html>Sign in</html>", headers={"Content-Type": "text/html"})
        message = refusal(ConfigError, api_server, "/x")
        assert "not JSON" in message and "text/html" in message and "<html>Sign in" in message

    def test_nan_is_not_json(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b'[{"a": NaN}]')
        assert "not JSON" in refusal(ConfigError, api_server, "/x")

    def test_a_server_that_is_not_there_is_refused(self, api_server: Any) -> None:
        address = api_server.url("/x")
        api_server.close()
        with pytest.raises(ConfigError, match="could not get page 1 from http://127.0.0.1"):
            run_tool(GetApi(), Ports({}), {"url": address})


class TestEvidence:
    def test_each_page_is_recorded_with_its_records_and_hash(self, api_server: Any) -> None:
        first, second = b'{"data": [{"a": 1}, {"a": 2}]}', b'{"data": [{"a": 3}]}'
        api_server.answer("/x?page=1", raw=first)
        api_server.answer("/x?page=2", raw=second)
        api_server.answer("/x?page=3", raw=b'{"data": []}')
        result = get(api_server, "/x", records_at="data", paging={"page_param": "page"})
        assert [(read.rows, read.sha256) for read in result.files_read] == [
            (2, hashlib.sha256(first).hexdigest()),
            (1, hashlib.sha256(second).hexdigest()),
            (0, hashlib.sha256(b'{"data": []}').hexdigest()),
        ]
        assert result.files_read[1].name == f"page 2: {api_server.url('/x?page=...')}"

    def test_only_get_is_sent_with_a_json_accept_header(self, api_server: Any) -> None:
        api_server.answer("/x", [{"a": 1}])
        rows(api_server, "/x", headers=[{"name": "Accept-Language", "value": "en"}])
        [(method, target, headers, body)] = api_server.requests
        assert (method, target, body) == ("GET", "/x", b"")
        assert headers["Accept"] == "application/json" and headers["Accept-Language"] == "en"

    def test_params_are_added_to_the_address(self, api_server: Any) -> None:
        api_server.answer("/x?a=1&start_date=2026-01-01&name=Partner+A", [{"a": 1}])
        rows(api_server, "/x?a=1", params=[{"name": "start_date", "value": "2026-01-01"}, {"name": "name", "value": "Partner A"}])
        assert [target for _, target, _, _ in api_server.requests] == ["/x?a=1&start_date=2026-01-01&name=Partner+A"]


def test_the_records_are_json_numbers_exactly_as_the_body_wrote_them() -> None:
    # The body is parsed with Decimal, so the text a declared column reads is the text the server sent.
    from dantron_etl.tools._json_records import _as_text

    assert _as_text(json.loads("1.10", parse_float=Decimal)) == "1.10"
    assert _as_text(json.loads("1E+2", parse_float=Decimal)) == "100"

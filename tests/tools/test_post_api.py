"""Tests for post_api's sending: what each request carries, where it goes, and what `responses` records.

Every request goes to a server on this computer, which keeps what it received. The rules pinned
here, each with its mirror:

- send: per_row sends one POST per row, in row order, its body the row as a JSON object with the
  columns in order; send: all_rows sends one POST whose body is the list of rows, under 'wrap_in'
  when it is set and as the list itself when not.
- 'columns' chooses the body's columns and their order; left out, every column goes.
- A Decimal is written from its exact digits (100.10, never 100.1, and 38 digits intact); text is
  escaped JSON text; whole numbers, floats and true/false are JSON values; Date, Datetime (with and
  without a zone) and Time are ISO text; a null is null.
- A placeholder fills the address from each row, encoded, so '/' stays inside its segment; one in
  the query is filled too; url_from with url_path makes the address. A plain address has none.
- `responses` has one row per request, numbered from 1; with all_rows one row with 'row' null. It
  shows the method, the address with query values hidden (the variable's name for url_from), the
  status, ok for 2xx (201 and 204 too), and the answer, cut at BODY_KEPT with '...'.
- on_error: stop stops at the failing row 3: rows 1 and 2 were sent, 4 and 5 were not, and the
  message says so first. on_error: record sends every row, records row 3 with ok false and its
  error, and leaves a note; with no failure there is no note. A server that cannot be reached is a
  failure with a null status.
- allow_empty with no rows sends nothing and gives an empty `responses` with its columns.
"""

import datetime as dt
import decimal
import json
import socket
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools import _send_api
from dantron_etl.tools.post_api import PostApi


def invoices() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "invoice": ["INV-1", "INV-2", "INV-3", "INV-4", "INV-5"],
            "partner": ["Partner A", "Partner B", "Partner A", "Partner B", "Partner A"],
            "amount": pl.Series(
                [decimal.Decimal(v) for v in ("1234.56", "100.10", "0.01", "-5.00", "7.70")], dtype=pl.Decimal(38, 2)
            ),
        }
    )


def run(frame: pl.DataFrame, config: dict[str, Any]) -> Ports:
    return run_tool(PostApi(), Ports({"rows": frame}), config)


def bodies(server: Any) -> list[Any]:
    return [json.loads(body, parse_float=decimal.Decimal) for _, _, _, body in server.requests]


class TestPerRow:
    def test_one_post_per_row_in_order_with_the_row_as_its_body(self, api_server: Any) -> None:
        api_server.answer("/invoices", {"id": 1}, status=201)
        result = run(invoices(), {"url": api_server.url("/invoices")})
        assert [(method, path) for method, path, _, _ in api_server.requests] == [("POST", "/invoices")] * 5
        assert [body for _, _, _, body in api_server.requests][:2] == [
            b'{"invoice":"INV-1","partner":"Partner A","amount":1234.56}',
            b'{"invoice":"INV-2","partner":"Partner B","amount":100.10}',
        ]
        assert result["responses"]["row"].to_list() == [1, 2, 3, 4, 5]
        assert result["responses"]["ok"].to_list() == [True] * 5
        assert result.notes == ()

    def test_the_request_says_it_is_json(self, api_server: Any) -> None:
        api_server.answer("/invoices", {}, status=201)
        run(invoices().head(1), {"url": api_server.url("/invoices")})
        headers = api_server.requests[0][2]
        assert headers["Content-Type"] == "application/json; charset=utf-8"
        assert headers["Accept"] == "application/json"

    def test_columns_choose_and_order_the_body(self, api_server: Any) -> None:
        api_server.answer("/invoices", {}, status=201)
        run(invoices().head(1), {"url": api_server.url("/invoices"), "columns": ["amount", "invoice"]})
        assert api_server.requests[0][3] == b'{"amount":1234.56,"invoice":"INV-1"}'


class TestAllRows:
    def test_one_post_carries_the_list_of_rows(self, api_server: Any) -> None:
        api_server.answer("/batch", {"accepted": 5})
        result = run(invoices(), {"url": api_server.url("/batch"), "send": "all_rows"})
        assert len(api_server.requests) == 1
        sent = bodies(api_server)[0]
        assert [row["invoice"] for row in sent] == ["INV-1", "INV-2", "INV-3", "INV-4", "INV-5"]
        assert sent[1]["amount"] == decimal.Decimal("100.10")
        frame = result["responses"]
        assert frame.height == 1 and frame["row"].to_list() == [None] and frame["ok"].to_list() == [True]

    def test_wrap_in_puts_the_list_under_its_key(self, api_server: Any) -> None:
        api_server.answer("/batch", {})
        run(invoices().head(2), {"url": api_server.url("/batch"), "send": "all_rows", "wrap_in": "items"})
        assert list(bodies(api_server)[0]) == ["items"]
        assert len(bodies(api_server)[0]["items"]) == 2


class TestValues:
    def test_a_decimal_keeps_every_digit(self, api_server: Any) -> None:
        api_server.answer("/x", {})
        big = decimal.Decimal("12345678901234567890123456.123456789012")
        frame = pl.DataFrame({"amount": pl.Series([big, decimal.Decimal("100.10")], dtype=pl.Decimal(38, 12))})
        run(frame, {"url": api_server.url("/x")})
        assert api_server.requests[0][3] == b'{"amount":12345678901234567890123456.123456789012}'
        assert api_server.requests[1][3] == b'{"amount":100.100000000000}'

    def test_each_type_is_written_faithfully(self, api_server: Any) -> None:
        api_server.answer("/x", {})
        frame = pl.DataFrame(
            {
                "text": ['say "hi"\\\n\t\x01 é 日本'],
                "whole": pl.Series([2**62], dtype=pl.Int64),
                "big": pl.Series([2**64 - 1], dtype=pl.UInt64),
                "float": [0.1],
                "flag": [False],
                "day": [dt.date(2026, 1, 31)],
                "moment": [dt.datetime(2026, 1, 31, 9, 30, 0, 250)],
                "zoned": pl.Series([dt.datetime(2026, 1, 31, 14, 30)]).dt.replace_time_zone("UTC"),
                "time": [dt.time(9, 30, 0, 600)],
                "nothing": pl.Series([None], dtype=pl.String),
                "all_null": [None],
                "kind": pl.Series(["North"], dtype=pl.Categorical),
            }
        )
        run(frame, {"url": api_server.url("/x")})
        sent = json.loads(api_server.requests[0][3])
        assert sent == {
            "text": 'say "hi"\\\n\t\x01 é 日本',
            "whole": 2**62,
            "big": 2**64 - 1,
            "float": 0.1,
            "flag": False,
            "day": "2026-01-31",
            "moment": "2026-01-31T09:30:00.000250",
            "zoned": "2026-01-31T14:30:00+00:00",
            "time": "09:30:00.000600",
            "nothing": None,
            "all_null": None,
            "kind": "North",
        }
        assert list(sent) == frame.columns

    def test_a_null_in_any_column_is_json_null(self, api_server: Any) -> None:
        api_server.answer("/x", {})
        frame = pl.DataFrame(
            {"a": pl.Series([None], dtype=pl.Decimal(10, 2)), "b": pl.Series([None], dtype=pl.Date), "c": [None]}
        )
        run(frame, {"url": api_server.url("/x")})
        assert json.loads(api_server.requests[0][3]) == {"a": None, "b": None, "c": None}


class TestTheAddress:
    def test_a_placeholder_fills_the_path_from_each_row_encoded(self, api_server: Any) -> None:
        frame = pl.DataFrame({"invoice": ["INV-1", "A/B ?&#"], "amount": [1, 2]})
        api_server.answer("/invoices/INV-1", {})
        api_server.answer("/invoices/A%2FB%20%3F%26%23", {})
        result = run(frame, {"url": api_server.url("/invoices/{invoice}")})
        assert [path for _, path, _, _ in api_server.requests] == ["/invoices/INV-1", "/invoices/A%2FB%20%3F%26%23"]
        assert result["responses"]["ok"].to_list() == [True, True]
        assert result["responses"]["url"].to_list()[1] == api_server.url("/invoices/A%2FB%20%3F%26%23")

    def test_a_placeholder_in_the_query_is_filled_and_its_value_hidden_on_responses(self, api_server: Any) -> None:
        frame = pl.DataFrame({"region": ["North"], "amount": [1]})
        api_server.answer("/totals?region=North", {})
        result = run(frame, {"url": api_server.url("/totals?region={region}")})
        assert api_server.requests[0][1] == "/totals?region=North"
        assert result["responses"]["url"].to_list() == [api_server.url("/totals?region=...")]

    def test_a_whole_number_or_a_date_fills_a_placeholder_as_its_text(self, api_server: Any) -> None:
        frame = pl.DataFrame({"id": [7], "day": [dt.date(2026, 1, 31)]})
        api_server.answer("/a/7/2026-01-31", {})
        run(frame, {"url": api_server.url("/a/{id}/{day}")})
        assert api_server.requests[0][1] == "/a/7/2026-01-31"

    def test_url_from_and_url_path_make_the_address_and_responses_name_the_variable(
        self, api_server: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("INVOICES_API_URL", api_server.url("/api/"))
        api_server.answer("/api/invoices/INV-1", {}, status=201)
        result = run(invoices().head(1), {"url_from": "INVOICES_API_URL", "url_path": "/invoices/{invoice}"})
        assert api_server.requests[0][1] == "/api/invoices/INV-1"
        assert result["responses"]["url"].to_list() == ["${INVOICES_API_URL}/invoices/INV-1"]

    def test_an_address_with_no_placeholder_is_the_same_for_every_row(self, api_server: Any) -> None:
        api_server.answer("/invoices", {})
        run(invoices().head(3), {"url": api_server.url("/invoices")})
        assert {path for _, path, _, _ in api_server.requests} == {"/invoices"}


class TestResponses:
    def test_responses_has_its_columns_and_types(self, api_server: Any) -> None:
        api_server.answer("/invoices", {"id": 7}, status=201)
        frame = run(invoices().head(1), {"url": api_server.url("/invoices")})["responses"]
        assert frame.schema == pl.Schema(_send_api.RESPONSES_SCHEMA)
        assert frame.row(0, named=True) == {
            "row": 1,
            "method": "POST",
            "url": api_server.url("/invoices"),
            "status": 201,
            "ok": True,
            "body": '{"id": 7}',
            "error": None,
        }

    def test_a_204_with_no_body_is_ok_with_an_empty_body(self, api_server: Any) -> None:
        api_server.answer("/invoices", raw=b"", status=204)
        frame = run(invoices().head(1), {"url": api_server.url("/invoices")})["responses"]
        assert frame.select("status", "ok", "body").row(0) == (204, True, "")

    def test_a_long_answer_is_cut_at_the_documented_length(self, api_server: Any) -> None:
        api_server.answer("/a", raw=b"x" * (_send_api.BODY_KEPT + 50))
        api_server.answer("/b", raw=b"y" * _send_api.BODY_KEPT)
        frame = pl.DataFrame({"p": ["a", "b"]})
        kept = run(frame, {"url": api_server.url("/{p}")})["responses"]["body"].to_list()
        assert kept[0] == "x" * _send_api.BODY_KEPT + "..."
        assert kept[1] == "y" * _send_api.BODY_KEPT

    def test_the_documented_length_is_in_the_help(self) -> None:
        assert any(f"{_send_api.BODY_KEPT:,} characters" in note for note in PostApi().help().notes)


def failing_on_row_3(server: Any, *, status: int = 500) -> None:
    for answer in ({"id": 1}, {"id": 2}):
        server.answer("/invoices", answer, status=201)
    server.answer("/invoices", {"error": "amount refused"}, status=status)
    server.answer("/invoices", {"id": 4}, status=201)


class TestStopAndRecord:
    def test_stop_stops_at_row_3_having_sent_rows_1_and_2_and_not_4_or_5(self, api_server: Any) -> None:
        failing_on_row_3(api_server, status=409)
        with pytest.raises(ConfigError) as caught:
            run(invoices(), {"url": api_server.url("/invoices")})
        assert [json.loads(body)["invoice"] for _, _, _, body in api_server.requests] == ["INV-1", "INV-2", "INV-3"]
        message = str(caught.value)
        assert message.startswith(
            "post_api stopped at row 3 of 5: the 2 request(s) before it were sent and accepted, and cannot be "
            "taken back; the 2 row(s) after it were not sent."
        )
        assert f"Row 3: POST {api_server.url('/invoices')} failed with HTTP 409 Conflict" in message
        assert '{"error": "amount refused"}' in message

    def test_stop_at_the_first_row_says_nothing_was_sent_before_it(self, api_server: Any) -> None:
        api_server.answer("/invoices", {"error": "no"}, status=400)
        with pytest.raises(ConfigError, match=r"stopped at row 1 of 5: nothing was sent before it; the 4 row"):
            run(invoices(), {"url": api_server.url("/invoices")})
        assert len(api_server.requests) == 1

    def test_stop_at_the_last_row_says_so(self, api_server: Any) -> None:
        api_server.answer("/invoices", {}, status=201)
        api_server.answer("/invoices", {}, status=400)
        with pytest.raises(ConfigError, match=r"stopped at row 2 of 2: the 1 request\(s\) .* it was the last row"):
            run(invoices().head(2), {"url": api_server.url("/invoices")})

    def test_stop_with_all_rows_says_the_one_request_failed(self, api_server: Any) -> None:
        api_server.answer("/batch", {"error": "bad"}, status=400)
        with pytest.raises(ConfigError, match=r"^post_api stopped: its one request, carrying all 5 row\(s\), failed"):
            run(invoices(), {"url": api_server.url("/batch"), "send": "all_rows"})

    def test_record_sends_every_row_and_records_row_3_as_failed(self, api_server: Any) -> None:
        failing_on_row_3(api_server)
        result = run(invoices(), {"url": api_server.url("/invoices"), "on_error": "record"})
        assert len(api_server.requests) == 5
        frame = result["responses"]
        assert frame["ok"].to_list() == [True, True, False, True, True]
        assert frame["status"].to_list() == [201, 201, 500, 201, 201]
        failed = frame.row(2, named=True)
        assert failed["error"] == "HTTP 500 Internal Server Error"
        assert failed["body"] == '{"error": "amount refused"}'
        assert frame["error"].to_list()[:2] == [None, None]
        assert result.notes == (
            "1 of 5 request(s) failed and were recorded on 'responses' with ok false; the other 4 were accepted",
        )

    def test_a_server_that_cannot_be_reached_is_a_failure_with_no_status(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        result = run(invoices().head(2), {"url": f"http://127.0.0.1:{port}/invoices", "on_error": "record"})
        frame = result["responses"]
        assert frame["status"].to_list() == [None, None]
        assert frame["ok"].to_list() == [False, False]
        assert frame["body"].to_list() == [None, None]
        assert all(error.startswith("no answer: ") and "may still have reached" in error for error in frame["error"])
        with pytest.raises(ConfigError, match=r"stopped at row 1 of 2: nothing was sent before it.*no answer"):
            run(invoices().head(2), {"url": f"http://127.0.0.1:{port}/invoices"})


class TestNoRows:
    def test_allow_empty_sends_nothing_and_gives_an_empty_responses(self, api_server: Any) -> None:
        result = run(invoices().clear(), {"url": api_server.url("/invoices"), "allow_empty": True})
        assert api_server.requests == []
        assert result["responses"].height == 0
        assert result["responses"].schema == pl.Schema(_send_api.RESPONSES_SCHEMA)

    def test_allow_empty_with_rows_still_sends_them(self, api_server: Any) -> None:
        api_server.answer("/invoices", {})
        run(invoices().head(1), {"url": api_server.url("/invoices"), "allow_empty": True})
        assert len(api_server.requests) == 1

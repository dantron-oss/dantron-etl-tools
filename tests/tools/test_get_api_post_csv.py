"""Tests for get_api's POST and CSV answers: a saved query read by POST, and an answer read as CSV.

Every request goes to a server on this computer. The rules pinned here, each with its mirror:

- method: post sends a POST with the body exactly as written and 'Content-Type: application/json';
  left out, a GET with no body. Without a body, a POST sends nothing in it. 'body' may hold
  ${rules.*}.
- A body that is not JSON is refused at load, naming the field; a JSON body is accepted. 'body' or
  'body_from' with a GET is refused; both together are refused.
- body_from reads the body from a port holding exactly one row: none or two rows are refused, and so
  are a missing column, a column that is not text, an empty value and a value that is not JSON, all
  before any request. The port is an input port of the step; without body_from there is none.
- A POST is paged by page_param, sending the body on every page; next_link and link_header are
  refused with a POST, and are accepted with a GET. A POST redirected anywhere is refused; a GET
  redirected to the same host is followed.
- format: csv reads an answer by read_csv's rules: the same frame read_csv gives the same bytes, types
  worked out, column_types (an exact Decimal), a leading zero refused and kept by String, a line with
  the wrong number of fields refused, and an empty answer refused.
- format: csv sends 'Accept: text/csv'; json sends 'Accept: application/json'; a header given in
  'headers' wins.
- format: csv refuses records_at, next_link and cursor paging; link_header and page_param work, the
  page paging stopping at an answer with a header and no rows.
- CSV pages with other columns are refused, naming both pages; the same columns in another order are
  stacked. With allow_empty, a header-only answer gives column_types' columns, and a column not
  listed is refused.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.rules import resolve_rules
from dantron_etl.tools.get_api import GetApi
from dantron_etl.tools.read_csv import ReadCsv

CSV_HEADERS = {"Content-Type": "text/csv"}


def run(server: Any, target: str, inputs: Ports | None = None, **config: Any) -> Ports:
    return run_tool(GetApi(), inputs or Ports({}), {"url": server.url(target), **config})


def refused(error: type[Exception], server: Any, target: str, inputs: Ports | None = None, **config: Any) -> str:
    with pytest.raises(error) as caught:
        run(server, target, inputs, **config)
    return str(caught.value)


def sent(server: Any) -> list[tuple[str, str, dict[str, str], bytes]]:
    return server.requests


class TestPost:
    def test_post_sends_the_body_as_written_with_a_json_content_type(self, api_server: Any) -> None:
        api_server.answer("/api/card/1/query/json", [{"region": "North"}])
        body = '{"parameters": [ {"value": "2026-01"} ]}'
        frame = run(api_server, "/api/card/1/query/json", method="post", body=body)["rows"]
        assert frame.to_dicts() == [{"region": "North"}]
        method, _, headers, sent_body = sent(api_server)[0]
        assert method == "POST" and sent_body == body.encode()
        assert headers["Content-Type"] == "application/json"

    def test_get_left_out_sends_no_body(self, api_server: Any) -> None:
        api_server.answer("/x", [{"a": 1}])
        run(api_server, "/x")
        method, _, headers, sent_body = sent(api_server)[0]
        assert method == "GET" and sent_body == b"" and "Content-Type" not in headers

    def test_post_without_a_body_sends_an_empty_one(self, api_server: Any) -> None:
        api_server.answer("/x", [{"a": 1}])
        run(api_server, "/x", method="post")
        method, _, headers, sent_body = sent(api_server)[0]
        assert method == "POST" and sent_body == b"" and headers["Content-Length"] == "0"

    def test_a_body_may_hold_a_rule(self, api_server: Any) -> None:
        api_server.answer("/x", [{"a": 1}])
        config = {"url": api_server.url("/x"), "method": "post", "body": '{"period": "${rules.period}"}'}
        resolved = resolve_rules(GetApi().config_template(), config, {"period": "2026-01"}, "s")
        run_tool(GetApi(), Ports({}), resolved)
        assert sent(api_server)[0][3] == b'{"period": "2026-01"}'

    def test_a_body_that_is_not_json_is_refused_naming_the_field(self, api_server: Any) -> None:
        message = refused(ConfigError, api_server, "/x", method="post", body="{period: 2026}")
        assert "'body' is not valid JSON" in message and "line 1" in message
        assert sent(api_server) == []

    def test_a_body_holding_nan_is_refused(self, api_server: Any) -> None:
        assert "not valid JSON" in refused(ConfigError, api_server, "/x", method="post", body='{"a": NaN}')

    def test_a_body_with_a_get_is_refused(self, api_server: Any) -> None:
        message = refused(ConfigError, api_server, "/x", body='{"a": 1}')
        assert "'body' only with method: post" in message

    def test_body_from_with_a_get_is_refused(self, api_server: Any) -> None:
        inputs = Ports({"q": pl.DataFrame({"body": ["{}"]})})
        message = refused(ConfigError, api_server, "/x", inputs, body_from={"port": "q", "column": "body"})
        assert "'body_from' only with method: post" in message

    def test_body_and_body_from_together_are_refused(self, api_server: Any) -> None:
        inputs = Ports({"q": pl.DataFrame({"body": ["{}"]})})
        message = refused(
            ConfigError, api_server, "/x", inputs, method="post", body="{}", body_from={"port": "q", "column": "body"}
        )
        assert "one body" in message and "'body' and 'body_from'" in message


class TestBodyFrom:
    def config(self) -> dict[str, Any]:
        return {"method": "post", "body_from": {"port": "query", "column": "body"}}

    def test_the_one_row_is_sent(self, api_server: Any) -> None:
        api_server.answer("/x", [{"a": 1}])
        run(api_server, "/x", Ports({"query": pl.DataFrame({"body": ['{"region": "North"}']})}), **self.config())
        assert sent(api_server)[0][3] == b'{"region": "North"}'

    def test_the_port_is_an_input_port_of_the_step(self) -> None:
        assert GetApi().input_ports_for(self.config()) == ("query",)
        assert GetApi().input_ports_for({"url": "https://example.com"}) == ()

    @pytest.mark.parametrize("bodies", [[], ['{"a": 1}', '{"a": 2}']])
    def test_none_or_two_rows_are_refused_before_any_request(self, api_server: Any, bodies: list[str]) -> None:
        inputs = Ports({"query": pl.DataFrame({"body": bodies}, schema={"body": pl.String})})
        message = refused(ConfigError, api_server, "/x", inputs, **self.config())
        assert f"holds {len(bodies)} rows" in message and "exactly one" in message
        assert sent(api_server) == []

    def test_a_missing_column_is_refused(self, api_server: Any) -> None:
        message = refused(ConfigError, api_server, "/x", Ports({"query": pl.DataFrame({"other": ["{}"]})}), **self.config())
        assert "body" in message and "query" in message

    def test_a_column_that_is_not_text_is_refused_even_with_no_rows(self, api_server: Any) -> None:
        inputs = Ports({"query": pl.DataFrame({"body": []}, schema={"body": pl.Int64})})
        message = refused(ConfigError, api_server, "/x", inputs, **self.config())
        assert "holds Int64" in message and "JSON text" in message

    def test_an_empty_value_is_refused(self, api_server: Any) -> None:
        inputs = Ports({"query": pl.DataFrame({"body": [None]}, schema={"body": pl.String})})
        assert "holds no body" in refused(ConfigError, api_server, "/x", inputs, **self.config())

    def test_a_value_that_is_not_json_is_refused_naming_the_port_and_column(self, api_server: Any) -> None:
        inputs = Ports({"query": pl.DataFrame({"body": ["{oops"]})})
        message = refused(ConfigError, api_server, "/x", inputs, **self.config())
        assert "column 'body' of port 'query' is not valid JSON" in message
        assert sent(api_server) == []


class TestPostPaging:
    def test_a_post_is_paged_by_page_param_with_the_body_on_every_page(self, api_server: Any) -> None:
        api_server.answer("/x?page=1", {"data": [{"id": 1}]})
        api_server.answer("/x?page=2", {"data": []})
        run(api_server, "/x", method="post", body='{"a": 1}', records_at="data", paging={"page_param": "page"})
        assert [(method, body) for method, _, _, body in sent(api_server)] == [("POST", b'{"a": 1}')] * 2

    @pytest.mark.parametrize("paging", [{"next_link": "next"}, {"link_header": True}])
    def test_a_post_refuses_paging_by_an_address(self, api_server: Any, paging: dict[str, Any]) -> None:
        message = refused(ConfigError, api_server, "/x", method="post", paging=paging)
        assert "cannot page a POST" in message

    @pytest.mark.parametrize("paging", [{"next_link": "next"}, {"link_header": True}])
    def test_a_get_accepts_paging_by_an_address(self, api_server: Any, paging: dict[str, Any]) -> None:
        api_server.answer("/x", {"data": [{"id": 1}]})
        assert run(api_server, "/x", records_at="data", paging=paging)["rows"].height == 1

    def test_a_redirected_post_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", status=302, headers={"Location": api_server.url("/y")}, raw=b"")
        api_server.answer("/y", [{"a": 1}])
        message = refused(ConfigError, api_server, "/x", method="post", body="{}")
        assert "was redirected (302)" in message and "not followed" in message
        assert [target for _, target, _, _ in sent(api_server)] == ["/x"]

    def test_a_redirected_get_to_the_same_host_is_followed(self, api_server: Any) -> None:
        api_server.answer("/x", status=302, headers={"Location": api_server.url("/y")}, raw=b"")
        api_server.answer("/y", [{"a": 1}])
        assert run(api_server, "/x")["rows"].height == 1


class TestCsv:
    def csv(self, server: Any, target: str, data: bytes) -> None:
        server.answer(target, raw=data, headers=CSV_HEADERS)

    def test_an_answer_gives_the_frame_read_csv_gives_the_same_bytes(self, api_server: Any, tmp_path: Path) -> None:
        data = b'region,amount,count,ok,note\nNorth,1234.56,3,true,"a, b"\nSouth,-5.5,4,false,\n'
        self.csv(api_server, "/x", data)
        path = tmp_path / "same.csv"
        path.write_bytes(data)
        types = [{"column": "amount", "type": "Decimal", "places": 2}]
        from_api = run(api_server, "/x", format="csv", column_types=types)["rows"]
        from_file = run_tool(ReadCsv(), Ports({}), {"path": str(path), "column_types": types})["rows"]
        assert from_api.equals(from_file) and from_api.schema == from_file.schema
        assert from_api["amount"].to_list() == [Decimal("1234.56"), Decimal("-5.50")]

    def test_a_leading_zero_is_refused_and_string_keeps_it(self, api_server: Any) -> None:
        self.csv(api_server, "/x", b"zip\n02134\n")
        assert "leading zero" in refused(DataError, api_server, "/x", format="csv")
        kept = run(api_server, "/x", format="csv", column_types=[{"column": "zip", "type": "String"}])["rows"]
        assert kept["zip"].to_list() == ["02134"]

    def test_a_line_with_the_wrong_number_of_fields_is_refused(self, api_server: Any) -> None:
        self.csv(api_server, "/x", b"a,b\n1,2\n3\n")
        assert "refuses line 3" in refused(DataError, api_server, "/x", format="csv")

    def test_an_empty_answer_is_refused(self, api_server: Any) -> None:
        self.csv(api_server, "/x", b"")
        assert "found nothing to read" in refused(ConfigError, api_server, "/x", format="csv")

    def test_csv_asks_for_csv_and_json_for_json(self, api_server: Any) -> None:
        self.csv(api_server, "/x", b"a\n1\n")
        api_server.answer("/j", [{"a": 1}])
        run(api_server, "/x", format="csv")
        run(api_server, "/j")
        assert [headers["Accept"] for _, _, headers, _ in sent(api_server)] == ["text/csv", "application/json"]

    def test_an_accept_header_given_wins(self, api_server: Any) -> None:
        self.csv(api_server, "/x", b"a\n1\n")
        run(api_server, "/x", format="csv", headers=[{"name": "Accept", "value": "text/plain"}])
        assert sent(api_server)[0][2]["Accept"] == "text/plain"

    @pytest.mark.parametrize(
        ("setting", "said"),
        [
            ({"records_at": "data"}, "no 'records_at'"),
            ({"paging": {"next_link": "next"}}, "paging.next_link"),
            ({"paging": {"cursor_param": "c", "cursor_at": "next"}}, "paging.cursor_at"),
        ],
    )
    def test_csv_refuses_settings_that_read_json(self, api_server: Any, setting: dict[str, Any], said: str) -> None:
        assert said in refused(ConfigError, api_server, "/x", format="csv", **setting)

    def test_csv_follows_the_link_header(self, api_server: Any) -> None:
        api_server.answer("/x", raw=b"id\n1\n", headers={**CSV_HEADERS, "Link": '</x2>; rel="next"'})
        self.csv(api_server, "/x2", b"id\n2\n")
        assert run(api_server, "/x", format="csv", paging={"link_header": True})["rows"]["id"].to_list() == [1, 2]

    def test_csv_page_paging_stops_at_a_header_with_no_rows(self, api_server: Any) -> None:
        self.csv(api_server, "/x?page=1", b"id,name\n1,a\n")
        self.csv(api_server, "/x?page=2", b"id,name\n2,b\n")
        self.csv(api_server, "/x?page=3", b"id,name\n")
        frame = run(api_server, "/x", format="csv", paging={"page_param": "page"})["rows"]
        assert frame.to_dicts() == [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]
        assert len(sent(api_server)) == 3

    def test_pages_with_other_columns_are_refused_naming_both(self, api_server: Any) -> None:
        self.csv(api_server, "/x?page=1", b"id,name\n1,a\n")
        self.csv(api_server, "/x?page=2", b"id,label\n2,b\n")
        self.csv(api_server, "/x?page=3", b"id,label\n")
        message = refused(ConfigError, api_server, "/x", format="csv", paging={"page_param": "page"})
        assert "page 2" in message and "page 1" in message and "same columns" in message

    def test_pages_with_the_same_columns_in_another_order_are_stacked(self, api_server: Any) -> None:
        self.csv(api_server, "/x?page=1", b"id,name\n1,a\n")
        self.csv(api_server, "/x?page=2", b"name,id\nb,2\n")
        self.csv(api_server, "/x?page=3", b"id,name\n")
        frame = run(api_server, "/x", format="csv", paging={"page_param": "page"})["rows"]
        assert frame.to_dicts() == [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]

    def test_with_allow_empty_a_header_only_answer_gives_the_declared_columns(self, api_server: Any) -> None:
        self.csv(api_server, "/x", b"name,amount\n")
        types = [{"column": "amount", "type": "Decimal", "places": 2}, {"column": "name", "type": "String"}]
        frame = run(api_server, "/x", format="csv", allow_empty=True, column_types=types)["rows"]
        assert frame.height == 0 and frame.columns == ["amount", "name"]
        assert frame.schema["amount"] == pl.Decimal(38, 2)

    def test_with_allow_empty_a_column_not_listed_is_refused(self, api_server: Any) -> None:
        self.csv(api_server, "/x", b"name,amount\nNorth,1.00\n")
        types = [{"column": "amount", "type": "Decimal", "places": 2}]
        message = refused(ConfigError, api_server, "/x", format="csv", allow_empty=True, column_types=types)
        assert "not listed: name" in message

    def test_no_rows_without_allow_empty_is_refused(self, api_server: Any) -> None:
        self.csv(api_server, "/x", b"name,amount\n")
        assert "got no records" in refused(ConfigError, api_server, "/x", format="csv")


def test_json_answers_are_unchanged_by_the_format_default(api_server: Any) -> None:
    api_server.answer("/x", raw=json.dumps([{"amount": 0.1}]).encode())
    assert run(api_server, "/x")["rows"]["amount"].to_list() == [0.1]

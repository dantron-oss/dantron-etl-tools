"""Tests for what post_api and put_api refuse, and that every refusal comes before any request.

Each refusal is checked for both tools, against a server on this computer that keeps what it
received, and the server must have received nothing. The rules pinned here, each with its mirror:

- Exactly one of 'url' and 'url_from'; 'url_path' only with 'url_from'; '#' refused in either.
- https only; plain http only to localhost. A placeholder may not sit in the host; one in the path
  is fine. An empty placeholder and an unclosed brace are refused.
- send: all_rows with a placeholder is refused; wrap_in without all_rows is refused; with it, fine.
- A column named twice in 'columns' is refused. Content-Type and Content-Length may not be set by
  'headers' or 'header_from'; another header may.
- max_requests below 1, retries below 0, timeout or max_wait of 0 are refused.
- A placeholder column or a 'columns' entry that is not on the input is refused, with no rows as
  with rows. A column of a type with no JSON form (list, struct, binary, duration) is refused, with
  no rows as with rows; left out with 'columns', the rest is sent. A placeholder column of type Null
  is refused.
- A null or blank placeholder value on row 3 is refused naming row 3: rows 1 and 2 are not sent.
- A NaN or an infinity in a Float64 body column is refused naming the row; a finite float is sent.
- No rows is refused unless allow_empty.
- More rows than max_requests with per_row is refused; exactly max_requests is sent; all_rows makes
  one request whatever the rows.
- An environment variable named by url_from, auth or header_from that is not set is refused.
"""

import datetime as dt
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, ToolError, run_tool
from dantron_etl.tools.post_api import PostApi
from dantron_etl.tools.put_api import PutApi

TOOLS = [PostApi(), PutApi()]


@pytest.fixture(params=TOOLS, ids=lambda tool: tool.name)
def tool(request: pytest.FixtureRequest) -> Any:
    return request.param


def rows(count: int = 5) -> pl.DataFrame:
    return pl.DataFrame({"invoice": [f"INV-{n}" for n in range(1, count + 1)], "amount": [10 * n for n in range(1, count + 1)]})


def run(tool: Any, frame: pl.DataFrame, config: dict[str, Any]) -> Ports:
    return run_tool(tool, Ports({"rows": frame}), config)


def refused(tool: Any, server: Any, frame: pl.DataFrame, config: dict[str, Any], kind: type[ToolError] = ConfigError) -> str:
    """The refusal's message, after checking the server received nothing."""
    with pytest.raises(kind) as caught:
        run(tool, frame, config)
    assert server.requests == []
    return str(caught.value)


class TestTheSettings:
    def test_url_and_url_from_together_or_neither(self, tool: Any, api_server: Any) -> None:
        both = {"url": api_server.url("/x"), "url_from": "API_URL"}
        assert "exactly one of 'url' and 'url_from'" in refused(tool, api_server, rows(), both)
        assert "exactly one of 'url' and 'url_from'" in refused(tool, api_server, rows(), {})

    def test_url_path_only_with_url_from(self, tool: Any, api_server: Any) -> None:
        config = {"url": api_server.url("/x"), "url_path": "y"}
        assert "'url_path' only with 'url_from'" in refused(tool, api_server, rows(), config)

    def test_a_fragment_is_refused(self, tool: Any, api_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        assert "holds '#'" in refused(tool, api_server, rows(), {"url": api_server.url("/x#top")})
        monkeypatch.setenv("API_URL", api_server.url())
        assert "holds '#'" in refused(tool, api_server, rows(), {"url_from": "API_URL", "url_path": "x#top"})

    def test_plain_http_to_another_host_is_refused_and_https_is_not(self, tool: Any, api_server: Any) -> None:
        message = refused(tool, api_server, rows(), {"url": "http://api.example.com/x"})
        assert "plain http:// address" in message
        tool.validate_config({**_filled(tool), "url": "https://api.example.com/x"})

    def test_a_placeholder_in_the_host_is_refused_and_one_in_the_path_is_not(self, tool: Any, api_server: Any) -> None:
        message = refused(tool, api_server, rows(), {"url": "https://{invoice}.example.com/x"})
        assert "placeholder in its host" in message
        tool.validate_config({**_filled(tool), "url": "https://api.example.com/{invoice}"})

    def test_an_empty_placeholder_or_an_unclosed_brace_is_refused(self, tool: Any, api_server: Any) -> None:
        assert "empty placeholder" in refused(tool, api_server, rows(), {"url": api_server.url("/x/{ }")})
        assert "does not close a placeholder" in refused(tool, api_server, rows(), {"url": api_server.url("/x/{invoice")})
        assert "does not close a placeholder" in refused(tool, api_server, rows(), {"url": api_server.url("/x/invoice}")})

    def test_all_rows_with_a_placeholder_is_refused(self, tool: Any, api_server: Any) -> None:
        config = {"url": api_server.url("/x/{invoice}"), "send": "all_rows"}
        assert "cannot hold a column placeholder; it holds {invoice}" in refused(tool, api_server, rows(), config)

    def test_wrap_in_without_all_rows_is_refused_and_with_it_is_not(self, tool: Any, api_server: Any) -> None:
        config = {"url": api_server.url("/x"), "wrap_in": "items"}
        assert "'wrap_in' works only with send: all_rows" in refused(tool, api_server, rows(), config)
        tool.validate_config({**_filled(tool), "url": api_server.url("/x"), "wrap_in": "items", "send": "all_rows"})

    def test_a_column_named_twice_is_refused(self, tool: Any, api_server: Any) -> None:
        config = {"url": api_server.url("/x"), "columns": ["amount", "invoice", "amount"]}
        assert "names amount more than once" in refused(tool, api_server, rows(), config)

    @pytest.mark.parametrize("name", ["Content-Type", "content-length"])
    def test_a_header_the_tool_sets_is_refused(self, tool: Any, api_server: Any, name: str) -> None:
        plain = {"url": api_server.url("/x"), "headers": [{"name": name, "value": "text/plain"}]}
        assert "sets itself" in refused(tool, api_server, rows(), plain)
        secret = {"url": api_server.url("/x"), "header_from": [{"name": name, "env": "SOME_VALUE"}]}
        assert "sets itself" in refused(tool, api_server, rows(), secret)

    def test_another_header_is_sent(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", {})
        run(tool, rows(1), {"url": api_server.url("/x"), "headers": [{"name": "X-Batch", "value": "2026-01"}]})
        assert api_server.requests[0][2]["X-Batch"] == "2026-01"

    @pytest.mark.parametrize(
        ("field", "value", "words"),
        [
            ("max_requests", 0, "'max_requests' must be at least 1"),
            ("retries", -1, "'retries' must be at least 0"),
            ("timeout", 0, "'timeout' must be more than 0"),
            ("max_wait", 0, "'max_wait' must be more than 0"),
        ],
    )
    def test_a_bound_out_of_range_is_refused(self, tool: Any, api_server: Any, field: str, value: Any, words: str) -> None:
        assert words in refused(tool, api_server, rows(), {"url": api_server.url("/x"), field: value})


def _filled(tool: Any) -> dict[str, Any]:
    """Every setting at its default, as the boundary hands validate_config."""
    return {name: field.default for name, field in tool.config_template().items()}


class TestTheColumns:
    @pytest.mark.parametrize("count", [0, 3])
    def test_a_placeholder_column_not_on_the_input_is_refused_with_or_without_rows(
        self, tool: Any, api_server: Any, count: int
    ) -> None:
        config = {"url": api_server.url("/x/{invoice_id}"), "allow_empty": True}
        message = refused(tool, api_server, rows(count), config)
        assert "config field 'url' names column(s) invoice_id that are not on input port 'rows'" in message

    def test_a_placeholder_column_from_url_path_is_named_by_url_path(
        self, tool: Any, api_server: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("API_URL", api_server.url())
        config = {"url_from": "API_URL", "url_path": "x/{invoice_id}"}
        assert "config field 'url_path' names column(s) invoice_id" in refused(tool, api_server, rows(), config)

    @pytest.mark.parametrize("count", [0, 3])
    def test_a_columns_entry_not_on_the_input_is_refused(self, tool: Any, api_server: Any, count: int) -> None:
        config = {"url": api_server.url("/x"), "columns": ["amount", "partner"], "allow_empty": True}
        assert "config field 'columns' names column(s) partner" in refused(tool, api_server, rows(count), config)

    @pytest.mark.parametrize(
        ("series", "kind"),
        [
            (pl.Series("extra", [["a"], ["b"]]), "List"),
            (pl.Series("extra", [{"a": 1}, {"a": 2}]), "Struct"),
            (pl.Series("extra", [b"a", b"b"]), "Binary"),
            (pl.Series("extra", [dt.timedelta(days=1), dt.timedelta(days=2)]), "Duration"),
        ],
    )
    @pytest.mark.parametrize("count", [0, 2])
    def test_a_type_with_no_json_form_is_refused_with_or_without_rows(
        self, tool: Any, api_server: Any, series: pl.Series, kind: str, count: int
    ) -> None:
        frame = rows(2).with_columns(series).head(count)
        message = refused(tool, api_server, frame, {"url": api_server.url("/x"), "allow_empty": True})
        assert f"cannot put column 'extra' in the body: its type, {kind}" in message

    def test_left_out_with_columns_the_rest_is_sent(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", {})
        frame = rows(1).with_columns(pl.Series("extra", [["a"]]))
        run(tool, frame, {"url": api_server.url("/x"), "columns": ["invoice", "amount"]})
        assert api_server.requests[0][3] == b'{"invoice":"INV-1","amount":10}'

    def test_a_placeholder_column_with_no_json_form_is_refused(self, tool: Any, api_server: Any) -> None:
        frame = rows(2).with_columns(pl.Series("extra", [["a"], ["b"]]))
        config = {"url": api_server.url("/x/{extra}"), "columns": ["amount"]}
        assert "cannot put column 'extra' in the address" in refused(tool, api_server, frame, config)

    def test_a_placeholder_column_of_only_nulls_is_refused(self, tool: Any, api_server: Any) -> None:
        frame = rows(2).with_columns(pl.lit(None).alias("id"))
        config = {"url": api_server.url("/x/{id}"), "columns": ["amount"]}
        assert "holds only nulls (type Null)" in refused(tool, api_server, frame, config)


class TestTheValues:
    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_a_null_or_blank_placeholder_on_row_3_is_refused_and_rows_1_and_2_are_not_sent(
        self, tool: Any, api_server: Any, value: str | None
    ) -> None:
        api_server.answer("/x/INV-1", {})
        frame = rows().with_columns(
            pl.when(pl.int_range(pl.len()) == 2).then(pl.lit(value, dtype=pl.String)).otherwise(pl.col("invoice")).alias("invoice")
        )
        message = refused(tool, api_server, frame, {"url": api_server.url("/x/{invoice}")}, DataError)
        assert "fills {invoice} in 'url' from column 'invoice', which is null or blank in rows 3;" in message
        assert "1 of 5 row(s) offend" in message

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_a_nan_or_infinity_is_refused_naming_the_row(self, tool: Any, api_server: Any, value: float) -> None:
        frame = pl.DataFrame({"amount": [1.5, 2.5, value]})
        message = refused(tool, api_server, frame, {"url": api_server.url("/x")}, DataError)
        assert "cannot send column 'amount': it holds NaN or infinity" in message
        assert "rows 3" in message

    def test_a_finite_float_is_sent(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", {})
        run(tool, pl.DataFrame({"amount": [1.5]}), {"url": api_server.url("/x")})
        assert api_server.requests[0][3] == b'{"amount":1.5}'

    def test_no_rows_is_refused_unless_allowed(self, tool: Any, api_server: Any) -> None:
        message = refused(tool, api_server, rows(0), {"url": api_server.url("/x")}, DataError)
        assert "refuses an empty frame on 'rows': there is nothing to send" in message
        assert run(tool, rows(0), {"url": api_server.url("/x"), "allow_empty": True})["responses"].height == 0


class TestMaxRequests:
    def test_more_rows_than_max_requests_is_refused_before_any_is_sent(self, tool: Any, api_server: Any) -> None:
        message = refused(tool, api_server, rows(3), {"url": api_server.url("/x"), "max_requests": 2})
        assert "would send 3 requests, one per row, more than max_requests (2). Nothing was sent" in message

    def test_exactly_max_requests_rows_are_sent(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", {})
        run(tool, rows(2), {"url": api_server.url("/x"), "max_requests": 2})
        assert len(api_server.requests) == 2

    def test_all_rows_makes_one_request_whatever_max_requests(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", {})
        run(tool, rows(3), {"url": api_server.url("/x"), "max_requests": 1, "send": "all_rows"})
        assert len(api_server.requests) == 1

    def test_the_default_is_documented(self, tool: Any) -> None:
        assert tool.config_template()["max_requests"].default == 10000
        assert any("(10,000 unless set)" in note for note in tool.help().notes)


class TestTheEnvironment:
    def test_url_from_not_set_is_refused(self, tool: Any, api_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("API_URL", raising=False)
        message = refused(tool, api_server, rows(), {"url_from": "API_URL", "url_path": "x"})
        assert "environment variable 'API_URL', named in 'url_from', is not set" in message

    def test_url_from_holding_plain_http_to_another_host_is_refused(
        self, tool: Any, api_server: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("API_URL", "http://api.example.com")
        assert "plain http:// address" in refused(tool, api_server, rows(), {"url_from": "API_URL", "url_path": "x"})

    @pytest.mark.parametrize(
        ("auth", "field"),
        [
            ({"kind": "bearer", "token_from": "MISSING_TOKEN"}, "auth.token_from"),
            ({"kind": "basic", "username_from": "MISSING_USER", "password_from": "MISSING_PASSWORD"}, "auth.username_from"),
            (
                {
                    "kind": "oauth2_client_credentials",
                    "token_url": "https://login.example.com/token",
                    "client_id_from": "MISSING_ID",
                    "client_secret_from": "MISSING_SECRET",
                },
                "auth.client_id_from",
            ),
        ],
    )
    def test_an_auth_variable_not_set_is_refused(
        self, tool: Any, api_server: Any, monkeypatch: pytest.MonkeyPatch, auth: dict[str, str], field: str
    ) -> None:
        for name in ("MISSING_TOKEN", "MISSING_USER", "MISSING_PASSWORD", "MISSING_ID", "MISSING_SECRET"):
            monkeypatch.delenv(name, raising=False)
        message = refused(tool, api_server, rows(), {"url": api_server.url("/x"), "auth": auth})
        assert f"named in {field!r}, is not set" in message

    def test_a_header_from_variable_not_set_is_refused(self, tool: Any, api_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("MISSING_KEY", raising=False)
        config = {"url": api_server.url("/x"), "header_from": [{"name": "X-Api-Key", "env": "MISSING_KEY"}]}
        assert "named in 'header_from[0].env', is not set" in refused(tool, api_server, rows(), config)

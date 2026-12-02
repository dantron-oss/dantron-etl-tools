"""Tests for put_api: it sends PUT, and asks again after a server failure where post_api does not.

Every request goes to a server on this computer; no test waits, because the wait is replaced. The
rules pinned here, each with its mirror:

- put_api sends PUT and post_api sends POST, to the same addresses with the same bodies.
- 429 and 503 are sent again by both tools. 500, 502 and 504 are sent again by put_api and never by
  post_api, which stops after one request. A 404 is never sent again by either.
- The wait is what Retry-After says, or 1, 2, 4 seconds without it. Retries used up stops the run
  'after N tries'; retries: 0 sends once. A Retry-After longer than max_wait is a failed request,
  with no request after it; under on_error: record the next row is still sent.
- No answer at all (the server cannot be reached) is never sent again, by either tool.
"""

import socket
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools import _http
from dantron_etl.tools.post_api import PostApi
from dantron_etl.tools.put_api import PutApi


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []
    monkeypatch.setattr(_http, "sleep", waited.append)
    return waited


def one_row() -> pl.DataFrame:
    return pl.DataFrame({"invoice": ["INV-1"], "partner": ["Partner A"]})


def run(tool: Any, config: dict[str, Any], frame: pl.DataFrame | None = None) -> Ports:
    return run_tool(tool, Ports({"rows": one_row() if frame is None else frame}), config)


class TestTheMethod:
    def test_put_api_sends_put_and_post_api_sends_post(self, api_server: Any) -> None:
        api_server.answer("/invoices/INV-1", {"updated": True})
        put = run(PutApi(), {"url": api_server.url("/invoices/{invoice}")})
        post = run(PostApi(), {"url": api_server.url("/invoices/{invoice}")})
        assert [(method, path, body) for method, path, _, body in api_server.requests] == [
            ("PUT", "/invoices/INV-1", b'{"invoice":"INV-1","partner":"Partner A"}'),
            ("POST", "/invoices/INV-1", b'{"invoice":"INV-1","partner":"Partner A"}'),
        ]
        assert put["responses"]["method"].to_list() == ["PUT"]
        assert post["responses"]["method"].to_list() == ["POST"]


class TestRetries:
    @pytest.mark.parametrize("tool", [PostApi(), PutApi()], ids=["post_api", "put_api"])
    @pytest.mark.parametrize("status", [429, 503])
    def test_both_send_again_after_429_and_503(self, api_server: Any, waits: list[float], tool: Any, status: int) -> None:
        api_server.answer("/x", {"busy": True}, status=status)
        api_server.answer("/x", {"done": True}, status=201)
        result = run(tool, {"url": api_server.url("/x")})
        assert len(api_server.requests) == 2
        assert waits == [1.0]
        assert result["responses"].select("status", "ok").row(0) == (201, True)

    @pytest.mark.parametrize("status", [500, 502, 504])
    def test_put_api_sends_again_after_a_server_failure(self, api_server: Any, waits: list[float], status: int) -> None:
        api_server.answer("/x", {"failed": True}, status=status)
        api_server.answer("/x", {"done": True})
        result = run(PutApi(), {"url": api_server.url("/x")})
        assert len(api_server.requests) == 2
        assert result["responses"]["ok"].to_list() == [True]

    @pytest.mark.parametrize("status", [500, 502, 504])
    def test_post_api_never_sends_again_after_a_server_failure(
        self, api_server: Any, waits: list[float], status: int
    ) -> None:
        api_server.answer("/x", {"failed": True}, status=status)
        api_server.answer("/x", {"done": True})
        with pytest.raises(ConfigError, match=rf"failed with HTTP {status} "):
            run(PostApi(), {"url": api_server.url("/x")})
        assert len(api_server.requests) == 1
        assert waits == []

    @pytest.mark.parametrize("tool", [PostApi(), PutApi()], ids=["post_api", "put_api"])
    def test_a_404_is_never_sent_again(self, api_server: Any, waits: list[float], tool: Any) -> None:
        api_server.answer("/x", {"error": "not here"}, status=404)
        result = run(tool, {"url": api_server.url("/x"), "on_error": "record"})
        assert len(api_server.requests) == 1
        assert result["responses"]["error"].to_list() == ["HTTP 404 Not Found"]

    def test_the_wait_follows_retry_after_or_doubles(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", {}, status=503, headers={"Retry-After": "7"})
        api_server.answer("/x", {}, status=503)
        api_server.answer("/x", {}, status=503)
        api_server.answer("/x", {}, status=200)
        run(PutApi(), {"url": api_server.url("/x")})
        assert waits == [7.0, 2.0, 4.0]

    def test_retries_used_up_stops_after_every_try(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", {"busy": True}, status=503)
        with pytest.raises(ConfigError, match=r"failed with HTTP 503 Service Unavailable after 3 tries"):
            run(PostApi(), {"url": api_server.url("/x"), "retries": 2})
        assert len(api_server.requests) == 3

    def test_retries_zero_sends_once(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", {"busy": True}, status=503)
        with pytest.raises(ConfigError, match=r"failed with HTTP 503 Service Unavailable: "):
            run(PutApi(), {"url": api_server.url("/x"), "retries": 0})
        assert len(api_server.requests) == 1

    def test_a_wait_longer_than_max_wait_is_a_failed_request(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/invoices/INV-1", {}, status=429, headers={"Retry-After": "120"})
        api_server.answer("/invoices/INV-2", {})
        frame = pl.DataFrame({"invoice": ["INV-1", "INV-2"]})
        config = {"url": api_server.url("/invoices/{invoice}"), "on_error": "record", "max_wait": 60}
        result = run(PostApi(), config, frame)
        assert [path for _, path, _, _ in api_server.requests] == ["/invoices/INV-1", "/invoices/INV-2"]
        assert waits == []
        assert result["responses"]["ok"].to_list() == [False, True]
        assert result["responses"]["error"].to_list()[0] == (
            "HTTP 429 Too Many Requests: the server asked to wait 120 seconds, more than max_wait (60)"
        )

    @pytest.mark.parametrize("tool", [PostApi(), PutApi()], ids=["post_api", "put_api"])
    def test_no_answer_is_never_sent_again(self, waits: list[float], tool: Any) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        result = run(tool, {"url": f"http://127.0.0.1:{port}/x", "on_error": "record"})
        assert waits == []
        assert result["responses"]["error"].to_list()[0].startswith("no answer: ")

    def test_the_help_says_which_statuses_each_sends_again(self) -> None:
        assert PostApi().config_template()["retries"].description.endswith("after HTTP 429, 503.")
        assert PutApi().config_template()["retries"].description.endswith("after HTTP 429, 500, 502, 503, 504.")
        assert any("a second POST could add a second record" in note for note in PostApi().help().notes)
        assert any("(429) and a server failure (500, 502, 503, 504) are sent again" in n for n in PutApi().help().notes)

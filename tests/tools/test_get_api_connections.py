"""Tests for get_api's retry_on_connection_error: a lost connection may be asked again, for a GET only.

Every request goes to a server on this computer that drops the connection on the first tries, by
closing it or resetting it, then answers. The rules pinned here, each with its mirror:

- retry_on_connection_error: true asks a request whose connection was lost again, under 'retries',
  with the same waits as a 429 (1, 2, 4 seconds, never past max_wait). The mirror: left out or
  false, a lost connection stops the step at the first try, as before.
- A closed connection and a reset one both count. A name that does not resolve does not: it is a
  wrong address, and is never asked again.
- Drops and then an answer give the rows. The mirror: drops until the retries run out are refused,
  saying how many tries lost the connection and in how many tries, and naming 'retries'.
- Drops and server failures share one count; the refusal for the last failure says how many tries
  lost the connection. Drops and timeouts share one count too, and the refusal names both.
- It is refused with method: post, saying why. The mirror: with method get it loads. retry_on_timeout
  with a POST that reads still loads, as before.
- Only get_api has it: post_api and put_api never send again after a lost connection.
"""

import socket
import urllib.error
from typing import Any

import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools import _http
from dantron_etl.tools.get_api import GetApi
from dantron_etl.tools.post_api import PostApi
from dantron_etl.tools.put_api import PutApi


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []
    monkeypatch.setattr(_http, "sleep", waited.append)
    return waited


def run(config: dict[str, Any]) -> Ports:
    return run_tool(GetApi(), Ports({}), {"timeout": 10, **config})


def refused(config: dict[str, Any]) -> str:
    with pytest.raises(ConfigError) as caught:
        run(config)
    return str(caught.value)


DROPS = [pytest.param("close", id="closed"), pytest.param("reset", id="reset")]


class TestALostConnectionAskedAgain:
    @pytest.mark.parametrize("drop", DROPS)
    def test_drops_then_an_answer_give_the_rows(self, api_server: Any, waits: list[float], drop: str) -> None:
        api_server.answer("/x", drop=drop)
        api_server.answer("/x", drop=drop)
        api_server.answer("/x", [{"amount": 1234.56}])

        rows = run({"url": api_server.url("/x"), "retry_on_connection_error": True})["rows"]

        assert rows["amount"].to_list() == [1234.56]
        assert len(api_server.requests) == 3 and waits == [1.0, 2.0]

    @pytest.mark.parametrize("drop", DROPS)
    def test_the_mirror_left_out_a_lost_connection_stops_at_the_first_try(
        self, api_server: Any, waits: list[float], drop: str
    ) -> None:
        api_server.answer("/x", drop=drop)
        api_server.answer("/x", [{"amount": 1234.56}])

        message = refused({"url": api_server.url("/x")})

        assert message.startswith("get_api could not get page 1 from http://127.0.0.1:")
        assert len(api_server.requests) == 1 and waits == []

    def test_the_mirror_false_is_the_same_as_left_out(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", drop="close")
        api_server.answer("/x", [{"amount": 1234.56}])

        refused({"url": api_server.url("/x"), "retry_on_connection_error": False})

        assert len(api_server.requests) == 1 and waits == []

    def test_drops_until_the_retries_run_out_are_refused_with_the_count(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", drop="close")

        message = refused({"url": api_server.url("/x"), "retry_on_connection_error": True, "retries": 2})

        assert "the connection was lost 3 times in 3 tries, the last time: " in message
        assert "Raise 'retries' to ask more times" in message
        assert len(api_server.requests) == 3 and waits == [1.0, 2.0]

    def test_retries_zero_asks_once_even_when_set(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", drop="close")

        message = refused({"url": api_server.url("/x"), "retry_on_connection_error": True, "retries": 0})

        assert "the connection was lost 1 time in 1 try" in message
        assert len(api_server.requests) == 1 and waits == []

    def test_the_wait_never_passes_max_wait(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", drop="close")

        refused({"url": api_server.url("/x"), "retry_on_connection_error": True, "retries": 3, "max_wait": 1.5})

        assert waits == [1.0, 1.5, 1.5]

    def test_drops_and_server_failures_share_one_count(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", drop="reset")
        api_server.answer("/x", {"error": "busy"}, status=503)

        message = refused({"url": api_server.url("/x"), "retry_on_connection_error": True, "retries": 2})

        assert "HTTP 503" in message and "after 3 tries (1 of them lost the connection)" in message
        assert len(api_server.requests) == 3

    def test_drops_and_timeouts_share_one_count_and_the_refusal_names_both(
        self, api_server: Any, waits: list[float]
    ) -> None:
        api_server.answer("/x", drop="close")
        api_server.answer("/x", [{"amount": 1}], delay=1.5)

        config = {"url": api_server.url("/x"), "timeout": 0.3, "retries": 2}
        message = refused({**config, "retry_on_connection_error": True, "retry_on_timeout": True})

        assert "the connection was lost 1 time and it timed out 2 times in 3 tries" in message

    def test_a_server_failure_after_a_timeout_and_a_drop_names_both(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", drop="close")
        api_server.answer("/x", [{"amount": 1}], delay=1.5)
        api_server.answer("/x", {"error": "busy"}, status=503)

        config = {"url": api_server.url("/x"), "timeout": 0.3, "retries": 2}
        message = refused({**config, "retry_on_connection_error": True, "retry_on_timeout": True})

        assert "after 3 tries (1 of them timed out, 1 lost the connection)" in message


class TestOnlyALostConnection:
    @pytest.mark.parametrize(
        "error",
        [
            ConnectionResetError(),
            ConnectionAbortedError(),
            ConnectionRefusedError(),
            BrokenPipeError(),
            urllib.error.URLError(ConnectionResetError()),
            _http.http.client.RemoteDisconnected("closed"),
            _http.http.client.IncompleteRead(b"half"),
        ],
        ids=["reset", "aborted", "refused", "broken-pipe", "wrapped", "closed-without-answer", "cut-short"],
    )
    def test_each_lost_connection_counts(self, error: BaseException) -> None:
        assert _http.connection_lost(error)

    @pytest.mark.parametrize(
        "error",
        [
            urllib.error.URLError(socket.gaierror(-2, "Name or service not known")),
            socket.gaierror(-2, "Name or service not known"),
            TimeoutError(),
            urllib.error.URLError("no host"),
            ValueError("bad address"),
        ],
        ids=["wrapped-name", "name", "timeout", "text", "value"],
    )
    def test_the_mirror_a_name_that_does_not_resolve_and_other_failures_do_not(self, error: BaseException) -> None:
        assert not _http.connection_lost(error)

    def test_a_name_that_does_not_resolve_is_never_asked_again(
        self, waits: list[float], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tries: list[str] = []

        def unresolved(*args: Any, **kwargs: Any) -> Any:
            tries.append("asked")
            raise socket.gaierror(-2, "Name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", unresolved)
        message = refused({"url": "https://api.example.invalid/x", "retry_on_connection_error": True, "retries": 3})

        assert "Name or service not known" in message and "lost" not in message
        assert len(tries) == 1 and waits == []

    def test_a_refused_connection_is_asked_again(self, waits: list[float]) -> None:
        with socket.socket() as spare:
            spare.bind(("127.0.0.1", 0))
            port = spare.getsockname()[1]
        # A long timeout: Windows takes about two seconds to report a refused connection on this computer.
        config = {"url": f"http://127.0.0.1:{port}/x", "retry_on_connection_error": True, "retries": 2, "timeout": 20}
        message = refused(config)

        assert "the connection was lost 3 times in 3 tries" in message and waits == [1.0, 2.0]


class TestOnlyWithGet:
    def test_it_is_refused_with_a_post_saying_why(self, api_server: Any) -> None:
        config = {"url": api_server.url("/x"), "method": "post", "retry_on_connection_error": True}
        message = refused(config)

        assert "retry_on_connection_error only with method: get" in message
        assert "may already have been acted on" in message
        assert api_server.requests == []

    def test_the_mirror_with_a_get_it_loads(self, api_server: Any) -> None:
        api_server.answer("/x", [{"amount": 1}])
        assert run({"url": api_server.url("/x"), "method": "get", "retry_on_connection_error": True})["rows"].height == 1

    def test_retry_on_timeout_with_a_post_that_reads_still_loads(self, api_server: Any) -> None:
        api_server.answer("/x", [{"amount": 1}])
        config = {"url": api_server.url("/x"), "method": "post", "body": "{}", "retry_on_timeout": True}
        assert run(config)["rows"].height == 1

    def test_a_token_post_is_never_asked_again_after_a_lost_connection(self, api_server: Any, waits: list[float]) -> None:
        client = _http.Client(
            "get_api", timeout=10, retries=3, max_wait=60, secrets=_http.Secrets(), retry_on_connection_error=True
        )
        api_server.answer("/token", drop="close")
        with pytest.raises(ConfigError):
            client.post_form(api_server.url("/token"), {"grant_type": "client_credentials"}, {}, "a token")
        assert len(api_server.requests) == 1 and waits == []

    @pytest.mark.parametrize("tool", [PostApi(), PutApi()], ids=["post_api", "put_api"])
    def test_a_sending_tool_has_no_such_setting(self, tool: Any) -> None:
        assert "retry_on_connection_error" not in tool.config_template()

    def test_get_api_has_it_off_by_default(self) -> None:
        field = GetApi().config_template()["retry_on_connection_error"]
        assert (field.type, field.default) == ("boolean", False)

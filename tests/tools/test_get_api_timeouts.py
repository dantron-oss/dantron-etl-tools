"""Tests for get_api's retry_on_timeout: a request that times out may be asked again, and only by get_api.

Every request goes to a server on this computer that waits past a short timeout before it answers.
The rules pinned here, each with its mirror:

- retry_on_timeout: true asks a request that timed out again, under 'retries', with the same waits
  as a 429 (1, 2, 4 seconds, never past max_wait). The mirror: left out or false, a timeout stops
  the step at the first try, as before, naming the timeout.
- A timeout and then an answer gives the rows. The mirror: timeouts until the retries run out are
  refused, saying how many times it timed out and in how many tries, and naming 'timeout' and
  'retries'.
- It covers a GET and a POST that reads (method: post) alike.
- A mix of timeouts and server failures shares one count; the refusal for the last failure says how
  many of the tries timed out.
- A timeout is told apart from other failures, connecting or waiting: a refused connection is never
  asked again.
- post_api and put_api have no such setting, and refuse it: a send that timed out may have arrived.
- A replay calls nothing, so the setting changes nothing there.
"""

import json
import socket
import urllib.error
import urllib.request
from typing import Any

import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools import _http
from dantron_etl.tools.get_api import GetApi
from dantron_etl.tools.post_api import PostApi
from dantron_etl.tools.put_api import PutApi

#: How long the client waits for an answer, and how long a slow answer takes.
TIMEOUT = 0.3
SLOW = 1.5


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []
    monkeypatch.setattr(_http, "sleep", waited.append)
    return waited


def run(config: dict[str, Any]) -> Ports:
    return run_tool(GetApi(), Ports({}), {"timeout": TIMEOUT, **config})


def refused(config: dict[str, Any]) -> str:
    with pytest.raises(ConfigError) as caught:
        run(config)
    return str(caught.value)


METHODS = [
    pytest.param({}, "GET", id="get"),
    pytest.param({"method": "post", "body": '{"period": "2026-01"}'}, "POST", id="post-read"),
]


class TestATimeoutAskedAgain:
    @pytest.mark.parametrize(("method", "verb"), METHODS)
    def test_a_timeout_then_an_answer_gives_the_rows(
        self, api_server: Any, waits: list[float], method: dict[str, Any], verb: str
    ) -> None:
        api_server.answer("/x", [{"amount": 1}], delay=SLOW)
        api_server.answer("/x", [{"amount": 1234.56}])

        rows = run({"url": api_server.url("/x"), "retry_on_timeout": True, **method})["rows"]

        assert rows["amount"].to_list() == [1234.56]
        assert [one[0] for one in api_server.requests] == [verb, verb]
        assert waits == [1.0]

    @pytest.mark.parametrize(("method", "verb"), METHODS)
    def test_the_mirror_left_out_a_timeout_stops_at_the_first_try(
        self, api_server: Any, waits: list[float], method: dict[str, Any], verb: str
    ) -> None:
        api_server.answer("/x", [{"amount": 1}], delay=SLOW)
        api_server.answer("/x", [{"amount": 1234.56}])

        message = refused({"url": api_server.url("/x"), **method})

        assert f"no answer within {TIMEOUT:g} seconds (timeout)" in message
        assert len(api_server.requests) == 1 and waits == []

    def test_the_mirror_false_is_the_same_as_left_out(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", [{"amount": 1}], delay=SLOW)
        api_server.answer("/x", [{"amount": 1234.56}])

        message = refused({"url": api_server.url("/x"), "retry_on_timeout": False})

        assert "(timeout)" in message and len(api_server.requests) == 1 and waits == []

    @pytest.mark.parametrize(("method", "verb"), METHODS)
    def test_timeouts_until_the_retries_run_out_are_refused_with_the_count(
        self, api_server: Any, waits: list[float], method: dict[str, Any], verb: str
    ) -> None:
        api_server.answer("/x", [{"amount": 1}], delay=SLOW)

        message = refused({"url": api_server.url("/x"), "retry_on_timeout": True, "retries": 2, **method})

        assert "it timed out 3 times in 3 tries" in message
        assert f"waiting {TIMEOUT:g} seconds each time" in message
        assert "'timeout'" in message and "'retries'" in message
        assert len(api_server.requests) == 3 and waits == [1.0, 2.0]

    def test_retries_zero_asks_once_even_when_set(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", [{"amount": 1}], delay=SLOW)

        message = refused({"url": api_server.url("/x"), "retry_on_timeout": True, "retries": 0})

        assert "it timed out 1 time in 1 try" in message
        assert len(api_server.requests) == 1 and waits == []

    def test_the_wait_never_passes_max_wait(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", [{"amount": 1}], delay=SLOW)

        refused({"url": api_server.url("/x"), "retry_on_timeout": True, "retries": 3, "max_wait": 1.5})

        assert waits == [1.0, 1.5, 1.5]

    def test_timeouts_and_server_failures_share_one_count(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", [{"amount": 1}], delay=SLOW)
        api_server.answer("/x", {"error": "busy"}, status=503)

        message = refused({"url": api_server.url("/x"), "retry_on_timeout": True, "retries": 2})

        assert "HTTP 503" in message and "after 3 tries (1 of them timed out)" in message
        assert len(api_server.requests) == 3


class TestOnlyATimeout:
    def test_a_timeout_connecting_counts_and_another_failure_does_not(self) -> None:
        assert _http.timed_out(TimeoutError())
        assert _http.timed_out(urllib.error.URLError(TimeoutError("timed out")))
        assert not _http.timed_out(urllib.error.URLError(ConnectionRefusedError()))
        assert not _http.timed_out(urllib.error.URLError("no host"))

    def test_a_refused_connection_is_never_asked_again(self, waits: list[float]) -> None:
        with socket.socket() as spare:
            spare.bind(("127.0.0.1", 0))
            port = spare.getsockname()[1]
        # A long timeout: Windows takes about two seconds to report a refused connection on this computer.
        config = {"url": f"http://127.0.0.1:{port}/x", "retry_on_timeout": True, "retries": 3, "timeout": 20}
        message = refused(config)

        assert "timed out" not in message and waits == []


class TestOnlyGetApi:
    @pytest.mark.parametrize("tool", [PostApi(), PutApi()], ids=["post_api", "put_api"])
    def test_a_sending_tool_has_no_such_setting(self, tool: Any) -> None:
        assert "retry_on_timeout" not in tool.config_template()

    def test_get_api_has_it_off_by_default(self) -> None:
        field = GetApi().config_template()["retry_on_timeout"]
        assert (field.type, field.default) == ("boolean", False)


class TestLandingAndReplay:
    def test_a_timeout_lands_nothing_and_a_replay_calls_nothing(
        self, api_server: Any, waits: list[float], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api_server.answer("/x", [{"amount": 1}], delay=SLOW)
        api_server.answer("/x", [{"amount": 1234.56}])
        folder = tmp_path / "landed"
        config = {"url": api_server.url("/x"), "retry_on_timeout": True, "land_to": str(folder)}
        live = run(config)["rows"]
        landed = json.loads((folder / "manifest.json").read_bytes())

        def refuse(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("a replay opened a connection")

        monkeypatch.setattr(socket, "create_connection", refuse)
        monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)
        replay = {key: value for key, value in config.items() if key != "land_to"}
        replayed = run({**replay, "replay_from": str(folder)})["rows"]

        assert len(landed) == 1  # only the answer that came is landed
        assert replayed.equals(live) and len(api_server.requests) == 2

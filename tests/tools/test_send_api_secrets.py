"""Tests for post_api's and put_api's credentials: sent where named, never shown, never carried elsewhere.

Every request goes to a server on this computer, which here sends the secret straight back. The
rules pinned here, each with its mirror:

- auth bearer sends the token; basic sends the user name and password; oauth2_client_credentials
  asks token_url for a token first, then sends it; header_from sends its header. No auth sends no
  Authorization.
- A secret the server sends back appears nowhere: not in any cell of `responses` (where it reads
  '[hidden]') and not in the message under on_error: stop.
- A secret that straddles the point where an answer is cut leaves no part of itself behind, on
  `responses` or in a message: secrets are hidden before the answer is cut.
- A redirect is never followed, to the same host or another: the answer is a failed request that
  names where it pointed, and nothing is sent there.
"""

import base64
import socket
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools import _send_api
from dantron_etl.tools._http import BODY_SHOWN
from dantron_etl.tools.post_api import PostApi
from dantron_etl.tools.put_api import PutApi

TOKEN = "Zq8vT3pL9xW2kR"
PASSWORD = "Pw7nB4cX1mQ6"
CLIENT_SECRET = "Cs5hJ2gD8fK3"
ISSUED = "Is9tY6uE3rW1"
API_KEY = "Ak4wS7dF0gH2"
SECRETS = (TOKEN, PASSWORD, CLIENT_SECRET, ISSUED, API_KEY)


@pytest.fixture(params=[PostApi(), PutApi()], ids=lambda tool: tool.name)
def tool(request: pytest.FixtureRequest) -> Any:
    return request.param


@pytest.fixture(autouse=True)
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_TOKEN", TOKEN)
    monkeypatch.setenv("API_USER", "Example Payroll Inc")
    monkeypatch.setenv("API_PASSWORD", PASSWORD)
    monkeypatch.setenv("CLIENT_ID", "client-a")
    monkeypatch.setenv("CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("API_KEY", API_KEY)


def run(tool: Any, config: dict[str, Any], count: int = 2) -> Ports:
    frame = pl.DataFrame({"invoice": [f"INV-{n}" for n in range(1, count + 1)], "amount": [1] * count})
    return run_tool(tool, Ports({"rows": frame}), config)


def every_cell(frame: pl.DataFrame) -> str:
    return " ".join(str(value) for row in frame.rows() for value in row)


def leaks(text: str) -> list[str]:
    """Each secret, or any first six characters of one, found in ``text``."""
    return [secret for secret in SECRETS if secret[:6] in text]


def stopped(tool: Any, config: dict[str, Any]) -> str:
    with pytest.raises(ConfigError) as caught:
        run(tool, config)
    return str(caught.value)


BEARER = {"kind": "bearer", "token_from": "API_TOKEN"}
BASIC = {"kind": "basic", "username_from": "API_USER", "password_from": "API_PASSWORD"}


class TestCredentialsAreSent:
    def test_bearer_sends_the_token(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", {})
        run(tool, {"url": api_server.url("/x"), "auth": BEARER})
        assert {headers["Authorization"] for _, _, headers, _ in api_server.requests} == {f"Bearer {TOKEN}"}

    def test_no_auth_sends_no_authorization(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", {})
        run(tool, {"url": api_server.url("/x")})
        assert all("Authorization" not in headers for _, _, headers, _ in api_server.requests)

    def test_basic_sends_the_user_name_and_password(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", {})
        run(tool, {"url": api_server.url("/x"), "auth": BASIC})
        expected = base64.b64encode(f"Example Payroll Inc:{PASSWORD}".encode()).decode()
        assert api_server.requests[0][2]["Authorization"] == f"Basic {expected}"

    def test_oauth2_asks_for_a_token_once_then_sends_it(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/token", {"access_token": ISSUED, "token_type": "bearer"})
        api_server.answer("/x", {})
        auth = {
            "kind": "oauth2_client_credentials",
            "token_url": api_server.url("/token"),
            "client_id_from": "CLIENT_ID",
            "client_secret_from": "CLIENT_SECRET",
        }
        run(tool, {"url": api_server.url("/x"), "auth": auth})
        method = "PUT" if tool.name == "put_api" else "POST"
        assert [(sent, path) for sent, path, _, _ in api_server.requests] == [
            ("POST", "/token"),
            (method, "/x"),
            (method, "/x"),
        ]
        assert api_server.requests[1][2]["Authorization"] == f"Bearer {ISSUED}"

    def test_header_from_sends_its_header(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", {})
        run(tool, {"url": api_server.url("/x"), "header_from": [{"name": "X-Api-Key", "env": "API_KEY"}]})
        assert api_server.requests[0][2]["X-Api-Key"] == API_KEY


ECHOED = f'{{"saw": "Bearer {TOKEN}", "basic": "{PASSWORD}", "key": "{API_KEY}"}}'.encode()


class TestNothingSecretIsShown:
    def test_an_echoed_secret_is_hidden_on_responses(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", raw=ECHOED, status=201)
        api_server.answer("/x", raw=ECHOED, status=400)
        config = {
            "url": api_server.url("/x"),
            "auth": BEARER,
            "header_from": [{"name": "X-Api-Key", "env": "API_KEY"}],
            "on_error": "record",
        }
        frame = run(tool, config)["responses"]
        # The password is not one this step sent, so it is not a secret here and stays as the server wrote it.
        assert TOKEN[:6] not in every_cell(frame) and API_KEY[:6] not in every_cell(frame)
        assert frame["body"].to_list()[0] == '{"saw": "Bearer [hidden]", "basic": "' + PASSWORD + '", "key": "[hidden]"}'

    def test_an_echoed_password_is_hidden_on_responses_and_in_the_message(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", raw=ECHOED, status=201)
        api_server.answer("/x", raw=ECHOED, status=400)
        frame = run(tool, {"url": api_server.url("/x"), "auth": BASIC, "on_error": "record"})["responses"]
        assert PASSWORD not in every_cell(frame)
        api_server.answer("/y", raw=ECHOED, status=400)
        assert PASSWORD not in stopped(tool, {"url": api_server.url("/y"), "auth": BASIC})

    def test_an_echoed_secret_is_not_in_the_message(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", raw=ECHOED, status=400)
        message = stopped(tool, {"url": api_server.url("/x"), "auth": BEARER, "header_from": [{"name": "X-Api-Key", "env": "API_KEY"}]})
        assert "Bearer [hidden]" in message
        assert TOKEN[:6] not in message and API_KEY[:6] not in message

    def test_an_echoed_issued_token_is_hidden(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/token", {"access_token": ISSUED, "token_type": "bearer"})
        api_server.answer("/x", raw=f'{{"saw": "{ISSUED}"}}'.encode(), status=400)
        auth = {
            "kind": "oauth2_client_credentials",
            "token_url": api_server.url("/token"),
            "client_id_from": "CLIENT_ID",
            "client_secret_from": "CLIENT_SECRET",
        }
        frame = run(tool, {"url": api_server.url("/x"), "auth": auth, "on_error": "record"})["responses"]
        assert leaks(every_cell(frame)) == []
        assert leaks(stopped(tool, {"url": api_server.url("/x"), "auth": auth})) == []

    def test_a_secret_where_the_answer_is_cut_leaves_no_part_behind(self, tool: Any, api_server: Any) -> None:
        kept = b"x" * (_send_api.BODY_KEPT - 4) + TOKEN.encode() + b"tail"
        api_server.answer("/x", raw=kept)
        frame = run(tool, {"url": api_server.url("/x"), "auth": BEARER}, count=1)["responses"]
        assert frame["body"].to_list()[0] == "x" * (_send_api.BODY_KEPT - 4) + "[hid..."
        assert TOKEN[:4] not in every_cell(frame)

    def test_a_secret_where_the_message_is_cut_leaves_no_part_behind(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", raw=b"x" * (BODY_SHOWN - 4) + TOKEN.encode() + b"tail", status=400)
        message = stopped(tool, {"url": api_server.url("/x"), "auth": BEARER})
        assert TOKEN[:4] not in message


class TestNoRedirectIsFollowed:
    def test_a_redirect_to_the_same_host_is_a_failure_not_followed(self, tool: Any, api_server: Any) -> None:
        api_server.answer("/x", {}, status=302, headers={"Location": "/elsewhere"})
        api_server.answer("/elsewhere", {})
        frame = run(tool, {"url": api_server.url("/x"), "on_error": "record"}, count=1)["responses"]
        assert [path for _, path, _, _ in api_server.requests] == ["/x"]
        assert frame.select("status", "ok").row(0) == (302, False)
        assert frame["error"].to_list() == [
            f"HTTP 302 Found, a redirect to {api_server.url('/elsewhere')}; a sending step never follows a redirect"
        ]

    def test_a_redirect_to_another_host_is_a_failure_and_nothing_goes_there(self, tool: Any, api_server: Any) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        api_server.answer("/x", {}, status=307, headers={"Location": f"http://localhost:{port}/steal"})
        message = stopped(tool, {"url": api_server.url("/x"), "auth": BEARER})
        assert f"HTTP 307 Temporary Redirect, a redirect to http://localhost:{port}/steal" in message
        assert "no answer" not in message
        assert len(api_server.requests) == 1

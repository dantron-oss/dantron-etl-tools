"""Tests for get_api's addresses, credentials and retries: nothing secret leaks, nothing goes elsewhere.

Every request goes to a server on this computer. The rules pinned here, each with its mirror:

- Exactly one of 'url' and 'url_from'; 'url_path' only with 'url_from', and never holding '?'.
  'url_from' names an environment variable holding the start of the address; 'url_path' is added.
- https is required; plain http only to localhost; file:, ftp: and no scheme are refused, at load for
  'url' and before any request for the address in 'url_from'. An address with a user name or
  password is refused.
- auth kind none sends no Authorization; bearer sends the token; basic sends the user name and
  password; oauth2_client_credentials POSTs once to token_url, then GETs with the token. Each kind
  refuses a setting it does not use and a missing one it needs.
- header_from sends a secret header from the environment. A plain header carrying a credential
  (Authorization, Cookie) is refused; a header sent twice is refused.
- A variable that is not set, or empty, is refused naming it, before any request. A setting holding
  ':' is refused as another store; one that is not a variable name is refused without repeating it.
- No secret value appears in any refusal, even when the server echoes it back, and not even part of
  one when it straddles the point where the quoted body is cut.
- A redirect to the same host is followed; to another host it is refused.
- 429 and 503 are asked again after a wait (Retry-After, or 1, 2, 4 seconds); a wait over max_wait,
  retries used up, and retries: 0 are refused; a 404 is never asked again.
"""

import base64
from typing import Any

import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools import _http
from dantron_etl.tools.get_api import GetApi

TOKEN = "tok-5f1c9e0a7b"
PASSWORD = "pw-81d2c4e6f0"
CLIENT_SECRET = "cs-3a9b7c5d1e"
API_KEY = "key-0e2f4a6c8b"
ISSUED = "issued-7d5c3b1a9f"
SECRETS = (TOKEN, PASSWORD, CLIENT_SECRET, API_KEY, ISSUED)


@pytest.fixture
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_TOKEN", TOKEN)
    monkeypatch.setenv("API_USER", "Example Payroll Inc")
    monkeypatch.setenv("API_PASSWORD", PASSWORD)
    monkeypatch.setenv("CLIENT_ID", "client-a")
    monkeypatch.setenv("CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("API_KEY", API_KEY)


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []
    monkeypatch.setattr(_http, "sleep", waited.append)
    return waited


def run(config: dict[str, Any]) -> Ports:
    return run_tool(GetApi(), Ports({}), config)


def refused(config: dict[str, Any]) -> str:
    with pytest.raises(ConfigError) as caught:
        run(config)
    message = str(caught.value)
    for secret in SECRETS:
        assert secret not in message
    return message


def sent(server: Any, index: int = -1) -> dict[str, str]:
    return server.requests[index][2]


class TestTheAddress:
    def test_url_from_and_url_path_make_the_address(self, api_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("RATES_API_URL", api_server.url("/valet/"))
        api_server.answer("/valet/observations/FXUSDCAD/json?start_date=2026-01-01", [{"a": 1}])
        config = {
            "url_from": "RATES_API_URL",
            "url_path": "/observations/FXUSDCAD/json",
            "params": [{"name": "start_date", "value": "2026-01-01"}],
        }
        assert run(config)["rows"]["a"].to_list() == [1]

    def test_url_from_alone_is_the_whole_address(self, api_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("RATES_API_URL", api_server.url("/x"))
        api_server.answer("/x", [{"a": 1}])
        assert run({"url_from": "RATES_API_URL"})["rows"].height == 1

    @pytest.mark.parametrize(
        ("config", "expected"),
        [
            ({}, "exactly one of 'url' and 'url_from'"),
            ({"url": "https://example.com", "url_from": "X"}, "exactly one of 'url' and 'url_from'"),
            ({"url": "https://example.com", "url_path": "a"}, "'url_path' only with 'url_from'"),
            ({"url_from": "X", "url_path": "a?b=1"}, "give query parameters in 'params'"),
            ({"url": "http://example.com/x"}, "plain http:// address"),
            ({"url": "file:///etc/passwd"}, "the scheme 'file:'"),
            ({"url": "ftp://example.com/x"}, "the scheme 'ftp:'"),
            ({"url": "example.com/x"}, "no scheme"),
            ({"url": "https://user:secret@example.com/x"}, "user name or password before the host"),
            ({"url": "https:///x"}, "no host"),
        ],
    )
    def test_a_bad_address_is_refused_at_load(self, config: dict[str, Any], expected: str) -> None:
        message = refused(config)
        assert expected in message
        assert "secret" not in message.replace("secret header", "")

    @pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
    def test_plain_http_to_this_computer_passes_the_check(self, host: str) -> None:
        GetApi().validate_config({**_defaults(), "url": f"http://{host}:8000/x"})

    def test_an_unsafe_address_in_url_from_is_refused_before_any_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("RATES_API_URL", "http://example.com/x?key=abc")
        message = refused({"url_from": "RATES_API_URL"})
        assert "environment variable 'RATES_API_URL', named in 'url_from', holds a plain http://" in message
        assert "abc" not in message

    @pytest.mark.parametrize(("value", "expected"), [(None, "is not set"), ("", "is empty"), ("  ", "is empty")])
    def test_url_from_unset_or_empty_is_refused(self, monkeypatch: pytest.MonkeyPatch, value: Any, expected: str) -> None:
        monkeypatch.delenv("RATES_API_URL", raising=False)
        if value is not None:
            monkeypatch.setenv("RATES_API_URL", value)
        assert f"'RATES_API_URL', named in 'url_from', {expected}" in refused({"url_from": "RATES_API_URL"})


class TestAuth:
    def test_none_sends_no_authorization(self, api_server: Any, secrets: None) -> None:
        api_server.answer("/x", [{"a": 1}])
        run({"url": api_server.url("/x"), "auth": {"kind": "none"}})
        assert "Authorization" not in sent(api_server)

    def test_bearer_sends_the_token(self, api_server: Any, secrets: None) -> None:
        api_server.answer("/x", [{"a": 1}])
        run({"url": api_server.url("/x"), "auth": {"kind": "bearer", "token_from": "API_TOKEN"}})
        assert sent(api_server)["Authorization"] == f"Bearer {TOKEN}"

    def test_basic_sends_the_user_name_and_password(self, api_server: Any, secrets: None) -> None:
        api_server.answer("/x", [{"a": 1}])
        auth = {"kind": "basic", "username_from": "API_USER", "password_from": "API_PASSWORD"}
        run({"url": api_server.url("/x"), "auth": auth})
        expected = base64.b64encode(f"Example Payroll Inc:{PASSWORD}".encode()).decode()
        assert sent(api_server)["Authorization"] == f"Basic {expected}"

    def test_oauth2_posts_once_for_a_token_then_gets_with_it(self, api_server: Any, secrets: None) -> None:
        api_server.answer("/token", {"access_token": ISSUED, "token_type": "Bearer", "expires_in": 3600})
        api_server.answer("/x", [{"a": 1}])
        auth = {
            "kind": "oauth2_client_credentials",
            "token_url": api_server.url("/token"),
            "client_id_from": "CLIENT_ID",
            "client_secret_from": "CLIENT_SECRET",
            "scope": "read",
        }
        run({"url": api_server.url("/x"), "auth": auth})
        (post, post_target, post_headers, form), (get, get_target, get_headers, _) = api_server.requests
        assert (post, post_target, get, get_target) == ("POST", "/token", "GET", "/x")
        assert form == b"grant_type=client_credentials&scope=read"
        assert post_headers["Authorization"] == "Basic " + base64.b64encode(f"client-a:{CLIENT_SECRET}".encode()).decode()
        assert get_headers["Authorization"] == f"Bearer {ISSUED}"

    def test_an_oauth2_answer_without_a_token_is_refused(self, api_server: Any, secrets: None) -> None:
        api_server.answer("/token", {"error": "invalid_client"})
        auth = {"kind": "oauth2_client_credentials", "token_url": api_server.url("/token"), "client_id_from": "CLIENT_ID", "client_secret_from": "CLIENT_SECRET"}
        message = refused({"url": api_server.url("/x"), "auth": auth})
        assert "holds no 'access_token'; it holds: error" in message
        assert [method for method, *_ in api_server.requests] == ["POST"]

    def test_an_oauth2_token_that_is_not_bearer_is_refused(self, api_server: Any, secrets: None) -> None:
        api_server.answer("/token", {"access_token": ISSUED, "token_type": "mac"})
        auth = {"kind": "oauth2_client_credentials", "token_url": api_server.url("/token"), "client_id_from": "CLIENT_ID", "client_secret_from": "CLIENT_SECRET"}
        assert "token_type 'mac'" in refused({"url": api_server.url("/x"), "auth": auth})

    def test_an_oauth2_token_url_over_plain_http_elsewhere_is_refused(self) -> None:
        auth = {"kind": "oauth2_client_credentials", "token_url": "http://example.com/token", "client_id_from": "A", "client_secret_from": "B"}
        assert "'auth.token_url' holds a plain http://" in refused({"url": "https://example.com/x", "auth": auth})

    @pytest.mark.parametrize(
        ("auth", "expected"),
        [
            ({"kind": "bearer"}, "auth kind 'bearer' needs auth.token_from"),
            ({"kind": "basic", "username_from": "U"}, "needs auth.password_from"),
            ({"kind": "oauth2_client_credentials", "token_url": "https://a.example/t"}, "needs auth.client_id_from, auth.client_secret_from"),
            ({"kind": "none", "token_from": "API_TOKEN"}, "auth kind 'none' does not use auth.token_from"),
            ({"kind": "bearer", "token_from": "T", "password_from": "P"}, "does not use auth.password_from"),
            ({"kind": "bearer", "token_from": "T", "scope": "read"}, "does not use auth.scope"),
        ],
    )
    def test_a_setting_its_kind_needs_or_does_not_use_is_refused(self, auth: dict[str, Any], expected: str) -> None:
        assert expected in refused({"url": "https://example.com/x", "auth": auth})


class TestSecretsFromTheEnvironment:
    def test_header_from_sends_the_secret_header(self, api_server: Any, secrets: None) -> None:
        api_server.answer("/x", [{"a": 1}])
        run({"url": api_server.url("/x"), "header_from": [{"name": "X-Api-Key", "env": "API_KEY"}]})
        assert sent(api_server)["X-Api-Key"] == API_KEY

    @pytest.mark.parametrize(("value", "expected"), [(None, "is not set"), ("", "is empty"), ("a\nb", "holds a line break")])
    def test_a_token_variable_unset_empty_or_broken_is_refused_before_any_request(
        self, api_server: Any, monkeypatch: pytest.MonkeyPatch, value: Any, expected: str
    ) -> None:
        monkeypatch.delenv("API_TOKEN", raising=False)
        if value is not None:
            monkeypatch.setenv("API_TOKEN", value)
        message = refused({"url": api_server.url("/x"), "auth": {"kind": "bearer", "token_from": "API_TOKEN"}})
        assert f"environment variable 'API_TOKEN', named in 'auth.token_from', {expected}" in message
        assert api_server.requests == []

    def test_a_header_variable_unset_is_refused_naming_it(self, api_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("API_KEY", raising=False)
        message = refused({"url": api_server.url("/x"), "header_from": [{"name": "X-Api-Key", "env": "API_KEY"}]})
        assert "'API_KEY', named in 'header_from[0].env', is not set" in message

    @pytest.mark.parametrize("store", ["keychain:service/account", "aws-secretsmanager:name"])
    def test_another_store_is_refused_as_not_supported_yet(self, store: str) -> None:
        message = refused({"url": "https://example.com/x", "auth": {"kind": "bearer", "token_from": store}})
        assert "'auth.token_from' names a store other than an environment variable" in message
        assert "only environment variables are supported yet" in message

    def test_a_pasted_secret_is_refused_without_repeating_it(self) -> None:
        message = refused({"url": "https://example.com/x", "header_from": [{"name": "X-Api-Key", "env": API_KEY}]})
        assert "'header_from[0].env' must name an environment variable" in message
        assert API_KEY not in message

    @pytest.mark.parametrize("name", ["Authorization", "cookie", "Proxy-Authorization"])
    def test_a_plain_header_carrying_a_credential_is_refused(self, name: str) -> None:
        message = refused({"url": "https://example.com/x", "headers": [{"name": name, "value": f"Bearer {TOKEN}"}]})
        assert "carries a credential" in message

    def test_a_plain_header_that_carries_none_is_sent(self, api_server: Any) -> None:
        api_server.answer("/x", [{"a": 1}])
        run({"url": api_server.url("/x"), "headers": [{"name": "X-Region", "value": "North"}]})
        assert sent(api_server)["X-Region"] == "North"

    @pytest.mark.parametrize(
        ("config", "expected"),
        [
            ({"headers": [{"name": "X-A", "value": "1"}, {"name": "x-a", "value": "2"}]}, "header 'x-a' is sent twice"),
            ({"headers": [{"name": "X-A", "value": "1"}], "header_from": [{"name": "X-A", "env": "K"}]}, "sent twice"),
            (
                {"auth": {"kind": "bearer", "token_from": "T"}, "header_from": [{"name": "Authorization", "env": "K"}]},
                "header 'Authorization' is sent twice: by auth",
            ),
            ({"headers": [{"name": "X A", "value": "1"}]}, "is not a header name"),
            ({"headers": [{"name": "X-A", "value": "a\r\nX-B: 1"}]}, "holds a line break"),
        ],
    )
    def test_a_bad_header_is_refused(self, config: dict[str, Any], expected: str) -> None:
        assert expected in refused({"url": "https://example.com/x", **config})

    def test_an_authorization_header_from_the_environment_is_allowed_without_auth(self, api_server: Any, secrets: None) -> None:
        api_server.answer("/x", [{"a": 1}])
        run({"url": api_server.url("/x"), "header_from": [{"name": "Authorization", "env": "API_KEY"}]})
        assert sent(api_server)["Authorization"] == API_KEY

    def test_a_server_echoing_the_token_cannot_put_it_in_a_refusal(self, api_server: Any, secrets: None) -> None:
        api_server.answer("/x", {"error": f"bad token Bearer {TOKEN} for key {API_KEY}"}, status=401)
        config = {
            "url": api_server.url("/x"),
            "auth": {"kind": "bearer", "token_from": "API_TOKEN"},
            "header_from": [{"name": "X-Api-Key", "env": "API_KEY"}],
        }
        message = refused(config)
        assert "HTTP 401" in message and "bad token Bearer [hidden] for key [hidden]" in message

    @pytest.mark.parametrize("before", [_http.BODY_SHOWN - 5, _http.BODY_SHOWN - 1, _http.BODY_SHOWN - len(TOKEN)])
    def test_a_token_across_the_cut_leaves_no_part_of_itself(self, api_server: Any, secrets: None, before: int) -> None:
        body = b"x" * before + TOKEN.encode() + b"y" * 400
        api_server.answer("/x", raw=body, status=401)
        message = refused({"url": api_server.url("/x"), "auth": {"kind": "bearer", "token_from": "API_TOKEN"}})
        assert "HTTP 401" in message
        for size in range(4, len(TOKEN) + 1):
            assert all(TOKEN[start:start + size] not in message for start in range(len(TOKEN) - size + 1))

    def test_a_token_across_the_cut_of_an_answer_that_is_not_json_is_hidden(self, api_server: Any, secrets: None) -> None:
        body = b"x" * (_http.BODY_SHOWN - 5) + TOKEN.encode()
        api_server.answer("/x", raw=body)
        message = refused({"url": api_server.url("/x"), "auth": {"kind": "bearer", "token_from": "API_TOKEN"}})
        assert "not JSON" in message and TOKEN[:5] not in message

    def test_a_basic_password_echoed_encoded_is_hidden(self, api_server: Any, secrets: None) -> None:
        encoded = base64.b64encode(f"Example Payroll Inc:{PASSWORD}".encode()).decode()
        api_server.answer("/x", {"error": f"refused Basic {encoded}"}, status=403)
        auth = {"kind": "basic", "username_from": "API_USER", "password_from": "API_PASSWORD"}
        message = refused({"url": api_server.url("/x"), "auth": auth})
        assert encoded not in message and "refused Basic [hidden]" in message


class TestRedirects:
    def test_a_redirect_to_the_same_host_is_followed(self, api_server: Any, secrets: None) -> None:
        api_server.answer("/old", raw=b"", status=301, headers={"Location": "/new"})
        api_server.answer("/new", [{"a": 1}])
        result = run({"url": api_server.url("/old"), "auth": {"kind": "bearer", "token_from": "API_TOKEN"}})
        assert result["rows"]["a"].to_list() == [1]
        assert result.files_read[0].name == f"page 1: {api_server.url('/new')}"

    def test_a_redirect_to_another_host_is_refused(self, api_server: Any, secrets: None) -> None:
        api_server.answer("/old", raw=b"", status=302, headers={"Location": "http://localhost:1/steal"})
        message = refused({"url": api_server.url("/old"), "auth": {"kind": "bearer", "token_from": "API_TOKEN"}})
        assert "was redirected (302)" in message and "http://localhost:1/steal" in message and "not followed" in message
        assert len(api_server.requests) == 1


class TestRetries:
    def test_a_429_is_asked_again_after_retry_after(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", {"error": "slow down"}, status=429, headers={"Retry-After": "7"})
        api_server.answer("/x", [{"a": 1}])
        assert run({"url": api_server.url("/x")})["rows"]["a"].to_list() == [1]
        assert waits == [7.0]

    def test_a_503_without_retry_after_waits_one_then_two_seconds(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", {}, status=503)
        api_server.answer("/x", {}, status=503)
        api_server.answer("/x", [{"a": 1}])
        assert run({"url": api_server.url("/x")})["rows"].height == 1
        assert waits == [1.0, 2.0]

    def test_retries_used_up_are_refused_with_the_count(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", {"error": "busy"}, status=503)
        message = refused({"url": api_server.url("/x"), "retries": 2})
        assert "HTTP 503" in message and "after 3 tries" in message and "busy" in message
        assert waits == [1.0, 2.0] and len(api_server.requests) == 3

    def test_retries_zero_asks_once(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", {}, status=503)
        message = refused({"url": api_server.url("/x"), "retries": 0})
        assert "HTTP 503" in message and "tries" not in message
        assert waits == [] and len(api_server.requests) == 1

    def test_a_404_is_never_asked_again(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", {}, status=404)
        refused({"url": api_server.url("/x")})
        assert waits == [] and len(api_server.requests) == 1

    def test_a_wait_over_max_wait_is_refused(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", {}, status=429, headers={"Retry-After": "120"})
        message = refused({"url": api_server.url("/x"), "max_wait": 30})
        assert "asked to wait 120 seconds, more than max_wait (30)" in message
        assert waits == []

    def test_the_backoff_never_waits_past_max_wait(self, api_server: Any, waits: list[float]) -> None:
        api_server.answer("/x", {}, status=500)
        refused({"url": api_server.url("/x"), "retries": 3, "max_wait": 1.5})
        assert waits == [1.0, 1.5, 1.5]

    @pytest.mark.parametrize(("field", "value"), [("timeout", 0), ("max_wait", -1), ("retries", -1)])
    def test_a_bad_number_is_refused(self, field: str, value: Any) -> None:
        assert f"'{field}' must be" in refused({"url": "https://example.com/x", field: value})


def _defaults() -> dict[str, Any]:
    from dantron_etl.config import apply_defaults

    return apply_defaults(GetApi().config_template(), {})

"""Calling a web address safely, shared by the tools that call a web API.

What is here: the checks on an address (https, or plain http only to this computer), how an address
is shown in a message (its query values hidden), credentials read from environment variables, the
'auth' setting and the headers it sends, and the request itself with its bounded retries and its
refusals. A secret never appears in a message: every refusal is cleaned of the secret values before
it is raised.

A GET fetches data, and so does a POST of JSON to an address that answers a query. The other POST
asks a token address for a token, under 'auth: {kind: oauth2_client_credentials}'.

Why: docs/design/tools.md#get_api
"""

import base64
import datetime as dt
import email.utils
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from email.message import Message
from typing import Any, Final

from ..authoring import ConfigError, ConfigField, ToolError

#: The hosts a plain http:// address may name: this computer, where nothing travels over a network.
LOCAL_HOSTS: Final[frozenset[str]] = frozenset({"localhost", "127.0.0.1", "::1"})

AUTH_NONE: Final[str] = "none"
AUTH_BEARER: Final[str] = "bearer"
AUTH_BASIC: Final[str] = "basic"
AUTH_OAUTH2: Final[str] = "oauth2_client_credentials"
AUTH_KINDS: Final[tuple[str, ...]] = (AUTH_NONE, AUTH_BEARER, AUTH_BASIC, AUTH_OAUTH2)

# The settings each kind of 'auth' needs, and the ones it may also take.
_AUTH_NEEDS: Final[dict[str, tuple[str, ...]]] = {
    AUTH_NONE: (),
    AUTH_BEARER: ("token_from",),
    AUTH_BASIC: ("username_from", "password_from"),
    AUTH_OAUTH2: ("token_url", "client_id_from", "client_secret_from"),
}
_AUTH_MAY: Final[dict[str, tuple[str, ...]]] = {AUTH_OAUTH2: ("scope",)}
# The 'auth' settings that name an environment variable.
_AUTH_VARIABLES: Final[tuple[str, ...]] = (
    "token_from",
    "username_from",
    "password_from",
    "client_id_from",
    "client_secret_from",
)

_VARIABLE_NAME: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HEADER_NAME: Final[re.Pattern[str]] = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
# Headers that carry a credential, so their value may not be written in the pipeline file.
_CREDENTIAL_HEADERS: Final[frozenset[str]] = frozenset({"authorization", "proxy-authorization", "cookie"})
AUTHORIZATION: Final[str] = "Authorization"

#: The statuses worth asking again for: too many requests, and a server that failed or was busy.
RETRY_STATUSES: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504})
#: How much of a response body a refusal quotes.
BODY_SHOWN: Final[int] = 300
_HIDDEN: Final[str] = "[hidden]"
_USER_AGENT: Final[str] = "get_api"

#: How a retry waits. A test replaces it, so a retry is checked without waiting.
sleep: Callable[[float], None] = time.sleep


def auth_field() -> ConfigField:
    """The 'auth' setting: which kind of credentials to send, and the environment variables holding them."""
    return ConfigField(
        type="object",
        description="How to prove who is asking. Left out, nothing is sent. Every credential comes from an "
        "environment variable named here, never the value itself.",
        fields={
            "kind": ConfigField(
                type="string",
                description="'none', 'bearer' (a token), 'basic' (a user name and password) or "
                "'oauth2_client_credentials' (a client id and secret swapped for a token).",
                required=True,
                enum=AUTH_KINDS,
            ),
            "token_from": ConfigField(
                type="string",
                description="With 'bearer': the environment variable holding the token, such as 'API_TOKEN'.",
                non_empty=True,
            ),
            "username_from": ConfigField(
                type="string",
                description="With 'basic': the environment variable holding the user name.",
                non_empty=True,
            ),
            "password_from": ConfigField(
                type="string",
                description="With 'basic': the environment variable holding the password.",
                non_empty=True,
            ),
            "token_url": ConfigField(
                type="string",
                description="With 'oauth2_client_credentials': the address that hands out a token.",
                non_empty=True,
            ),
            "client_id_from": ConfigField(
                type="string",
                description="With 'oauth2_client_credentials': the environment variable holding the client id.",
                non_empty=True,
            ),
            "client_secret_from": ConfigField(
                type="string",
                description="With 'oauth2_client_credentials': the environment variable holding the client secret.",
                non_empty=True,
            ),
            "scope": ConfigField(
                type="string",
                description="With 'oauth2_client_credentials', if the token address needs it: the scope to ask for.",
                non_empty=True,
            ),
        },
    )


def check_variable_name(value: str, field: str) -> None:
    """Refuse a setting that should name an environment variable but holds something else.

    The value is not repeated: it may be the secret itself, pasted in by mistake.
    """
    if ":" in value:
        raise ConfigError(
            f"config field {field!r} names a store other than an environment variable; only environment "
            "variables are supported yet"
        )
    if not _VARIABLE_NAME.fullmatch(value):
        raise ConfigError(
            f"config field {field!r} must name an environment variable, such as 'API_TOKEN', not hold "
            "the value itself"
        )


def from_environment(name: str, field: str) -> str:
    """The value of the environment variable ``name``, which ``field`` named. Missing or empty is refused."""
    value = os.environ.get(name)
    if value is None:
        raise ConfigError(f"environment variable {name!r}, named in {field!r}, is not set")
    if value.strip() == "":
        raise ConfigError(f"environment variable {name!r}, named in {field!r}, is empty")
    if "\r" in value or "\n" in value:
        raise ConfigError(f"environment variable {name!r}, named in {field!r}, holds a line break")
    return value


def check_auth(auth: Mapping[str, Any] | None) -> None:
    """Refuse an 'auth' setting missing what its kind needs, or holding what its kind does not use."""
    if auth is None:
        return
    kind = auth["kind"]
    needs = _AUTH_NEEDS[kind]
    allowed = set(needs) | set(_AUTH_MAY.get(kind, ())) | {"kind"}
    missing = [name for name in needs if auth.get(name) is None]
    if missing:
        raise ConfigError(f"auth kind {kind!r} needs {', '.join(f'auth.{name}' for name in missing)}")
    extra = sorted(name for name in auth if name not in allowed and auth[name] is not None)
    if extra:
        raise ConfigError(
            f"auth kind {kind!r} does not use {', '.join(f'auth.{name}' for name in extra)}; "
            f"it takes {', '.join(f'auth.{name}' for name in needs) or 'nothing else'}"
        )
    for name in _AUTH_VARIABLES:
        if auth.get(name) is not None:
            check_variable_name(auth[name], f"auth.{name}")
    if auth.get("token_url") is not None:
        check_address(auth["token_url"], "config field 'auth.token_url'")


def check_headers(
    headers: Sequence[Mapping[str, Any]], header_from: Sequence[Mapping[str, Any]], auth: Mapping[str, Any] | None
) -> None:
    """Refuse a header name that is not a name, a header sent twice, and a credential written in the file."""
    seen: dict[str, str] = {}
    if auth is not None and auth["kind"] != AUTH_NONE:
        seen[AUTHORIZATION.casefold()] = "auth"
    for field, entries in (("headers", headers), ("header_from", header_from)):
        for index, entry in enumerate(entries):
            name = entry["name"]
            where = f"{field}[{index}].name"
            if not _HEADER_NAME.fullmatch(name):
                raise ConfigError(f"config field {where!r} holds {name!r}, which is not a header name")
            key = name.casefold()
            if key in seen:
                raise ConfigError(f"header {name!r} is sent twice: by {seen[key]} and by {field}[{index}]")
            seen[key] = f"{field}[{index}]"
            if field == "headers":
                if key in _CREDENTIAL_HEADERS:
                    raise ConfigError(
                        f"config field {where!r} names {name!r}, which carries a credential; its value may not "
                        "be written in the pipeline file. Use 'auth', or 'header_from' with an environment variable"
                    )
                value = entry["value"]
                if "\r" in value or "\n" in value:
                    raise ConfigError(f"config field 'headers[{index}].value' holds a line break")
            else:
                check_variable_name(entry["env"], f"header_from[{index}].env")


def check_address(url: str, where: str) -> urllib.parse.SplitResult:
    """Refuse an address that is not https (or http to this computer), or that carries a password.

    ``where`` names what held the address, such as "config field 'url'".
    """
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http"):
        what = f"the scheme {scheme + ':'!r}" if scheme else "no scheme"
        raise ConfigError(f"{where} must hold an https:// address; it has {what}")
    if "@" in parts.netloc:
        raise ConfigError(
            f"{where} holds a user name or password before the host; give credentials in "
            "'auth', from environment variables"
        )
    if not parts.hostname:
        raise ConfigError(f"{where} holds an address with no host: {shown(url)!r}")
    try:
        parts.port
    except ValueError:
        raise ConfigError(f"{where} holds an address whose port is not a number") from None
    if scheme == "http" and parts.hostname not in LOCAL_HOSTS:
        raise ConfigError(
            f"{where} holds a plain http:// address, {shown(url)!r}: it would send everything, "
            f"credentials included, unencrypted. Use https://; only {', '.join(sorted(LOCAL_HOSTS))} may use http://"
        )
    return parts


def shown(url: str) -> str:
    """``url`` as a message shows it: no user name or password, and every query value hidden."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    names = [name for name, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)]
    query = "&".join(f"{name}=..." for name in names)
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def same_place(one: str, other: str) -> bool:
    """Whether two addresses name the same scheme, host and port, so credentials may go to both."""
    first, second = urllib.parse.urlsplit(one), urllib.parse.urlsplit(other)
    return (first.scheme.lower(), first.hostname, _port(first)) == (second.scheme.lower(), second.hostname, _port(second))


def _port(parts: urllib.parse.SplitResult) -> int | None:
    try:
        return parts.port or {"https": 443, "http": 80}.get(parts.scheme.lower())
    except ValueError:
        return None


class Secrets:
    """The secret values one run sends, so every message can be cleaned of them before it is raised."""

    def __init__(self) -> None:
        self._values: list[str] = []

    def add(self, value: str) -> None:
        if value and value not in self._values:
            self._values.append(value)

    def clean(self, text: str) -> str:
        """``text`` with every secret value replaced by '[hidden]'."""
        for value in sorted(self._values, key=len, reverse=True):
            text = text.replace(value, _HIDDEN)
        return text

    def values(self) -> tuple[str, ...]:
        """The secret values, to hide them before a body is cut to length."""
        return tuple(self._values)

    def found_in(self, data: bytes) -> bool:
        """Whether any secret value appears in ``data``, as UTF-8 bytes, so it may not be saved anywhere."""
        return any(value.encode("utf-8") in data for value in self._values)


@dataclass(frozen=True)
class Response:
    """One answer: the address asked, its body, its headers, and its HTTP status."""

    url: str
    body: bytes
    headers: Message
    status: int = 200


class _Refused(Exception):
    """A redirect to another place, raised from inside urllib and turned into a refusal outside it."""


class _SamePlaceRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to the same scheme, host and port, so credentials never go anywhere else."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]  # noqa: ANN001, ANN201, PLR0913
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not same_place(req.full_url, target):
            raise _Refused(f"was redirected ({code}) from {shown(req.full_url)} to {shown(target)}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NotFollowed(Exception):
    """A redirect of a request that must not be sent again elsewhere, turned into a refusal outside urllib."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follow no redirect: urllib would send a redirected POST again as a GET, without its body."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]  # noqa: ANN001, ANN201, PLR0913
        target = urllib.parse.urljoin(req.full_url, newurl)
        raise _NotFollowed(f"was redirected ({code}) from {shown(req.full_url)} to {shown(target)}")


class RequestFailed(ConfigError):
    """The refusal for one request that got an error status, or no answer at all.

    It reads exactly as the plain refusal did, so a step that stops says the same as before. It also
    carries the parts get_api records under on_error: record. ``status`` is the HTTP status, or None
    when no answer came. ``url`` is the address as a message shows it, and ``reason`` what went
    wrong. Both are cleaned of every secret.
    """

    def __init__(self, message: str, *, status: int | None, url: str, reason: str) -> None:
        super().__init__(message)
        self.status = status
        self.url = url
        self.reason = reason


class Client:
    """Sends requests for one step: its timeout, its retries, and the secrets its messages must hide.

    ``retry_on_timeout`` counts a request that times out as one to ask again, under the same retries
    and waits as a 429. Only a tool that reads sets it: a send that timed out may have arrived.
    ``retry_on_connection_error`` does the same for a lost connection, and only for a GET: a POST
    whose connection was lost may already have been acted on.
    """

    def __init__(
        self,
        tool: str,
        *,
        timeout: float,
        retries: int,
        max_wait: float,
        secrets: Secrets,
        retry_on_timeout: bool = False,
        retry_on_connection_error: bool = False,
    ) -> None:
        self.tool = tool
        self.timeout = timeout
        self.retries = retries
        self.max_wait = max_wait
        self.secrets = secrets
        self.retry_on_timeout = retry_on_timeout
        self.retry_on_connection_error = retry_on_connection_error

    def refusal(self, text: str) -> ConfigError:
        """A refusal of ``text``, cleaned of every secret."""
        return ConfigError(self.secrets.clean(f"{self.tool} {text}"))

    def _no_answer(self, url: str, what: str, reason: str) -> RequestFailed:
        """The refusal for a request that got no answer: 'could not get <what> from <address>: <reason>'."""
        place, reason = self.secrets.clean(shown(url)), self.secrets.clean(reason)
        return RequestFailed(
            self.secrets.clean(f"{self.tool} could not get {what} from {place}: {reason}"), status=None, url=place, reason=reason
        )

    def get(self, url: str, headers: Mapping[str, str], what: str) -> Response:
        """GET ``url``. ``what`` names the request in a refusal, such as 'page 2'."""
        return self._send(url, headers, None, what)

    def post_form(self, url: str, form: Mapping[str, str], headers: Mapping[str, str], what: str) -> Response:
        """POST ``form`` to ``url``: used only to ask a token address for a token."""
        data = urllib.parse.urlencode(form).encode("ascii")
        sent = {**headers, "Content-Type": "application/x-www-form-urlencoded"}
        return self._send(url, sent, data, what)

    def post_json(self, url: str, body: bytes, headers: Mapping[str, str], what: str) -> Response:
        """POST ``body``, JSON text as bytes, to ``url``: a request that reads data, such as a saved query."""
        sent = {**headers, "Content-Type": "application/json"}
        return self._send(url, sent, body, what, follow_redirects=False)

    def _send(
        self, url: str, headers: Mapping[str, str], data: bytes | None, what: str, *, follow_redirects: bool = True
    ) -> Response:
        hostname = urllib.parse.urlsplit(url).hostname
        handlers: list[urllib.request.BaseHandler] = [_SamePlaceRedirect() if follow_redirects else _NoRedirect()]
        if hostname in LOCAL_HOSTS:
            handlers.append(urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        sent = {"Accept": "application/json", "User-Agent": _USER_AGENT, **headers}
        attempt = 0
        timeouts = 0
        drops = 0
        while True:
            request = urllib.request.Request(url, data=data, headers=sent, method="POST" if data is not None else "GET")
            try:
                with opener.open(request, timeout=self.timeout) as answer:
                    return Response(answer.geturl(), answer.read(), answer.headers, answer.status)
            except ToolError:
                raise
            except _NotFollowed as error:
                raise self.refusal(
                    f"{what} {error}. A query sent by POST is not followed to another address, because it would be "
                    "sent again as a GET without its body. Give the address it was redirected to"
                ) from None
            except _Refused as error:
                raise self.refusal(
                    f"{what} {error}, another place; it is not followed, so credentials stay with the address named"
                ) from None
            except urllib.error.HTTPError as error:
                if error.code in RETRY_STATUSES and attempt < self.retries:
                    self._wait(error, attempt, url, what)
                    attempt += 1
                    continue
                raise self._status_refusal(error, url, what, attempt, timeouts, drops) from None
            except (TimeoutError, urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
                timeout = timed_out(error)
                dropped = not timeout and connection_lost(error)
                # A lost connection is asked again only for a GET: a POST may already have been acted on.
                if (self.retry_on_timeout and timeout) or (self.retry_on_connection_error and dropped and data is None):
                    timeouts += timeout
                    drops += dropped
                    if attempt < self.retries:
                        sleep(min(2.0**attempt, self.max_wait))
                        attempt += 1
                        continue
                    raise self._no_answer(url, what, self._tries_lost(error, attempt, timeouts, drops)) from None
                reason = _reason(error, self.timeout)
                if timeout or dropped:
                    raise self._no_answer(url, what, reason) from None
                raise self.refusal(f"could not get {what} from {shown(url)}: {reason}") from None

    def _tries_lost(self, error: BaseException, attempt: int, timeouts: int, drops: int) -> str:
        """Why a request that was asked again still got no answer: how many tries timed out or lost the connection."""
        tries = f"{attempt + 1} tr{'y' if attempt == 0 else 'ies'}"
        if not drops:
            return (
                f"it timed out {timeouts} time{'' if timeouts == 1 else 's'} in {tries}, waiting {self.timeout:g} "
                "seconds each time. Raise 'timeout' to wait longer for each answer, or 'retries' to ask more times"
            )
        lost = f"the connection was lost {drops} time{'' if drops == 1 else 's'}"
        if timeouts:
            lost += f" and it timed out {timeouts} time{'' if timeouts == 1 else 's'}"
        return f"{lost} in {tries}, the last time: {_reason(error, self.timeout)}. Raise 'retries' to ask more times"

    def _wait(self, error: urllib.error.HTTPError, attempt: int, url: str, what: str) -> None:
        """Wait before asking again: as long as Retry-After says, or 1, 2, 4 ... seconds without it."""
        asked = _retry_after(error.headers.get("Retry-After") if error.headers else None)
        if asked is not None and asked > self.max_wait:
            raise self.refusal(
                f"got HTTP {error.code} for {what} from {shown(url)}, and the server asked to wait "
                f"{asked:g} seconds, more than max_wait ({self.max_wait:g}). Raise max_wait, or run again later"
            )
        sleep(asked if asked is not None else min(2.0**attempt, self.max_wait))

    def _status_refusal(
        self, error: urllib.error.HTTPError, url: str, what: str, attempts: int, timeouts: int = 0, drops: int = 0
    ) -> RequestFailed:
        try:
            body = error.read()
        except Exception:  # noqa: BLE001 - a body that cannot be read is simply not quoted
            body = b""
        tries = f" after {attempts + 1} tries" if attempts else ""
        if timeouts and drops:
            tries += f" ({timeouts} of them timed out, {drops} lost the connection)"
        elif timeouts:
            tries += f" ({timeouts} of them timed out)"
        elif drops:
            tries += f" ({drops} of them lost the connection)"
        answer = excerpt(body, self.secrets) or "(no body)"
        place = self.secrets.clean(shown(url))
        return RequestFailed(
            self.secrets.clean(f"{self.tool} got HTTP {error.code} {error.reason} for {what} from {place}{tries}: {answer}"),
            status=error.code,
            url=place,
            reason=self.secrets.clean(f"HTTP {error.code} {error.reason}{tries}: {answer}"),
        )


def excerpt(body: bytes, secrets: "Secrets | None" = None) -> str:
    """The start of a response body, as text, for a message.

    With ``secrets``, every secret value is hidden before the body is cut, so a secret that runs across
    the cut cannot leave its first characters behind where cleaning the message would no longer see them.
    """
    longest = max((len(value.encode("utf-8")) for value in secrets.values()), default=0) if secrets else 0
    text = body[:BODY_SHOWN + longest].decode("utf-8", errors="replace")
    if secrets is not None:
        text = secrets.clean(text)
    text = text[:BODY_SHOWN].replace("\r", " ").replace("\n", " ").strip()
    return text + ("..." if len(body) > BODY_SHOWN else "")


def timed_out(error: BaseException) -> bool:
    """Whether a failed request timed out, connecting or waiting for the answer."""
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, BaseException):
        error = error.reason
    return isinstance(error, TimeoutError)


def connection_lost(error: BaseException) -> bool:
    """Whether a failed request lost its connection: reset, aborted, refused, a broken pipe, or closed with no answer.

    A name that does not resolve is not a lost connection: it is a wrong address, and asking again
    will not change it.
    """
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, BaseException):
        error = error.reason
    # RemoteDisconnected, the server closing without an answer, is a ConnectionResetError too.
    return isinstance(error, ConnectionError | http.client.IncompleteRead)


def _reason(error: BaseException, timeout: float) -> str:
    """Why a request failed, in a few words."""
    if isinstance(error, urllib.error.URLError) and not isinstance(error.reason, str):
        error = error.reason if isinstance(error.reason, BaseException) else error
    if isinstance(error, TimeoutError):
        return f"no answer within {timeout:g} seconds (timeout)"
    if isinstance(error, urllib.error.URLError):
        return str(error.reason)
    return f"{type(error).__name__}: {error}"


def _retry_after(value: str | None) -> float | None:
    """The seconds a Retry-After header asks for, given as seconds or as a date; None when absent or unreadable."""
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return max(0.0, (when - dt.datetime.now(dt.timezone.utc)).total_seconds())


def credential_headers(
    client: Client, auth: Mapping[str, Any] | None, header_from: Sequence[Mapping[str, Any]]
) -> dict[str, str]:
    """The headers carrying credentials, read from the environment. Each secret is added to the client's."""
    headers: dict[str, str] = {}
    for index, entry in enumerate(header_from):
        value = from_environment(entry["env"], f"header_from[{index}].env")
        client.secrets.add(value)
        headers[entry["name"]] = value
    kind = AUTH_NONE if auth is None else auth["kind"]
    if kind == AUTH_BEARER:
        token = from_environment(auth["token_from"], "auth.token_from")  # type: ignore[index]
        client.secrets.add(token)
        headers[AUTHORIZATION] = f"Bearer {token}"
    elif kind == AUTH_BASIC:
        user = from_environment(auth["username_from"], "auth.username_from")  # type: ignore[index]
        password = from_environment(auth["password_from"], "auth.password_from")  # type: ignore[index]
        client.secrets.add(password)
        headers[AUTHORIZATION] = _basic(client, user, password)
    elif kind == AUTH_OAUTH2:
        headers[AUTHORIZATION] = f"Bearer {_oauth2_token(client, auth)}"  # type: ignore[arg-type]
    return headers


def _basic(client: Client, user: str, password: str) -> str:
    encoded = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    client.secrets.add(encoded)
    return f"Basic {encoded}"


def _oauth2_token(client: Client, auth: Mapping[str, Any]) -> str:
    """Ask the token address for a token with the client id and secret, the one POST this module sends."""
    client_id = from_environment(auth["client_id_from"], "auth.client_id_from")
    secret = from_environment(auth["client_secret_from"], "auth.client_secret_from")
    client.secrets.add(secret)
    token_url = auth["token_url"]
    form = {"grant_type": "client_credentials"}
    if auth.get("scope") is not None:
        form["scope"] = auth["scope"]
    # RFC 6749 section 2.3.1: the id and secret are form-encoded, then sent as Basic credentials.
    header = _basic(client, urllib.parse.quote_plus(client_id), urllib.parse.quote_plus(secret))
    answer = client.post_form(token_url, form, {AUTHORIZATION: header}, "a token")
    try:
        document = json.loads(answer.body)
    except ValueError:
        raise client.refusal(
            f"asked {shown(token_url)} for a token and the answer is not JSON: {excerpt(answer.body, client.secrets)}"
        ) from None
    token = document.get("access_token") if isinstance(document, dict) else None
    if not isinstance(token, str) or not token:
        keys = ", ".join(sorted(document)) if isinstance(document, dict) else type(document).__name__
        raise client.refusal(
            f"asked {shown(token_url)} for a token and the answer holds no 'access_token'; it holds: {keys or 'nothing'}"
        )
    client.secrets.add(token)
    kind = document.get("token_type")
    if kind is not None and str(kind).casefold() != "bearer":
        raise client.refusal(
            f"asked {shown(token_url)} for a token and got token_type {kind!r}; only a bearer token can be sent"
        )
    return token

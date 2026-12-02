"""Sending rows to a web API that takes JSON, shared by post_api and put_api.

What is here: the settings both tools take, the checks made before the first request, how a row
becomes a JSON body and an address, the requests with their retries, the `responses` table, and the
small server the worked examples call. The two tools differ only in the method they send and in
which failures they ask again for.

Every value is turned into JSON text by polars, a column at a time, before the first request. Only
the requests themselves are made one at a time, because each is a separate call to the server.

Why: docs/design/tools.md#post_api-and-put_api
"""

import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import http.client
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField, DataError, Ports, require_columns, temporary_environment
from . import _http
from ._http import (
    LOCAL_HOSTS,
    RETRY_STATUSES,
    BODY_SHOWN,
    Client,
    Secrets,
    auth_field,
    check_address,
    check_auth,
    check_headers,
    check_variable_name,
    credential_headers,
    from_environment,
    shown,
)

INPUT_PORT: Final[str] = "rows"
RESPONSES_PORT: Final[str] = "responses"

PER_ROW: Final[str] = "per_row"
ALL_ROWS: Final[str] = "all_rows"
SEND_WAYS: Final[tuple[str, ...]] = (PER_ROW, ALL_ROWS)
STOP: Final[str] = "stop"
RECORD: Final[str] = "record"
ON_ERROR_WAYS: Final[tuple[str, ...]] = (STOP, RECORD)

#: How many characters of each answer the `responses` table keeps. A longer answer is cut and ends with '...'.
BODY_KEPT: Final[int] = 2000
# How much of an answer is read at most. Secrets are hidden in this before it is cut to BODY_KEPT.
_MOST_READ: Final[int] = 1 << 20

#: The columns of the `responses` table, one row per request.
RESPONSES_SCHEMA: Final[dict[str, pl.DataType]] = {
    "row": pl.Int64(),
    "method": pl.String(),
    "url": pl.String(),
    "status": pl.Int64(),
    "ok": pl.Boolean(),
    "body": pl.String(),
    "error": pl.String(),
}

# Headers the tool sets itself, so a step may not set them.
_OWN_HEADERS: Final[frozenset[str]] = frozenset({"content-type", "content-length"})
_PLACEHOLDER: Final[re.Pattern[str]] = re.compile(r"\{([^{}]*)\}")


@dataclass(frozen=True)
class Method:
    """One way of sending: the tool's name, the HTTP method, and the statuses worth asking again for."""

    tool: str
    name: str
    retry_statuses: frozenset[int]


#: A POST may create a record each time it arrives, so it is asked again only when the server says it did not take it.
POST: Final[Method] = Method("post_api", "POST", frozenset({429, 503}))
#: A PUT leaves the same result however often it arrives, so a server failure is asked again too.
PUT: Final[Method] = Method("put_api", "PUT", RETRY_STATUSES)


# ---------------------------------------------------------------------------
# The settings
# ---------------------------------------------------------------------------


def config_template(method: Method) -> dict[str, ConfigField]:
    """The settings post_api and put_api take."""
    name_value = {
        "name": ConfigField(type="string", description="The name.", required=True, non_empty=True),
        "value": ConfigField(type="string", description="The value, as text.", required=True),
    }
    asked_again = ", ".join(str(status) for status in sorted(method.retry_statuses))
    return {
        "url": ConfigField(
            type="string",
            description="The address to send to, starting https://. It may hold a column name in braces, such "
            "as '{invoice_id}', filled from each row. Give this or 'url_from'.",
            non_empty=True,
        ),
        "url_from": ConfigField(
            type="string",
            description="The environment variable holding the start of the address, such as 'INVOICES_API_URL', "
            "so one file works against a test and a live service. Give this or 'url'.",
            non_empty=True,
        ),
        "url_path": ConfigField(
            type="string",
            description="With 'url_from': the rest of the address, added after it, such as "
            "'invoices/{invoice_id}'. It may hold column names in braces.",
            non_empty=True,
        ),
        "send": ConfigField(
            type="string",
            description="'per_row' sends one request per row, its body that row. 'all_rows' sends one request "
            "whose body is the list of every row.",
            default=PER_ROW,
            enum=SEND_WAYS,
        ),
        "wrap_in": ConfigField(
            type="string",
            description="With send: all_rows: put the list of rows under this key, such as 'items', so the "
            "body is {\"items\": [...]}. Left out, the body is the list itself.",
            non_empty=True,
        ),
        "columns": ConfigField(
            type="array",
            description="The columns to put in each body, in this order. Left out, every column. A column used "
            "only in the address may be left out.",
            non_empty=True,
            items=ConfigField(type="string", description="One column name.", non_empty=True),
        ),
        "headers": ConfigField(
            type="array",
            description="Plain headers to send, each a name and a value. Never a credential.",
            items=ConfigField(type="object", description="One header.", fields=name_value),
        ),
        "header_from": ConfigField(
            type="array",
            description="Headers whose value is a secret, such as an API key, each read from an "
            "environment variable.",
            items=ConfigField(
                type="object",
                description="One header and the environment variable holding its value.",
                fields={
                    "name": ConfigField(
                        type="string", description="The header, such as 'X-Api-Key'.", required=True, non_empty=True
                    ),
                    "env": ConfigField(
                        type="string",
                        description="The environment variable holding its value.",
                        required=True,
                        non_empty=True,
                    ),
                },
            ),
        ),
        "auth": auth_field(),
        "on_error": ConfigField(
            type="string",
            description="What a failed request does. 'stop' stops the run at the first one. 'record' carries on "
            "and records it on `responses` with ok false.",
            default=STOP,
            enum=ON_ERROR_WAYS,
        ),
        "allow_empty": ConfigField(
            type="boolean",
            description="true: no rows is correct, so nothing is sent and `responses` is empty. Left out, no "
            "rows stops the run.",
            default=False,
        ),
        "max_requests": ConfigField(
            type="integer",
            description="The most requests one run makes, retries not counted. More rows than this with "
            "send: per_row stops the run before anything is sent; it never sends only some.",
            default=10000,
        ),
        "timeout": ConfigField(
            type="number",
            description="How many seconds to wait for each answer.",
            default=30,
        ),
        "retries": ConfigField(
            type="integer",
            description=f"How many times to send a request again after HTTP {asked_again}.",
            default=3,
        ),
        "max_wait": ConfigField(
            type="number",
            description="The longest wait in seconds before sending again. A server asking for longer is a "
            "failed request.",
            default=60,
        ),
    }


def validate_config(method: Method, config: Mapping[str, Any]) -> None:
    """Refuse an address set twice or not at all, a placeholder that cannot work, and settings that clash."""
    tool = method.tool
    url, url_from, url_path = config["url"], config["url_from"], config["url_path"]
    if (url is None) == (url_from is None):
        raise ConfigError(f"{tool} needs exactly one of 'url' and 'url_from'")
    if url is not None:
        if url_path is not None:
            raise ConfigError(f"{tool} takes 'url_path' only with 'url_from'; put the whole address in 'url'")
        _refuse_fragment(url, "url")
        _refuse_placeholder_in_host(url)
        check_address(url, "config field 'url'")
    else:
        check_variable_name(url_from, "url_from")
    if url_path is not None:
        _refuse_fragment(url_path, "url_path")
    names = placeholders(config)
    check_auth(config["auth"])
    headers, header_from = config["headers"] or [], config["header_from"] or []
    check_headers(headers, header_from, config["auth"])
    for field, entries in (("headers", headers), ("header_from", header_from)):
        for index, entry in enumerate(entries):
            if entry["name"].casefold() in _OWN_HEADERS:
                raise ConfigError(
                    f"config field '{field}[{index}].name' holds {entry['name']!r}, which {tool} sets itself: "
                    "the body is always JSON"
                )
    send = config["send"]
    if send == ALL_ROWS and names:
        raise ConfigError(
            f"{tool} with send: all_rows sends one request for every row, so its address cannot hold a column "
            f"placeholder; it holds {{{names[0]}}}. Use send: per_row, or take the placeholder out"
        )
    if config["wrap_in"] is not None and send != ALL_ROWS:
        raise ConfigError(
            f"config field 'wrap_in' works only with send: all_rows; with send: {send} each body is one row"
        )
    columns = config["columns"] or []
    repeated = sorted({name for name in columns if columns.count(name) > 1})
    if repeated:
        raise ConfigError(f"config field 'columns' names {', '.join(repeated)} more than once")
    for field, least in (("max_requests", 1), ("retries", 0)):
        if config[field] < least:
            raise ConfigError(f"config field {field!r} must be at least {least}, got {config[field]}")
    for field in ("timeout", "max_wait"):
        if not config[field] > 0:
            raise ConfigError(f"config field {field!r} must be more than 0 seconds, got {config[field]}")


def _refuse_fragment(text: str, field: str) -> None:
    if "#" in text:
        raise ConfigError(f"config field {field!r} holds '#', the start of a part of an address that is never sent")


def _refuse_placeholder_in_host(url: str) -> None:
    """Refuse a placeholder before the path: the host is fixed, so credentials go only where the file says."""
    parts = urllib.parse.urlsplit(url)
    if "{" in parts.scheme + parts.netloc or "}" in parts.scheme + parts.netloc:
        raise ConfigError(
            f"config field 'url' holds a placeholder in its host, {parts.netloc!r}. A column may fill only the "
            "path or the query, so credentials go only to the host the file names"
        )


def placeholders(config: Mapping[str, Any]) -> list[str]:
    """The column names the address holds in braces, each once, in the order written."""
    field = "url" if config["url"] is not None else "url_path"
    text = config[field]
    if text is None:
        return []
    names: list[str] = []
    for match in _PLACEHOLDER.finditer(text):
        name = match.group(1)
        if not name.strip():
            raise ConfigError(f"config field {field!r} holds an empty placeholder '{{{name}}}'; name a column in it")
        if name not in names:
            names.append(name)
    left = _PLACEHOLDER.sub("", text)
    if "{" in left or "}" in left:
        raise ConfigError(
            f"config field {field!r} holds a brace that does not close a placeholder: {text!r}. A placeholder "
            "is a column name in braces, such as '{invoice_id}'"
        )
    return names


def _placeholder_field(config: Mapping[str, Any]) -> str:
    return "url" if config["url"] is not None else "url_path"


# ---------------------------------------------------------------------------
# The checks against the rows' columns, before any request
# ---------------------------------------------------------------------------


def body_columns(frame: pl.DataFrame, config: Mapping[str, Any]) -> list[str]:
    """The columns each body holds, in order."""
    return list(config["columns"]) if config["columns"] is not None else list(frame.columns)


def validate_inputs(method: Method, inputs: Ports, config: Mapping[str, Any]) -> None:
    """Refuse what the columns, the row count or the environment make impossible, before any request."""
    tool = method.tool
    frame = inputs[INPUT_PORT]
    _base_address(config)
    for index, entry in enumerate(config["header_from"] or []):
        from_environment(entry["env"], f"header_from[{index}].env")
    auth = config["auth"]
    if auth is not None:
        for name in ("token_from", "username_from", "password_from", "client_id_from", "client_secret_from"):
            if auth.get(name) is not None:
                from_environment(auth[name], f"auth.{name}")
    names = placeholders(config)
    require_columns(frame, names, _placeholder_field(config), INPUT_PORT)
    if config["columns"] is not None:
        require_columns(frame, config["columns"], "columns", INPUT_PORT)
    for name in body_columns(frame, config):
        _json_form(tool, name, frame.schema[name], "the body")
    for name in names:
        dtype = frame.schema[name]
        _json_form(tool, name, dtype, "the address")
        if dtype == pl.Null:
            raise ConfigError(
                f"{tool} fills the address from column {name!r}, which holds only nulls (type Null); an address "
                "needs a value in every row"
            )
    if frame.height == 0 and not config["allow_empty"]:
        raise DataError(
            f"{tool} refuses an empty frame on {INPUT_PORT!r}: there is nothing to send. Set allow_empty: true if "
            "no rows is correct",
            offending=frame,
            total=0,
        )
    if config["send"] == PER_ROW and frame.height > config["max_requests"]:
        raise ConfigError(
            f"{tool} would send {frame.height:,} requests, one per row, more than max_requests "
            f"({config['max_requests']:,}). Nothing was sent. Raise max_requests, or send fewer rows; it never "
            "sends only some"
        )


def _json_form(tool: str, name: str, dtype: pl.DataType, where: str) -> None:
    """Refuse a column whose values have no plain JSON form, naming it and its type."""
    if _token(name, dtype) is None:
        raise ConfigError(
            f"{tool} cannot put column {name!r} in {where}: its type, {dtype}, has no plain JSON form. Text, "
            "whole numbers, decimals, true/false, dates, times and nulls can be sent. Leave it out with "
            "'columns', or turn it into one of those first"
        )


def _token(name: str, dtype: pl.DataType) -> pl.Expr | None:
    """Each value of a column as JSON text, null as 'null'; None for a type with no plain JSON form."""
    column = pl.col(name)
    if dtype == pl.String or isinstance(dtype, pl.Categorical | pl.Enum):
        # polars writes JSON text with every quote, backslash and control character escaped.
        encoded = pl.struct(column.cast(pl.String).alias("v")).struct.json_encode()
        expression = encoded.str.strip_prefix('{"v":').str.strip_suffix("}")
    elif dtype.is_integer() or dtype.is_float() or isinstance(dtype, pl.Decimal) or dtype == pl.Boolean:
        # A Decimal's text is its exact digits, so it is never passed through a float.
        expression = column.cast(pl.String)
    elif dtype == pl.Null:
        return pl.lit("null")
    else:
        text = _plain_text(name, dtype)
        if text is None:
            return None
        expression = pl.concat_str([pl.lit('"'), text, pl.lit('"')])
    return expression.fill_null("null")


def _plain_text(name: str, dtype: pl.DataType) -> pl.Expr | None:
    """Each value as plain text, for an address or inside JSON quotes; None for a type with no plain form."""
    column = pl.col(name)
    if dtype == pl.String:
        return column
    if isinstance(dtype, pl.Categorical | pl.Enum) or dtype.is_integer() or dtype.is_float():
        return column.cast(pl.String)
    if isinstance(dtype, pl.Decimal) or dtype in (pl.Boolean, pl.Date):
        return column.cast(pl.String)
    if isinstance(dtype, pl.Datetime):
        zone = "%:z" if dtype.time_zone is not None else ""
        return column.dt.to_string(f"%Y-%m-%dT%H:%M:%S%.f{zone}")
    if dtype == pl.Time:
        return column.dt.to_string("%H:%M:%S%.f")
    return None


# ---------------------------------------------------------------------------
# The requests: their addresses and bodies, checked value by value before any is sent
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Request:
    #: The row's position on the input, counting from 1; None for the one request of send: all_rows.
    row: int | None
    url: str
    #: The address as the `responses` table shows it.
    shown: str
    body: bytes


def _base_address(config: Mapping[str, Any]) -> urllib.parse.SplitResult:
    """The address in 'url', or the one in the environment variable 'url_from' names, checked."""
    if config["url"] is not None:
        return urllib.parse.urlsplit(config["url"])
    base = from_environment(config["url_from"], "url_from")
    return check_address(base, f"environment variable {config['url_from']!r}, named in 'url_from',")


def _requests(method: Method, frame: pl.DataFrame, config: Mapping[str, Any]) -> list[_Request]:
    """Every request the step will send, in row order. A value that cannot be sent is refused here."""
    _refuse_values_without_json(method.tool, frame, body_columns(frame, config))
    bodies = _bodies(frame, body_columns(frame, config))
    if config["send"] == ALL_ROWS:
        listed = "[" + ",".join(bodies) + "]"
        if config["wrap_in"] is not None:
            listed = "{" + json.dumps(config["wrap_in"], ensure_ascii=False) + ":" + listed + "}"
        url, display = _address(config, {})
        return [_Request(None, url, display, listed.encode("utf-8"))]
    values = _placeholder_values(method.tool, frame, config)
    found = []
    for index, body in enumerate(bodies):
        url, display = _address(config, values[index] if values else {})
        found.append(_Request(index + 1, url, display, body.encode("utf-8")))
    return found


def _refuse_values_without_json(tool: str, frame: pl.DataFrame, columns: Sequence[str]) -> None:
    """Refuse a NaN or an infinity in a decimal column: JSON has no way to write either."""
    for name in columns:
        if frame.schema[name].is_float():
            offending = frame.filter(pl.col(name).is_nan() | pl.col(name).is_infinite())
            if offending.height:
                raise DataError(
                    f"{tool} cannot send column {name!r}: it holds NaN or infinity, which JSON cannot write. "
                    f"Nothing was sent; rows {_positions(frame, pl.col(name).is_nan() | pl.col(name).is_infinite())}",
                    offending=offending,
                    total=frame.height,
                )


def _positions(frame: pl.DataFrame, predicate: pl.Expr) -> str:
    """The positions, counting from 1, of the first rows meeting ``predicate``, for a message."""
    found = frame.with_row_index("__position", offset=1).filter(predicate)["__position"].head(10).to_list()
    more = " ..." if frame.filter(predicate).height > len(found) else ""
    return ", ".join(str(position) for position in found) + more


def _bodies(frame: pl.DataFrame, columns: Sequence[str]) -> list[str]:
    """Each row as the text of a JSON object holding ``columns``, in that order."""
    if not columns:
        return ["{}"] * frame.height
    pieces: list[pl.Expr] = []
    for index, name in enumerate(columns):
        key = json.dumps(name, ensure_ascii=False)
        pieces.append(pl.lit(("{" if index == 0 else ",") + key + ":"))
        token = _token(name, frame.schema[name])
        assert token is not None  # validate_inputs refused every column without one
        pieces.append(token)
    pieces.append(pl.lit("}"))
    return frame.select(pl.concat_str(pieces).alias("body"))["body"].to_list()


def _placeholder_values(tool: str, frame: pl.DataFrame, config: Mapping[str, Any]) -> list[dict[str, str]]:
    """Each row's values for the address's placeholders, as text. A null or blank value is refused."""
    names = placeholders(config)
    if not names:
        return []
    field = _placeholder_field(config)
    texts = {name: _plain_text(name, frame.schema[name]) for name in names}
    for name, text in texts.items():
        assert text is not None  # validate_inputs refused every column without one
        missing = text.is_null() | (text.str.strip_chars() == "")
        if frame.schema[name].is_float():
            missing = missing | pl.col(name).is_nan() | pl.col(name).is_infinite()
        offending = frame.filter(missing)
        if offending.height:
            raise DataError(
                f"{tool} fills {{{name}}} in {field!r} from column {name!r}, which is null or blank in rows "
                f"{_positions(frame, missing)}; every request needs its address. Nothing was sent",
                offending=offending,
                total=frame.height,
            )
    rows = frame.select([text.alias(name) for name, text in texts.items() if text is not None]).rows()
    return [dict(zip(names, row, strict=True)) for row in rows]


def _address(config: Mapping[str, Any], values: Mapping[str, str]) -> tuple[str, str]:
    """The address to send to, with each placeholder filled and encoded, and the address as `responses` shows it."""

    def fill(text: str) -> str:
        # safe='' encodes '/', '?' and '&' too, so a value stays inside the part of the address it fills.
        return _PLACEHOLDER.sub(lambda match: urllib.parse.quote(values[match.group(1)], safe=""), text)

    if config["url"] is not None:
        url = fill(config["url"])
        return url, shown(url)
    base = _base_address(config)
    rest = urllib.parse.urlsplit(fill(config["url_path"] or ""))
    path = base.path.rstrip("/") + "/" + rest.path.lstrip("/") if config["url_path"] is not None else base.path
    query = "&".join(part for part in (base.query, rest.query) if part)
    url = urllib.parse.urlunsplit((base.scheme, base.netloc, path, query, ""))
    # The variable's name stands for its value, so a run against a test service and a live one read alike.
    hidden = "&".join(f"{name}=..." for name, _ in urllib.parse.parse_qsl(query, keep_blank_values=True))
    display = f"${{{config['url_from']}}}/{rest.path.lstrip('/')}" + (f"?{hidden}" if hidden else "")
    return url, display


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Outcome:
    status: int | None
    ok: bool
    #: The answer as text, every secret hidden; None when there was no answer.
    body: str | None
    #: What went wrong, in a few words; None when the request was accepted.
    error: str | None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follow no redirect: a sending step's request goes only to the address the file names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]  # noqa: ANN001, ANN201, PLR0913
        return None


def execute(method: Method, inputs: Ports, config: Mapping[str, Any]) -> Ports:
    """Send every request in row order and return `responses`, or stop at the first failure under on_error: stop."""
    frame = inputs[INPUT_PORT]
    if frame.height == 0:
        return Ports({RESPONSES_PORT: pl.DataFrame(schema=RESPONSES_SCHEMA)})
    requests = _requests(method, frame, config)
    client = Client(
        method.tool, timeout=config["timeout"], retries=config["retries"], max_wait=config["max_wait"], secrets=Secrets()
    )
    headers = {"Accept": "application/json", "User-Agent": method.tool}
    headers.update({entry["name"]: entry["value"] for entry in config["headers"] or []})
    headers.update(credential_headers(client, config["auth"], config["header_from"] or []))
    headers["Content-Type"] = "application/json; charset=utf-8"
    handlers: list[urllib.request.BaseHandler] = [_NoRedirect()]
    if urllib.parse.urlsplit(requests[0].url).hostname in LOCAL_HOSTS:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    rows: list[dict[str, Any]] = []
    accepted = 0
    for request in requests:
        outcome = _send(method, client, opener, request, headers)
        if not outcome.ok and config["on_error"] == STOP:
            raise _stopped(method, client, request, outcome, accepted, frame.height)
        accepted += outcome.ok
        rows.append(
            {
                "row": request.row,
                "method": method.name,
                "url": request.shown,
                "status": outcome.status,
                "ok": outcome.ok,
                "body": None if outcome.body is None else _kept(outcome.body),
                "error": outcome.error,
            }
        )
    failed = len(rows) - accepted
    notes = (
        [
            f"{failed} of {len(rows)} request(s) failed and were recorded on '{RESPONSES_PORT}' with ok false; "
            f"the other {accepted} were accepted"
        ]
        if failed
        else []
    )
    return Ports({RESPONSES_PORT: pl.DataFrame(rows, schema=RESPONSES_SCHEMA)}, notes=notes)


def _send(
    method: Method, client: Client, opener: urllib.request.OpenerDirector, request: _Request, headers: Mapping[str, str]
) -> _Outcome:
    """Send one request, asking again after a status the method allows, and say what came of it."""
    attempt = 0
    while True:
        tries = f" after {attempt + 1} tries" if attempt else ""
        sent = urllib.request.Request(request.url, data=request.body, headers=dict(headers), method=method.name)
        try:
            with opener.open(sent, timeout=client.timeout) as answer:
                return _Outcome(answer.status, True, _text(client, answer.read(_MOST_READ)), None)
        except urllib.error.HTTPError as error:
            body = _text(client, _read(error))
            if error.code in method.retry_statuses and attempt < client.retries:
                asked = _http._retry_after(error.headers.get("Retry-After") if error.headers else None)
                if asked is not None and asked > client.max_wait:
                    return _Outcome(
                        error.code,
                        False,
                        body,
                        f"HTTP {error.code} {error.reason}: the server asked to wait {asked:g} seconds, more than "
                        f"max_wait ({client.max_wait:g})",
                    )
                _http.sleep(asked if asked is not None else min(2.0**attempt, client.max_wait))
                attempt += 1
                continue
            return _Outcome(error.code, False, body, _status_words(error) + tries)
        except (TimeoutError, urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
            reason = _http._reason(error, client.timeout)
            return _Outcome(None, False, None, f"no answer{tries}: {reason}; it may still have reached the server")


def _read(error: urllib.error.HTTPError) -> bytes:
    try:
        return error.read(_MOST_READ)
    except Exception:  # noqa: BLE001 - an answer that cannot be read is simply not kept
        return b""


def _status_words(error: urllib.error.HTTPError) -> str:
    words = f"HTTP {error.code} {error.reason}"
    if 300 <= error.code < 400:
        location = error.headers.get("Location") if error.headers else None
        target = f" to {shown(urllib.parse.urljoin(error.url, location))}" if location else ""
        words += f", a redirect{target}; a sending step never follows a redirect"
    return words


def _text(client: Client, raw: bytes) -> str:
    """An answer as text with every secret hidden, before it is cut, so no part of a secret is left."""
    return client.secrets.clean(raw.decode("utf-8", errors="replace"))


def _kept(text: str) -> str:
    return text if len(text) <= BODY_KEPT else text[:BODY_KEPT] + "..."


def _stopped(method: Method, client: Client, request: _Request, outcome: _Outcome, accepted: int, total: int) -> ConfigError:
    """The refusal for a failed request under on_error: stop: first what was sent and what was not, then why."""
    if request.row is None:
        head = f"stopped: its one request, carrying all {total} row(s), failed, so the server did not accept them."
        which = "The request"
    else:
        before = (
            f"the {accepted} request(s) before it were sent and accepted, and cannot be taken back"
            if accepted
            else "nothing was sent before it"
        )
        left = total - request.row
        after = f"the {left} row(s) after it were not sent" if left else "it was the last row"
        head = f"stopped at row {request.row} of {total}: {before}; {after}."
        which = f"Row {request.row}"
    answer = f": {_excerpt(outcome.body)}" if outcome.body else ""
    return client.refusal(f"{head} {which}: {method.name} {shown(request.url)} failed with {outcome.error}{answer}")


def _excerpt(text: str) -> str:
    flat = text.replace("\r", " ").replace("\n", " ").strip()
    return flat[:BODY_SHOWN] + ("..." if len(flat) > BODY_SHOWN else "")


# ---------------------------------------------------------------------------
# The worked examples call a small server on this computer, so the check never reaches the internet.
# ---------------------------------------------------------------------------

EXAMPLE_URL_VARIABLE: Final[str] = "INVOICES_API_URL"
EXAMPLE_TOKEN_VARIABLE: Final[str] = "INVOICES_API_TOKEN"
EXAMPLE_TOKEN: Final[str] = "example-token"


class _ExampleHandler(BaseHTTPRequestHandler):
    """Answers the examples: a new invoice is echoed back, a batch is counted, and INV-9 is not there."""

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        received = self.rfile.read(length) if length else b""
        if self.command == "PUT" and self.headers.get("Authorization") != f"Bearer {EXAMPLE_TOKEN}":
            status, body = 401, b'{"error": "no token"}'
        elif self.path.endswith("/INV-9"):
            status, body = 404, b'{"error": "no invoice INV-9"}'
        elif self.path == "/invoices/batch":
            status, body = 200, json.dumps({"accepted": len(json.loads(received)["items"])}).encode()
        else:
            status, body = (201 if self.command == "POST" else 200), received
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = _answer  # noqa: N815 - the name http.server calls
    do_PUT = _answer  # noqa: N815

    def log_message(self, *args: Any) -> None:  # the check prints nothing
        return


@contextmanager
def example_server(**variables: str) -> Iterator[None]:
    """Serve the examples on this computer, with INVOICES_API_URL naming the server, for the block."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ExampleHandler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        with temporary_environment(**{EXAMPLE_URL_VARIABLE: f"http://127.0.0.1:{server.server_port}", **variables}):
            yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def responses_frame(rows: Sequence[Mapping[str, Any]]) -> pl.DataFrame:
    """A `responses` table, for a worked example's stated output."""
    return pl.DataFrame([dict(row) for row in rows], schema=RESPONSES_SCHEMA)


# ---------------------------------------------------------------------------
# The help both tools share
# ---------------------------------------------------------------------------


def shared_notes(method: Method) -> tuple[str, ...]:
    """The rulings post_api and put_api share, with the tool's own name in them."""
    return (
        "send: per_row (the default) sends one request per row. Its body is the row as a JSON object, each "
        "column a key. send: all_rows sends one request whose body is the list of every row, or "
        '{"items": [...]} with wrap_in: items. \'columns\' chooses the columns in each body, in order.',
        "Values are written faithfully. Text is JSON text. Whole numbers and decimals are JSON numbers; a "
        "Decimal is written from its exact digits, so 100.10 arrives as 100.10, never through a float. "
        "true/false are JSON true and false. A Date is '2026-01-31', a Datetime '2026-01-31T09:30:00' (with "
        "its offset when it has a time zone), a Time '09:30:00'. A null is null.",
        "A column whose type has no plain JSON form (a list, a struct, binary, a duration) is refused before "
        "anything is sent, naming it. Leave it out with 'columns'. A NaN or an infinity in a Float64 column "
        "is refused naming the rows, because JSON cannot write either.",
        "The address is 'url', or the environment variable named in 'url_from' with 'url_path' added. It may "
        "hold a column name in braces, such as 'invoices/{invoice_id}', filled from each row and encoded, so "
        "a value holding '/' or '?' stays inside its part of the address. A placeholder may fill the path or "
        "the query, never the host. A column that is not there is refused before anything is sent; so is a "
        "null or blank value, naming the rows. send: all_rows makes one request, so it takes no placeholder.",
        "Only https:// is used. Plain http:// is refused, except to this computer (localhost). Credentials "
        "work as in get_api: 'auth' names environment variables ({kind: bearer, token_from: API_TOKEN}, "
        "basic, or oauth2_client_credentials) and 'header_from' sends any other secret header. A variable "
        "that is not set stops the run before anything is sent. A secret value never appears in a message "
        "or on `responses`, even when the server sends it back.",
        "A redirect is never followed, to any host. An answer of 301, 302, 307 or another 3xx is a failed "
        "request, naming where it pointed, so a body is never sent somewhere the file does not name.",
        "`responses` has one row per request: 'row' (the row's position on the input, counting from 1; null "
        "with send: all_rows), 'method', 'url' (query values hidden; with url_from the variable's name stands "
        "for its value, as '${INVOICES_API_URL}/invoices'), 'status' (null when no answer came), 'ok' (true "
        f"for 2xx), 'body' (the answer's first {BODY_KEPT:,} characters, ending '...' when cut) and 'error' "
        "(null when ok, otherwise what went wrong).",
        "on_error: stop (the default) stops the run at the first failed request. The message says first how "
        "many requests were already accepted, which cannot be taken back, and how many rows were not sent; "
        "then the row, the status and the start of the answer. on_error: record carries on: every failure "
        "is a row on `responses` with ok false, and a note says how many failed. Check `responses` with "
        "assert_rows.",
        "Everything that can be checked is checked before the first request: the columns and their types, "
        "every placeholder and every body, and the environment variables. No rows stops the run unless "
        "allow_empty: true, which sends nothing and gives an empty `responses`. More rows than 'max_requests' "
        "(10,000 unless set) with send: per_row stops the run before anything is sent; it never sends only "
        "some.",
        "A request with no answer within 'timeout' seconds, or a lost connection, is never sent again: it may "
        "already have reached the server.",
        f"{method.tool} is an output tool, so a preview never runs it, nor any step after it. Only a real run "
        "sends.",
    )


def field_help() -> dict[str, str]:
    """Help for each setting, the same for both tools."""
    return {
        "url": "For example 'https://api.example.com/invoices', or 'https://api.example.com/invoices/{invoice_id}'.",
        "url_from": "For example 'INVOICES_API_URL', set to 'https://api.example.com'.",
        "url_path": "For example 'invoices', or 'invoices/{invoice_id}'.",
        "send": "Use 'all_rows' for an address that takes a batch, with wrap_in when the batch sits under a key.",
        "columns": "For example [partner, amount], leaving out the 'invoice_id' that fills the address.",
        "headers": "For example [{name: Idempotency-Key, value: run-2026-01}].",
        "header_from": "For example [{name: X-Api-Key, env: PARTNER_A_API_KEY}].",
        "auth": "For example {kind: bearer, token_from: API_TOKEN}.",
        "on_error": "Use 'record' when one refused row should not stop the rest, and check `responses` after.",
    }

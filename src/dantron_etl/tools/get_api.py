"""GetApi: read records from a web API that answers in JSON, page by page, into one table.

Each request is a GET over https. The records are found in each answer at 'records_at', nested
objects become columns named with dots ('rate.v'), and the pages are stacked in order. Credentials
come only from environment variables. Paging, retries and every refusal are bounded and named.

Why: docs/design/tools.md#get_api
"""

import decimal
import json
import math
import re
import threading
import urllib.parse
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final

import polars as pl

from ..column_types import DECLARED_TYPES, declared_dtype
from ..authoring import (
    REGISTRY,
    ConfigError,
    ConfigField,
    DataError,
    FileRead,
    Ports,
    ToolHelp,
    WorkedExample,
    temporary_environment,
)
from ._declared_types import declared_series, validate_column_types
from ._files import file_read
from ._http import (
    Client,
    Response,
    Secrets,
    auth_field,
    check_address,
    check_auth,
    check_headers,
    check_variable_name,
    credential_headers,
    excerpt,
    from_environment,
    json_text,
    same_place,
    shown,
)

_TOOL: Final[str] = "get_api"
_INT64_MIN: Final[int] = -(2**63)
_INT64_MAX: Final[int] = 2**63 - 1

# The ways of paging, each with the settings it needs and the ones it may also take.
_NEXT_LINK: Final[str] = "next_link"
_LINK_HEADER: Final[str] = "link_header"
_CURSOR: Final[str] = "cursor"
_PAGE: Final[str] = "page"
_OFFSET: Final[str] = "offset"
_PAGING_STYLES: Final[dict[str, tuple[tuple[str, ...], tuple[str, ...]]]] = {
    _NEXT_LINK: (("next_link",), ()),
    _LINK_HEADER: (("link_header",), ()),
    _CURSOR: (("cursor_param", "cursor_at"), ()),
    _PAGE: (("page_param",), ("start",)),
    _OFFSET: (("offset_param", "limit_param", "limit"), ()),
}
# A Link header entry: the address in angle brackets, then its parameters.
_LINK_ENTRY: Final[re.Pattern[str]] = re.compile(r"<([^>]*)>([^<]*)")
_LINK_REL: Final[re.Pattern[str]] = re.compile(r"""rel\s*=\s*(?:"([^"]*)"|([^\s;,]+))""", re.IGNORECASE)

_EXAMPLE_VARIABLE: Final[str] = "RATES_API_URL"
_EXAMPLE_TOKEN_VARIABLE: Final[str] = "INVOICES_API_TOKEN"


class GetApi:
    """Read records from a JSON web API onto the `rows` port, following its pages."""

    name = _TOOL
    description = "Read records from a web API that answers in JSON, following its pages, into a table."
    category = "input"
    input_ports = ()
    output_ports = ("rows",)

    def config_template(self) -> Mapping[str, ConfigField]:
        name_value = {
            "name": ConfigField(type="string", description="The name.", required=True, non_empty=True),
            "value": ConfigField(type="string", description="The value, as text.", required=True),
        }
        return {
            "url": ConfigField(
                type="string",
                description="The address to read, starting https://. Give this or 'url_from'.",
                non_empty=True,
            ),
            "url_from": ConfigField(
                type="string",
                description="The environment variable holding the start of the address, such as "
                "'RATES_API_URL', so one file works against a test and a live service. Give this or 'url'.",
                non_empty=True,
            ),
            "url_path": ConfigField(
                type="string",
                description="With 'url_from': the rest of the address, added after it, such as "
                "'observations/FXUSDCAD/json'.",
                non_empty=True,
            ),
            "params": ConfigField(
                type="array",
                description="Query parameters added to the address, each a name and a value.",
                items=ConfigField(type="object", description="One query parameter.", fields=name_value),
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
            "records_at": ConfigField(
                type="string",
                description="Where the list of records sits in each answer, as keys joined with dots, such as "
                "'data.items'. Left out, the answer itself must be the list.",
                non_empty=True,
            ),
            "paging": ConfigField(
                type="object",
                description="How to get the next page. Left out, one request is made.",
                fields={
                    "next_link": ConfigField(
                        type="string",
                        description="Where each answer holds the address of the next page, such as 'links.next'.",
                        non_empty=True,
                    ),
                    "link_header": ConfigField(
                        type="boolean",
                        description="true: follow the next page named in the answer's Link header.",
                    ),
                    "cursor_param": ConfigField(
                        type="string",
                        description="The query parameter that carries the cursor, such as 'cursor'.",
                        non_empty=True,
                    ),
                    "cursor_at": ConfigField(
                        type="string",
                        description="Where each answer holds the next cursor, such as 'meta.next_cursor'.",
                        non_empty=True,
                    ),
                    "page_param": ConfigField(
                        type="string",
                        description="The query parameter that carries the page number, such as 'page'.",
                        non_empty=True,
                    ),
                    "start": ConfigField(
                        type="integer",
                        description="With 'page_param': the number of the first page. Left out, 1.",
                    ),
                    "offset_param": ConfigField(
                        type="string",
                        description="The query parameter that says how many records to skip, such as 'offset'.",
                        non_empty=True,
                    ),
                    "limit_param": ConfigField(
                        type="string",
                        description="The query parameter that says how many records a page holds, such as 'limit'.",
                        non_empty=True,
                    ),
                    "limit": ConfigField(type="integer", description="How many records to ask for on each page."),
                },
            ),
            "max_pages": ConfigField(
                type="integer",
                description="The most pages one run asks for. Needing more stops the run; it never cuts short.",
                default=1000,
            ),
            "timeout": ConfigField(
                type="number",
                description="How many seconds to wait for each answer.",
                default=30,
            ),
            "retries": ConfigField(
                type="integer",
                description="How many times to ask again after 'too many requests' (429) or a server failure "
                "(500, 502, 503, 504).",
                default=3,
            ),
            "max_wait": ConfigField(
                type="number",
                description="The longest wait in seconds before asking again. A server asking for longer stops "
                "the run.",
                default=60,
            ),
            "column_types": ConfigField(
                type="array",
                description="Columns whose worked-out type is wrong, with the type they should be.",
                items=ConfigField(
                    type="object",
                    description="One column: its name, its type, and for dates how it is written.",
                    fields={
                        "column": ConfigField(
                            type="string",
                            description="The column name, with dots for a nested key, such as 'rate.v'.",
                            required=True,
                            non_empty=True,
                        ),
                        "type": ConfigField(
                            type="string",
                            description="The type, such as 'String', 'Int64', 'Float64', 'Decimal' or 'Date'.",
                            required=True,
                            enum=DECLARED_TYPES,
                        ),
                        "places": ConfigField(
                            type="integer",
                            description="Only with type 'Decimal', and required there: the digits after the "
                            "point, from 0 to 38, such as 2.",
                        ),
                        "format": ConfigField(
                            type="string",
                            description="For a date or time: how it is written, such as '%d/%m/%Y'. Left out, "
                            "year-month-day.",
                            non_empty=True,
                        ),
                    },
                ),
            ),
            "allow_empty": ConfigField(
                type="boolean",
                description="true: no records is a correct answer, giving a table with no rows. 'column_types' "
                "must then list every column.",
                default=False,
            ),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use get_api to start a flow from a web API that answers in JSON. Each request is a GET. "
                "'records_at' says where the list of records sits in each answer. Each record becomes a row "
                "and each key a column; a nested object's keys become columns named with dots, such as "
                "'rate.v'. With 'paging', every page is read and the rows are stacked in page order. The "
                "rows go to `rows`."
            ),
            examples=(_exchange_rates_example(), _paged_example()),
            notes=(
                "Give the address in 'url', or name an environment variable holding its start in 'url_from' "
                "and the rest in 'url_path', so one file works against a test service and a live one. "
                "'params' adds query parameters.",
                "Only https:// is used, so nothing travels unencrypted. Plain http:// is refused, except to "
                "this computer (localhost). An address holding a user name or password is refused.",
                "A credential is never written in the pipeline file. 'auth' names environment variables: "
                "{kind: bearer, token_from: API_TOKEN} sends that token; {kind: basic, username_from, "
                "password_from} sends a user name and password; {kind: oauth2_client_credentials, token_url, "
                "client_id_from, client_secret_from, scope} first asks token_url for a token, the one request "
                "that is not a GET, and then sends it. 'header_from' sends any other secret header, such as "
                "an API key. A variable that is not set, or is empty, stops the run, naming it.",
                "A secret value never appears in a message. A setting that should name a variable but holds "
                "something else is refused without repeating it. A name with ':' in it is kept for other "
                "stores later; only environment variables are supported yet.",
                "A redirect is followed only to the same host. One to another host is refused, so a "
                "credential is never handed to a place the file does not name.",
                "Paging: {next_link: links.next} follows the address each answer gives; {link_header: true} "
                "follows the Link header's next page; {cursor_param, cursor_at} sends back the cursor each "
                "answer gives. These stop when the answer gives no next page. {page_param: page, start: 1} "
                "counts pages, and {offset_param, limit_param, limit} steps by 'limit'; these stop at the "
                "first page with no records.",
                "'max_pages' (1,000 unless set) is the most requests one run makes, the empty page that ends "
                "the paging included. Needing more stops the run; the rows are never cut short.",
                "A path such as 'data.items' steps into each key in turn. A key that holds dots itself, such "
                "as '@odata.nextLink', is read whole when the object has it.",
                "Types are worked out from every page: whole numbers, decimals (Float64), true/false or text. "
                "A column holding numbers in some records and text in others is refused; say what it is in "
                "'column_types'. A list is kept as its JSON text, such as '[\"a\", \"b\"]'.",
                "'column_types' corrects a column's type, as in read_csv. Values that are text, such as "
                "'1.3708', convert to numbers or dates. A Decimal is built from the number exactly as the "
                "answer wrote it, never through a float. A value with more places than declared is refused, "
                "never rounded.",
                "A key missing from a record is null in that row. A column named in 'column_types' that no "
                "record has is refused.",
                "No records at all is refused, because it usually means a wrong address or filter. When "
                "none is a correct answer, set allow_empty: true and list every column in 'column_types', so "
                "the empty table still has its columns.",
                "Each answer is waited for up to 'timeout' seconds. 'too many requests' (429) and a server "
                "failure (500, 502, 503, 504) are asked again up to 'retries' times, waiting as long as the "
                "Retry-After header says, or 1, 2, 4 seconds without it. A wait longer than 'max_wait' stops "
                "the run.",
                "Any other HTTP error, or an answer that is not JSON, stops the run, naming the status, the "
                "address with its query values hidden, and the start of the answer.",
                "The saved run records each page: its address, its records and the SHA-256 of the answer, so "
                "it says exactly what the figures came from.",
            ),
            field_help={
                "url": "For example 'https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json'. It may hold "
                "${rules.*} like any setting.",
                "url_from": "For example 'RATES_API_URL', set to 'https://www.bankofcanada.ca/valet'.",
                "url_path": "For example 'observations/FXUSDCAD,FXEURCAD/json'. No '?': use 'params'.",
                "params": "For example [{name: start_date, value: '2026-01-01'}]. Quote a date or a number, so "
                "YAML keeps it as text.",
                "headers": "For example [{name: Accept-Language, value: en}].",
                "header_from": "For example [{name: X-Api-Key, env: PARTNER_A_API_KEY}].",
                "auth": "For example {kind: bearer, token_from: API_TOKEN}.",
                "records_at": "For example 'observations', or 'data.items'.",
                "paging": "For example {page_param: page, start: 1}, or {next_link: '@odata.nextLink'}.",
                "column_types": "For example [{column: d, type: Date}, {column: FXUSDCAD.v, type: Decimal, "
                "places: 4}].",
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse an address set twice or not at all, a bad paging or auth setting, and bad column_types."""
        url, url_from, url_path = config["url"], config["url_from"], config["url_path"]
        if (url is None) == (url_from is None):
            raise ConfigError(f"{_TOOL} needs exactly one of 'url' and 'url_from'")
        if url is not None:
            if url_path is not None:
                raise ConfigError(f"{_TOOL} takes 'url_path' only with 'url_from'; put the whole address in 'url'")
            check_address(url, "config field 'url'")
        else:
            check_variable_name(url_from, "url_from")
        if url_path is not None and ("?" in url_path or "#" in url_path):
            raise ConfigError(f"config field 'url_path' holds {url_path!r}; give query parameters in 'params'")
        check_auth(config["auth"])
        check_headers(config["headers"] or [], config["header_from"] or [], config["auth"])
        _check_paging(config["paging"], config["params"] or [])
        for field, least in (("max_pages", 1), ("retries", 0)):
            if config[field] < least:
                raise ConfigError(f"config field {field!r} must be at least {least}, got {config[field]}")
        for field in ("timeout", "max_wait"):
            if not config[field] > 0:
                raise ConfigError(f"config field {field!r} must be more than 0 seconds, got {config[field]}")
        column_types = config["column_types"] or []
        validate_column_types(_TOOL, column_types)
        if config["allow_empty"] and not column_types:
            raise ConfigError(
                f"{_TOOL} with allow_empty: true needs 'column_types' listing every column, so an empty "
                "answer still gives the table its columns"
            )

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse a missing environment variable, and an address from one that is not safe, before any request."""
        _first_address(config)
        for index, entry in enumerate(config["header_from"] or []):
            from_environment(entry["env"], f"header_from[{index}].env")
        auth = config["auth"]
        if auth is not None:
            for name in ("token_from", "username_from", "password_from", "client_id_from", "client_secret_from"):
                if auth.get(name) is not None:
                    from_environment(auth[name], f"auth.{name}")

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        client = Client(
            _TOOL,
            timeout=config["timeout"],
            retries=config["retries"],
            max_wait=config["max_wait"],
            secrets=Secrets(),
        )
        first = _first_address(config)
        headers = {entry["name"]: entry["value"] for entry in config["headers"] or []}
        headers.update(credential_headers(client, config["auth"], config["header_from"] or []))
        records: list[Any] = []
        pages: list[FileRead] = []
        for page in _pages(client, first, headers, config):
            records.extend(page.records)
            pages.append(file_read(f"page {page.number}: {shown(page.response.url)}", page.response.body, len(page.records)))
        if not records and not config["allow_empty"]:
            raise client.refusal(
                f"got no records from {shown(first)} over {len(pages)} page(s). If none is a correct answer, set "
                "allow_empty: true and list every column in column_types"
            )
        frame = _frame(records, config["column_types"] or [], config["allow_empty"])
        return Ports({"rows": frame}, files_read=pages)


def _check_paging(paging: Mapping[str, Any] | None, params: Sequence[Mapping[str, Any]]) -> None:
    """Refuse paging that names no way, or two ways, or misses a setting its way needs."""
    if paging is None:
        return
    given = {name for name, value in paging.items() if value is not None}
    styles = [style for style, (needs, may) in _PAGING_STYLES.items() if given & (set(needs) | set(may))]
    if len(styles) != 1:
        ways = "; ".join(f"{{{', '.join(needs + may)}}}" for needs, may in _PAGING_STYLES.values())
        found = "none" if not styles else f"settings from {len(styles)}"
        raise ConfigError(f"paging must use exactly one way, and has {found}. The ways are: {ways}")
    needs, _ = _PAGING_STYLES[styles[0]]
    missing = [name for name in needs if name not in given]
    if missing:
        raise ConfigError(f"paging with {', '.join(sorted(given))} also needs {', '.join(f'paging.{n}' for n in missing)}")
    if paging.get("link_header") is False:
        raise ConfigError("paging.link_header false pages nothing; leave 'paging' out for one request")
    if paging.get("limit") is not None and paging["limit"] < 1:
        raise ConfigError(f"config field 'paging.limit' must be at least 1, got {paging['limit']}")
    if paging.get("start") is not None and paging["start"] < 0:
        raise ConfigError(f"config field 'paging.start' must not be negative, got {paging['start']}")
    named = {entry["name"] for entry in params}
    for field in ("cursor_param", "page_param", "offset_param", "limit_param"):
        if paging.get(field) is not None and paging[field] in named:
            raise ConfigError(
                f"query parameter {paging[field]!r} is set both by 'params' and by paging.{field}; paging sets it"
            )


def _first_address(config: Mapping[str, Any]) -> str:
    """The first page's address: 'url', or 'url_from' and 'url_path', with 'params' added and checked."""
    if config["url"] is not None:
        base, where = config["url"], "config field 'url'"
    else:
        base = from_environment(config["url_from"], "url_from")
        where = f"environment variable {config['url_from']!r}, named in 'url_from',"
    parts = check_address(base, where)
    path = parts.path
    if config["url_path"] is not None:
        path = path.rstrip("/") + "/" + config["url_path"].lstrip("/")
    paging = config["paging"] or {}
    present = {name for name, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)}
    for name in ("cursor_param", "page_param", "offset_param", "limit_param"):
        if paging.get(name) is not None and paging[name] in present:
            raise ConfigError(f"query parameter {paging[name]!r} is in the address and is set by paging.{name}; paging sets it")
    added = urllib.parse.urlencode([(entry["name"], entry["value"]) for entry in config["params"] or []])
    query = "&".join(part for part in (parts.query, added) if part)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, ""))


def _with_params(url: str, extra: Sequence[tuple[str, str]]) -> str:
    parts = urllib.parse.urlsplit(url)
    query = "&".join(part for part in (parts.query, urllib.parse.urlencode(extra)) if part)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


@dataclass(frozen=True)
class _Page:
    number: int
    response: Response
    records: list[Any]


def _pages(client: Client, first: str, headers: Mapping[str, str], config: Mapping[str, Any]) -> Iterator[_Page]:
    """Every page in order, asking for the next until the paging says there is none."""
    paging = config["paging"] or {}
    max_pages = config["max_pages"]
    page_number = paging.get("start") if paging.get("start") is not None else 1
    offset = 0
    cursor: str | None = None
    url = _paged_address(first, paging, page_number, offset, cursor)
    asked: set[str] = set()
    number = 0
    while True:
        if number == max_pages:
            raise client.refusal(
                f"reached max_pages ({max_pages}) and {shown(url)} still has a next page. Raise max_pages, "
                "or ask for fewer records with 'params'; the rows are never cut short"
            )
        number += 1
        asked.add(url)
        response = client.get(url, headers, f"page {number}")
        document = _parsed(client, response, number)
        records = _records(client, document, config["records_at"], number, response.url)
        yield _Page(number, response, records)
        if not paging:
            return
        if paging.get(_NEXT_LINK) is not None or paging.get(_LINK_HEADER):
            link = (
                _value_at(document, paging[_NEXT_LINK], "paging.next_link", client, number)
                if paging.get(_NEXT_LINK) is not None
                else _link_header_next(response)
            )
            if link is None:
                return
            url = _next_address(client, first, response.url, link, asked, number)
        elif paging.get("cursor_param") is not None:
            cursor = _value_at(document, paging["cursor_at"], "paging.cursor_at", client, number)
            if cursor is None:
                return
            url = _paged_address(first, paging, page_number, offset, cursor)
            if url in asked:
                raise client.refusal(f"page {number} gave back a cursor already used; the paging would never end")
        else:
            if not records:
                return
            page_number += 1
            offset += paging.get("limit") or 0
            url = _paged_address(first, paging, page_number, offset, cursor)


def _paged_address(first: str, paging: Mapping[str, Any], page_number: int, offset: int, cursor: str | None) -> str:
    if paging.get("page_param") is not None:
        return _with_params(first, [(paging["page_param"], str(page_number))])
    if paging.get("offset_param") is not None:
        return _with_params(first, [(paging["offset_param"], str(offset)), (paging["limit_param"], str(paging["limit"]))])
    if paging.get("cursor_param") is not None and cursor is not None:
        return _with_params(first, [(paging["cursor_param"], cursor)])
    return first


def _next_address(client: Client, first: str, current: str, link: str, asked: set[str], number: int) -> str:
    """The next page's address from a link, checked: safe, the same host as the first, not asked before."""
    target = urllib.parse.urljoin(current, link)
    check_address(target, f"the next page named by page {number}")
    if not same_place(first, target):
        raise client.refusal(
            f"page {number} names its next page at {shown(target)}, another host than {shown(first)}; it is not "
            "followed, so credentials stay with the address named"
        )
    if target in asked:
        raise client.refusal(f"page {number} names a next page already read, {shown(target)}; the paging would never end")
    return target


def _link_header_next(response: Response) -> str | None:
    """The address the Link header gives with rel="next", or None when it gives none."""
    for header in response.headers.get_all("Link") or []:
        for match in _LINK_ENTRY.finditer(header):
            for rel in _LINK_REL.finditer(match.group(2)):
                if "next" in (rel.group(1) or rel.group(2) or "").lower().split():
                    return match.group(1).strip()
    return None


def _parsed(client: Client, response: Response, number: int) -> Any:
    """The answer read as JSON, every decimal kept exactly as written."""
    try:
        return json.loads(response.body, parse_float=decimal.Decimal, parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        kind = response.headers.get("Content-Type", "no content type")
        raise client.refusal(
            f"got an answer to page {number} from {shown(response.url)} that is not JSON ({kind}): "
            f"{excerpt(response.body) or '(empty)'}"
        ) from None


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a number JSON allows")


def _found_at(document: Any, path: str) -> tuple[bool, Any]:
    """Whether ``path`` is in ``document``, and what it holds. A key holding dots is read whole when present."""
    current, remaining = document, path
    while True:
        if not isinstance(current, dict):
            return False, None
        if remaining in current:
            return True, current[remaining]
        head, dot, rest = remaining.partition(".")
        if not dot or head not in current:
            return False, None
        current, remaining = current[head], rest


def _value_at(document: Any, path: str, field: str, client: Client, number: int) -> str | None:
    """The text at ``path``, or None when it is missing, null or empty: the paging has ended."""
    found, value = _found_at(document, path)
    if not found or value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise client.refusal(f"{field} {path!r} holds {_kind_of(value)} on page {number}, not a link or cursor")
    return str(value)


def _records(client: Client, document: Any, records_at: str | None, number: int, url: str) -> list[Any]:
    """The list of records in one answer, refused when it is not there or is not a list."""
    where = f"page {number} ({shown(url)})"
    if records_at is None:
        if not isinstance(document, list):
            keys = ", ".join(document) if isinstance(document, dict) else ""
            raise client.refusal(
                f"got {_kind_of(document)} on {where}, not a list of records. Name where the list is in "
                f"records_at{'; the answer has keys: ' + keys if keys else ''}"
            )
        records = document
    else:
        found, records = _found_at(document, records_at)
        if not found:
            keys = ", ".join(document) if isinstance(document, dict) else _kind_of(document)
            raise client.refusal(f"found no {records_at!r} (records_at) on {where}; the answer has: {keys}")
        if not isinstance(records, list):
            raise client.refusal(f"found {_kind_of(records)} at records_at {records_at!r} on {where}, not a list")
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise client.refusal(
                f"found {_kind_of(record)} as record {index + 1} on {where}; each record must be an object"
            )
    return records


def _kind_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true/false"
    if isinstance(value, dict):
        return "an object"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, str):
        return "text"
    if isinstance(value, int):
        return "a whole number"
    return "a decimal"


def _flatten(record: Mapping[str, Any], prefix: str, into: dict[str, Any], number: int) -> None:
    """One record's keys as columns, a nested object's keys joined to its own with a dot."""
    for key, value in record.items():
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            _flatten(value, name, into, number)
            continue
        if name in into:
            raise DataError(
                f"{_TOOL} found column {name!r} twice in record {number}: once as a key holding a dot and "
                "once as a nested key",
                offending=None,
                total=number,
            )
        into[name] = value


def _columns(records: Sequence[Mapping[str, Any]]) -> dict[str, list[Any]]:
    """Each column's values across every record, in the order the columns first appear; null where missing."""
    columns: dict[str, list[Any]] = {}
    for index, record in enumerate(records):
        flat: dict[str, Any] = {}
        _flatten(record, "", flat, index + 1)
        for name, value in flat.items():
            if name not in columns:
                columns[name] = [None] * index
            columns[name].append(value)
        for values in columns.values():
            if len(values) == index:
                values.append(None)
    for name in list(columns):
        nested = [other for other in columns if other.startswith(name + ".")]
        if not nested:
            continue
        if any(value is not None for value in columns[name]):
            raise DataError(
                f"{_TOOL} found key {name!r} holding a value in some records and an object (giving "
                f"{nested[0]!r}) in others; one column cannot be both",
                offending=None,
                total=len(records),
            )
        del columns[name]  # null where the others have an object: its columns are null there
    return columns


def _frame(records: Sequence[Mapping[str, Any]], column_types: Sequence[Mapping[str, Any]], allow_empty: bool) -> pl.DataFrame:
    """The records as a table, each column typed as declared, or worked out from every value."""
    declared = {entry["column"]: entry for entry in column_types}
    if not records:
        return pl.DataFrame(
            [pl.Series(name, [], dtype=declared_dtype(entry["type"], entry.get("places"))) for name, entry in declared.items()]
        )
    columns = _columns(records)
    unknown = [name for name in declared if name not in columns]
    if unknown:
        raise ConfigError(
            f"{_TOOL} declares column_types for column(s) {', '.join(unknown)} that no record has; the records "
            f"have: {', '.join(columns)}"
        )
    order = list(columns)
    if allow_empty:
        undeclared = [name for name in columns if name not in declared]
        if undeclared:
            raise ConfigError(
                f"{_TOOL} with allow_empty: true needs every column in column_types, so an empty answer gives the "
                f"same columns; not listed: {', '.join(undeclared)}"
            )
        order = list(declared)
    return pl.DataFrame(
        [
            declared_series(_TOOL, name, [_as_text(value) for value in columns[name]], declared[name], source="response")
            if name in declared
            else _worked_out(name, columns[name])
            for name in order
        ]
    )


def _as_text(value: Any) -> str | None:
    """A value as the text a declared type is read from: a number exactly as written, a list as JSON."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    if isinstance(value, int):
        return str(value)
    return json_text(value)


def _worked_out(name: str, values: list[Any]) -> pl.Series:
    """A column's type worked out from every value: whole numbers, decimals, true/false, text, or lists as text."""
    kinds = {_kind_of(value) for value in values if value is not None}
    if not kinds or kinds == {"text"}:
        return pl.Series(name, values, dtype=pl.String)
    if kinds == {"true/false"}:
        return pl.Series(name, values, dtype=pl.Boolean)
    if kinds == {"a list"}:
        return pl.Series(name, [None if value is None else json_text(value) for value in values], dtype=pl.String)
    if kinds == {"a whole number"}:
        too_big = [value for value in values if value is not None and not _INT64_MIN <= value <= _INT64_MAX]
        if too_big:
            raise DataError(
                f"{_TOOL} cannot read column {name!r} as whole numbers: a value is too big for Int64. Say what "
                "the column is in column_types: Decimal or String keeps it exactly, Float64 rounds it",
                offending=pl.DataFrame({name: [str(value) for value in too_big]}),
                total=len(values),
            )
        return pl.Series(name, values, dtype=pl.Int64)
    if kinds <= {"a whole number", "a decimal"}:
        figures = [None if value is None else float(value) for value in values]
        if any(value is not None and not math.isfinite(value) for value in figures):
            raise DataError(
                f"{_TOOL} cannot read column {name!r} as Float64: a value is too big. Declare it Decimal or String "
                "in column_types",
                offending=None,
                total=len(values),
            )
        return pl.Series(name, figures, dtype=pl.Float64)
    raise DataError(
        f"{_TOOL} cannot work out the type of column {name!r}: it holds {', '.join(sorted(kinds))}. Say what "
        "the column is in column_types: type String keeps every value as written",
        offending=pl.DataFrame({name: [_as_text(value) for value in values if value is not None][:5]}),
        total=len(values),
    )


# The worked examples call a small server on this computer, so the check never reaches the internet.


class _ExampleHandler(BaseHTTPRequestHandler):
    """Answers the examples' requests with fixed, made-up JSON."""

    answers: Mapping[str, bytes] = {}

    def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
        body = self.answers.get(self.path)
        if body is None or (self.path.startswith("/invoices") and self.headers.get("Authorization") != "Bearer example-token"):
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # the check prints nothing
        return


_RATES_ANSWER: Final[bytes] = json.dumps(
    {
        "seriesDetail": {"FXUSDCAD": {"label": "USD/CAD", "description": "Example rate"}},
        "observations": [
            {"d": "2026-01-02", "FXUSDCAD": {"v": "1.3708"}},
            {"d": "2026-01-05", "FXUSDCAD": {"v": "1.3721"}},
        ],
    }
).encode()

_INVOICE_PAGES: Final[dict[str, bytes]] = {
    "/invoices?status=open&page=1": json.dumps(
        {"data": [{"invoice": "INV-1", "partner": "Partner A", "amount": 1234.56}]}
    ).encode(),
    "/invoices?status=open&page=2": json.dumps(
        {"data": [{"invoice": "INV-2", "partner": "Partner B", "amount": 100.1}]}
    ).encode(),
    "/invoices?status=open&page=3": json.dumps({"data": []}).encode(),
}


@contextmanager
def _example_server(**variables: str) -> Iterator[None]:
    """Serve the examples' answers on this computer, with RATES_API_URL naming the server, for the block."""
    handler = type("Handler", (_ExampleHandler,), {"answers": {"/valet/observations/FXUSDCAD/json?start_date=2026-01-01": _RATES_ANSWER, **_INVOICE_PAGES}})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        with temporary_environment(**{_EXAMPLE_VARIABLE: f"http://127.0.0.1:{server.server_port}", **variables}):
            yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _exchange_rates_example() -> WorkedExample:
    return WorkedExample(
        scenario="read daily exchange rates",
        configuration={
            "url_from": _EXAMPLE_VARIABLE,
            "url_path": "valet/observations/FXUSDCAD/json",
            "params": [{"name": "start_date", "value": "2026-01-01"}],
            "records_at": "observations",
            "column_types": [
                {"column": "d", "type": "Date"},
                {"column": "FXUSDCAD.v", "type": "Decimal", "places": 4},
            ],
        },
        explanation="The answer has the shape the Bank of Canada's Valet API gives, with made-up rates. The records "
        "sit under 'observations'. The nested rate becomes the column 'FXUSDCAD.v', and column_types reads the date "
        "and the rate, which arrive as text, as a Date and an exact Decimal.",
        inputs=Ports({}),
        outputs=Ports(
            {
                "rows": pl.DataFrame(
                    {
                        "d": pl.Series(["2026-01-02", "2026-01-05"]).str.to_date(),
                        "FXUSDCAD.v": pl.Series([decimal.Decimal("1.3708"), decimal.Decimal("1.3721")], dtype=pl.Decimal(38, 4)),
                    }
                )
            }
        ),
        check_row_order=True,
        setup=_example_server,
    )


def _paged_example() -> WorkedExample:
    return WorkedExample(
        scenario="read every page, with a token",
        configuration={
            "url_from": _EXAMPLE_VARIABLE,
            "url_path": "invoices",
            "params": [{"name": "status", "value": "open"}],
            "auth": {"kind": "bearer", "token_from": _EXAMPLE_TOKEN_VARIABLE},
            "records_at": "data",
            "paging": {"page_param": "page", "start": 1},
            "column_types": [{"column": "amount", "type": "Decimal", "places": 2}],
        },
        explanation="Pages 1, 2 and 3 are asked for; page 3 has no records, so the paging stops there. The token is "
        "read from the environment variable INVOICES_API_TOKEN and sent as 'Authorization: Bearer'.",
        inputs=Ports({}),
        outputs=Ports(
            {
                "rows": pl.DataFrame(
                    {
                        "invoice": ["INV-1", "INV-2"],
                        "partner": ["Partner A", "Partner B"],
                        "amount": pl.Series([decimal.Decimal("1234.56"), decimal.Decimal("100.10")], dtype=pl.Decimal(38, 2)),
                    }
                )
            }
        ),
        check_row_order=True,
        setup=lambda: _example_server(**{_EXAMPLE_TOKEN_VARIABLE: "example-token"}),
    )


REGISTRY.register(GetApi())

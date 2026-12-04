"""GetApi: read records from a web API that answers in JSON or CSV, page by page, into one table.

Each request is a GET over https, or a POST of JSON to an address that answers a query. A JSON
answer's records are found at 'records_at', nested objects become columns named with dots
('rate.v'); a CSV answer is read by read_csv's rules. The pages are stacked in order. A plan table
on an input port can make one request per row. Every answer can be landed in a folder as it came,
with a manifest, and replayed from there later without calling the web API again. Credentials come
only from environment variables. Paging, retries and every refusal are bounded and named.

Why: docs/design/tools.md#get_api
"""

import datetime as dt
import decimal
import json
import re
import threading
import urllib.parse
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final

import polars as pl

from ..column_types import DECLARED_TYPES
from ..authoring import (
    REGISTRY,
    SCRATCH_TOKEN,
    ConfigError,
    ConfigField,
    FileRead,
    Ports,
    ToolHelp,
    WorkedExample,
    check_output_column,
    preview_landing_folder,
    require_columns,
    scratch_path,
    temporary_environment,
)
from ._api_landing import (
    MANIFEST,
    MATCHED_SETTINGS,
    OPTIONAL_SETTINGS,
    Answer,
    Failure,
    check_folder_setting,
    check_land_name,
    check_land_names,
    file_names,
    joined,
    land,
    landing_settings,
    refuse_landed_folder,
    refuse_unlanded_folder,
    replayed,
    what_a_real_landing_would_refuse,
)
from ._csv_text import csv_frame
from ._declared_types import validate_column_types
from ._file_access import OWNER_ONLY_NOTE, PERMISSIONS, permissions_field, refuse_owner_only_on_windows
from ._files import MAKE_FOLDERS, make_folders_field, file_read, stacked_files
from ._http import (
    Client,
    RequestFailed,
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
    same_place,
    shown,
)
from ._json_records import (
    FIELDS_FIELD_HELP,
    FIELDS_NOTE,
    HOLDS_RECORDS,
    OBJECT_OF_OBJECTS,
    check_column_name_settings,
    check_fields,
    column_names,
    fields_setting,
    found_at,
    json_text,
    kind_of,
    named_rows,
    not_one_record,
    parse,
    picked_fields,
    records_frame,
    records_hint,
)
from ._s3 import S3_ENCRYPTION, S3_KMS_KEY_ID
from ._storage import STORAGE_WRITE_NOTES, check_addresses, is_remote, storage_field_help, storage_settings

_TOOL: Final[str] = "get_api"

# The ways of paging, each with the settings it needs and the ones it may also take.
_NEXT_LINK: Final[str] = "next_link"
_LINK_HEADER: Final[str] = "link_header"
_CURSOR: Final[str] = "cursor"
_PAGE: Final[str] = "page"
_OFFSET: Final[str] = "offset"
_KEYSET: Final[str] = "keyset"
_PAGING_STYLES: Final[dict[str, tuple[tuple[str, ...], tuple[str, ...]]]] = {
    _NEXT_LINK: (("next_link",), ()),
    _LINK_HEADER: (("link_header",), ()),
    _CURSOR: (("cursor_param", "cursor_at"), ()),
    _PAGE: (("page_param",), ("start",)),
    _OFFSET: (("offset_param", "limit_param", "limit"), ()),
    _KEYSET: (("after_param", "after_from"), ("after_start",)),
}
# The paging settings that name a query parameter the paging sets.
_PAGING_PARAMS: Final[tuple[str, ...]] = ("cursor_param", "page_param", "offset_param", "limit_param", "after_param")
# Text that is a whole number for keyset paging: digits only, so '0042' counts and '-1' or '1.5' do not.
_WHOLE: Final[re.Pattern[str]] = re.compile(r"[0-9]+")

_STOP: Final[str] = "stop"
_RECORD: Final[str] = "record"
_ROWS_PORT: Final[str] = "rows"
_FAILURES_PORT: Final[str] = "failures"
# One row per planned request that failed under on_error: record.
_FAILURES_SCHEMA: Final[dict[str, Any]] = {"request": pl.String, "url": pl.String, "status": pl.Int64, "error": pl.String}
# The one status that still stops the run under on_error: record: the step's own credentials were refused.
_UNAUTHORISED: Final[int] = 401
# A Link header entry: the address in angle brackets, then its parameters.
_LINK_ENTRY: Final[re.Pattern[str]] = re.compile(r"<([^>]*)>([^<]*)")
_LINK_REL: Final[re.Pattern[str]] = re.compile(r"""rel\s*=\s*(?:"([^"]*)"|([^\s;,]+))""", re.IGNORECASE)

_GET: Final[str] = "get"
_POST: Final[str] = "post"
_JSON: Final[str] = "json"
_CSV: Final[str] = "csv"
# A CSV answer is read as read_csv reads a file left at its defaults: commas, UTF-8, a header line.
_CSV_SETTINGS: Final[dict[str, Any]] = {"delimiter": ",", "encoding": "utf8", "has_header": True, "skip_rows": 0}
# The columns of a plan table that may give each request a part of itself.
_PLAN_COLUMNS: Final[tuple[str, ...]] = ("name_column", "url_path_column", "body_column", "land_name_column")

_EXAMPLE_VARIABLE: Final[str] = "RATES_API_URL"
_EXAMPLE_LEDGER_VARIABLE: Final[str] = "LEDGER_API_URL"
_EXAMPLE_TOKEN_VARIABLE: Final[str] = "INVOICES_API_TOKEN"
_EXAMPLE_QUERY_VARIABLE: Final[str] = "REPORTS_API_URL"


class GetApi:
    """Read records from a JSON web API onto the `rows` port, following its pages."""

    name = _TOOL
    description = "Read records from a web API that answers in JSON or CSV, following its pages, into a table."
    category = "input"
    # Empty: a plan table, or a port holding the body, is named in the settings, through input_ports_for.
    input_ports = ()
    # 'failures' holds rows only under on_error: record, and its columns always.
    output_ports = (_ROWS_PORT, _FAILURES_PORT)

    def input_ports_for(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        """The port 'requests_from' names, then the one 'body_from' names. Malformed settings give none."""
        ports: list[str] = []
        for field in ("requests_from", "body_from"):
            value = config.get(field)
            port = value.get("port") if isinstance(value, dict) else None
            if isinstance(port, str) and port and port not in ports:
                ports.append(port)
        return tuple(ports)

    def config_template(self) -> Mapping[str, ConfigField]:
        name_value = {
            "name": ConfigField(type="string", description="The name.", required=True, non_empty=True),
            "value": ConfigField(type="string", description="The value, as text.", required=True),
        }

        def omit_when_blank(description: str) -> ConfigField:
            return ConfigField(type="boolean", description=description)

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
                items=ConfigField(
                    type="object",
                    description="One query parameter.",
                    fields={
                        **name_value,
                        "omit_when_blank": omit_when_blank(
                            "true: a blank value, empty or only spaces, means the parameter is not sent at all. Left "
                            "out, a blank value is sent as it is."
                        ),
                    },
                ),
            ),
            "headers": ConfigField(
                type="array",
                description="Plain headers to send, each a name and a value. Never a credential.",
                items=ConfigField(
                    type="object",
                    description="One header.",
                    fields={
                        **name_value,
                        "omit_when_blank": omit_when_blank(
                            "true: a blank value, empty or only spaces, means the header is not sent at all. Left "
                            "out, a blank value is sent as it is."
                        ),
                    },
                ),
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
                "'data.items'. Left out, the answer itself is the list. One object there is one record.",
                non_empty=True,
            ),
            "column_names_at": ConfigField(
                type="string",
                description="Where each answer holds the list of column names, in order, when each record at "
                "'records_at' is a list of values rather than an object, such as 'data.cols'.",
                non_empty=True,
            ),
            "column_name_key": ConfigField(
                type="string",
                description="With 'column_names_at': when that list holds objects, the key of each that holds its "
                "name, such as 'name'. Left out, the list holds the names as text.",
                non_empty=True,
            ),
            "fields": fields_setting("answer"),
            "total_at": ConfigField(
                type="string",
                description="Where the first answer of each request says how many records the source has, such as "
                "'@odata.count'. The rows read must come to that number, or the run stops.",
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
                    "after_param": ConfigField(
                        type="string",
                        description="The query parameter that asks for the records after a value, such as 'after'. "
                        "Each next page sends the value the last record of the page before holds at 'after_from'.",
                        non_empty=True,
                    ),
                    "after_from": ConfigField(
                        type="string",
                        description="With 'after_param': the key of each record holding the value the next page "
                        "starts after, such as 'seq', with dots for a nested key.",
                        non_empty=True,
                    ),
                    "after_start": ConfigField(
                        type="string",
                        description="With 'after_param': the value sent with the first request, as text, such as "
                        "'0'. Left out, the first request is sent without the parameter.",
                        non_empty=True,
                    ),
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
            "retry_on_timeout": ConfigField(
                type="boolean",
                description="Ask again, under 'retries', when an answer does not come within 'timeout'.",
                default=False,
            ),
            "retry_on_connection_error": ConfigField(
                type="boolean",
                description="With method get: ask again, under 'retries', when the connection is lost: reset, "
                "refused, or closed with no answer. A name that does not resolve is never asked again.",
                default=False,
            ),
            "on_error": ConfigField(
                type="string",
                description="With 'requests_from': what a failed request does. 'stop' (left out) stops the run. "
                "'record' leaves it out of `rows` and records it on `failures`.",
                default=_STOP,
                enum=(_STOP, _RECORD),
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
                            description="For a date or time: how it is written, such as '%d/%m/%Y'. Left out, a Date reads "
                            "2026-11-30; a Datetime 2026-11-30, 2026-11-30 14:05 or 2026-11-30T14:05:09.5; a Time "
                            "14:05 or 14:05:09.5.",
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
            "method": ConfigField(
                type="string",
                description="'get' (left out) or 'post', for an address that answers a query sent as JSON, such "
                "as a saved report's.",
                default=_GET,
                enum=(_GET, _POST),
            ),
            "body": ConfigField(
                type="string",
                description="With method post: the JSON to send, as text. It may hold ${rules.*}. Left out, "
                "nothing is sent.",
                non_empty=True,
            ),
            "body_from": ConfigField(
                type="object",
                description="With method post: the JSON to send, built in the flow: a port holding one row, and "
                "its text column holding the JSON.",
                fields={
                    "port": ConfigField(type="string", description="The input port.", required=True, non_empty=True),
                    "column": ConfigField(
                        type="string", description="The text column holding the JSON.", required=True, non_empty=True
                    ),
                },
            ),
            "format": ConfigField(
                type="string",
                description="What each answer is: 'json' (left out) or 'csv', read as read_csv reads a file.",
                default=_JSON,
                enum=(_JSON, _CSV),
            ),
            "requests_from": ConfigField(
                type="object",
                description="One request per row of a plan table on an input port, in order. Each row's "
                "columns may give the request its name, the rest of its address, query parameters, body and "
                "landed file name.",
                fields={
                    "port": ConfigField(
                        type="string", description="The input port holding the plan.", required=True, non_empty=True
                    ),
                    "name_column": ConfigField(
                        type="string",
                        description="The text column naming each request, such as 'window'. Each name must be "
                        "different. It goes in 'request_column' on every row the request gives.",
                        required=True,
                        non_empty=True,
                    ),
                    "url_path_column": ConfigField(
                        type="string",
                        description="A text column holding the rest of each request's address, added after "
                        "'url', or after 'url_from' and 'url_path'.",
                        non_empty=True,
                    ),
                    "params": ConfigField(
                        type="array",
                        description="Query parameters taken from the plan, each a name and the text column "
                        "holding its value. They are added after 'params'.",
                        items=ConfigField(
                            type="object",
                            description="One query parameter and the column holding its value.",
                            fields={
                                "name": ConfigField(
                                    type="string", description="The parameter's name.", required=True, non_empty=True
                                ),
                                "column": ConfigField(
                                    type="string",
                                    description="The text column holding its value.",
                                    required=True,
                                    non_empty=True,
                                ),
                                "omit_when_blank": omit_when_blank(
                                    "true: a request whose value is blank, null, empty or only spaces, does not send "
                                    "the parameter at all. Left out, a null or empty value is refused."
                                ),
                            },
                        ),
                    ),
                    "body_column": ConfigField(
                        type="string",
                        description="With method post: a text column holding each request's JSON body.",
                        non_empty=True,
                    ),
                    "land_name_column": ConfigField(
                        type="string",
                        description="With 'land_to': a text column naming each request's landed file, such as "
                        "'card_4820.csv'.",
                        non_empty=True,
                    ),
                },
            ),
            "request_column": ConfigField(
                type="string",
                description="With 'requests_from': the column, added after the others, naming the request each "
                "row came from.",
                non_empty=True,
            ),
            "max_rows": ConfigField(
                type="integer",
                description="Refuse a request whose answers give this many rows or more, such as 1048575, the cap "
                "where an export stops. Left out, no limit.",
            ),
            "land_to": ConfigField(
                type="string",
                description="A folder to save every answer in exactly as it came, with a manifest.json listing "
                "them, so a later run can replay them. On this computer or an 's3://' address.",
                non_empty=True,
                file_path=True,
            ),
            "land_name": ConfigField(
                type="string",
                description="With 'land_to' and one request: the landed file's name, such as 'rates.json'. "
                "Left out, 'page-0001.json' and so on.",
                non_empty=True,
            ),
            "overwrite": ConfigField(
                type="boolean",
                description="With 'land_to': true replaces answers already landed in the folder.",
                default=False,
            ),
            MAKE_FOLDERS: make_folders_field("land_to"),
            PERMISSIONS: permissions_field("the landed answers, landing.json and the manifest"),
            "replay_from": ConfigField(
                type="string",
                description="A folder answers were landed in. The rows are read from its files, checked against "
                "its manifest, and the web API is never called.",
                non_empty=True,
                file_path=True,
            ),
            **storage_settings(writes=True),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use get_api to start a flow from a web API that answers in JSON or CSV. Each request is a "
                "GET, or with method: post, a POST of JSON to an address that answers a query. "
                "'records_at' says where the list of records sits in each JSON answer. Each record becomes a "
                "row and each key a column; a nested object's keys become columns named with dots, such as "
                "'rate.v'. With 'paging', every page is read and the rows are stacked in page order. "
                "'requests_from' makes one request per row of a plan table. 'land_to' saves every answer as "
                "it came, and 'replay_from' reads them back later without calling the web API. The rows go "
                "to `rows`. With on_error: record, a planned request that fails goes to `failures` instead of "
                "stopping the run."
            ),
            examples=(
                _exchange_rates_example(),
                _paged_example(),
                _landed_plan_example(),
                _replay_example(),
                _named_rows_example(),
                _keyset_example(),
                _recorded_failures_example(),
            ),
            notes=(
                "Give the address in 'url', or name an environment variable holding its start in 'url_from' "
                "and the rest in 'url_path', so one file works against a test service and a live one. "
                "'params' adds query parameters.",
                "omit_when_blank: true on a parameter in 'params' or in requests_from.params leaves it out of the "
                "address when its value is blank: empty, only spaces, or, for a plan column, null. So one file "
                "serves a full fetch, with from_date blank, and a later one, with from_date '2026-11-01'. A value "
                "that is not blank is sent exactly as before. Without it, a blank value in 'params' is sent as it "
                "is, and one in the plan is refused, as before. With land_to, each manifest entry lists the "
                "parameters its request left out, as 'params_left_out'.",
                "omit_when_blank: true on a header in 'headers' works the same way: a blank value, such as "
                "If-Modified-Since on a full fetch, means the header is not sent at all. With land_to, each "
                "manifest entry names the headers left out, as 'headers_left_out', never their values.",
                "Only https:// is used, so nothing travels unencrypted. Plain http:// is refused, except to "
                "this computer (localhost). An address holding a user name or password is refused.",
                "A credential is never written in the pipeline file. 'auth' names environment variables: "
                "{kind: bearer, token_from: API_TOKEN} sends that token; {kind: basic, username_from, "
                "password_from} sends a user name and password; {kind: oauth2_client_credentials, token_url, "
                "client_id_from, client_secret_from, scope} first asks token_url for a token by a POST, and "
                "then sends it. 'header_from' sends any other secret header, such as "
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
                "Keyset paging: {after_param: after, after_from: seq, after_start: '0'} asks for the records "
                "after a value. Each next page sends the value the last record of the page before holds at "
                "'after_from', as the answer wrote it, before any type is applied. Use it when a page is 'the "
                "records after X': offset_param counts records, and drifts when the numbers jump or records are "
                "added. 'after_start' is sent with the first request and may hold ${rules.*}, so a run can start "
                "after the last value a run before read; left out, the first request goes without the parameter. "
                "It stops at the first page with no records.",
                "Keyset paging refuses a last record without the 'after_from' key, or holding null, blank text, a "
                "list or an object there, naming the page, its address and the value. It also refuses a value "
                "that does not move forward: when it and the value sent before are both whole numbers (JSON "
                "numbers, or text of digits only), it must be greater; any other value must differ from every "
                "value sent before. So it can never ask for the same page twice. With land_to, each manifest entry "
                "records the value its page sent, as 'after'.",
                "'max_pages' (1,000 unless set) is the most requests one run makes, the empty page that ends "
                "the paging included. Needing more stops the run; the rows are never cut short.",
                "A path such as 'data.items' steps into each key in turn. A key that holds dots itself, such "
                "as '@odata.nextLink', is read whole when the object has it.",
                "An answer that is one object, such as {\"status\": \"ok\", \"count\": 3}, is one record, one "
                "row, at 'records_at' or as the whole answer, by read_json's rule. An object whose values "
                "are all objects is refused, and so is an empty one. So is an object holding a list, at any "
                "depth, that is empty or holds objects, such as {\"count\": 0, \"items\": []}: the refusal "
                "names its path for 'records_at'. A list of plain values does not stop one record.",
                "Some services give each record as a list of values and the column names once, elsewhere in "
                "the answer, such as {\"data\": {\"cols\": [{\"name\": \"region\"}], \"rows\": [[\"North\"]]}}. "
                "Set records_at: data.rows and column_names_at: data.cols, and column_name_key: name when the "
                "names are objects. Each list becomes a row, its values in the names' order, read exactly as "
                "an object's values are. A row with too few or too many values, a record that is not a list, "
                "and a name that is missing, not text, blank or given twice are refused, naming the page and "
                "the row. Every page and request must give the same names; ones that differ are refused. No "
                "rows with names present is an empty table with those columns, under allow_empty.",
                FIELDS_NOTE,
                "total_at: '@odata.count' checks the rows against the source's own count. The first answer "
                "of each request must hold a whole number there; later pages' numbers are ignored. Once "
                "every page of the request is read, its rows must equal that number, or the run stops before "
                "anything is landed or returned, naming the request and both numbers. Text such as \"41250\" "
                "is refused, not read as a number. With land_to, each manifest entry records it as 'total', "
                "and replay_from checks it again from the landed answers.",
                "Types are worked out from every page: whole numbers, decimals (Float64), true/false or text. "
                "A column holding numbers in some records and text in others is refused; say what it is in "
                "'column_types'. A list is kept as its JSON text, such as '[\"a\", \"b\"]'; json_to_rows turns "
                "it into rows, one per item.",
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
                "A request that times out stops the run at once. With retry_on_timeout: true it is asked again "
                "too, under the same 'retries' and waits, for every request the step makes, a POST that reads "
                "included. When the retries run out, the refusal says how many times it timed out.",
                "A lost connection stops the run at once too: reset, aborted, refused, a broken pipe, or the "
                "server closing without an answer. With retry_on_connection_error: true it is asked again under "
                "the same 'retries' and waits, and the refusal when they run out says how many tries lost the "
                "connection. A name that does not resolve is never asked again: it is a wrong address. It is "
                "refused with method: post, because a POST whose connection was lost may already have been acted "
                "on.",
                "Any other HTTP error, or an answer that is not JSON, stops the run, naming the status, the "
                "address with its query values hidden, and the start of the answer.",
                "The saved run records each page: its address, its records and the SHA-256 of the answer, so "
                "it says exactly what the figures came from.",
                "method: post sends a POST to an address that answers a query, such as a saved report's "
                "'/api/card/4820/query/json'. It is still reading. 'body' gives the JSON to send, as text, "
                "and may hold ${rules.*}; 'body_from' takes it from a port holding exactly one row. The body "
                "must be valid JSON, or the step is refused before anything is sent. It goes with "
                "'Content-Type: application/json'. Without a body, an empty POST is sent.",
                "A POST is never followed to another address: a redirect would send it again as a GET without "
                "its body, so it is refused. Paging by page_param, offset_param or cursor_param works with a "
                "POST, sending the same body each time; next_link and link_header are refused with it.",
                "format: csv reads each answer by read_csv's rules, with a comma, UTF-8 and a header line: "
                "types worked out from the whole answer, 'column_types' to correct them, a line with the wrong "
                "number of fields refused. 'records_at', next_link and cursor paging read JSON and are "
                "refused with it. An empty answer is refused, as an empty file is. Pages must have the same "
                "columns, and are stacked as read_csv stacks files.",
                "requests_from: {port, name_column} makes one request per row of the plan on that port, one "
                "after another in the plan's order, each with its own paging. 'url_path_column' adds the rest "
                "of the address, 'params' adds query parameters as [{name, column}], 'body_column' gives each "
                "POST its body and 'land_name_column' each landed file's name. Every column named must be "
                "text: make dates text with a formula. The rows are stacked in plan order, and "
                "'request_column' names the request each came from, taken from 'name_column'.",
                "on_error: record, with requests_from, carries on past a planned request that fails: one that "
                "gets an error status after its retries, or no answer, a timeout or a lost connection, after its "
                "retries. The request is left out whole, every page of it, and becomes one row on `failures`: "
                "'request' (its name), 'url' (query values hidden; with url_from the variable's name stands for "
                "its value, as '${LEDGER_API_URL}/balances?account=...'), 'status' (null when no answer came) "
                "and 'error' (what went wrong, with the start of the answer). `rows` and the landed files hold "
                "the requests that worked, and a note says how many failed. `failures` always has its columns; "
                "under on_error: stop, the default, it has no rows.",
                "Even under on_error: record, the run stops on a 401, because the step's own credentials were "
                "refused. A 403 is recorded: on one request it usually means that one thing is restricted, not "
                "that the credentials are wrong, and credentials with no access at all fail every request, which "
                "stops the run. It also stops when every planned request fails, saying how many and showing the "
                "first; when an answer comes with a success status but cannot be read, such as text that is not "
                "JSON or a missing records_at; and on the checks of a request's rows, max_rows and total_at. "
                "Without requests_from, record is refused: with one request it would only hide the failure.",
                "With land_to and on_error: record, the manifest lists each failed request as 'failed: <request "
                "name>', with its 'request', 'source' (the address as 'url' shows it), 'status' and 'error', and "
                "no file. replay_from gives `failures` again from it. A landing that lists failures is refused "
                "for replay under on_error: stop.",
                "A plan with no rows is refused unless allow_empty: true. A request name that is blank or "
                "repeated, a blank value (unless its parameter has omit_when_blank), and a body that is not "
                "JSON are refused, naming the request, before any request is sent.",
                "max_rows refuses a request whose pages together give that many rows or more, naming it. An "
                "export that stops at a cap, such as 1,048,575 rows, then stops the run instead of looking "
                "complete.",
                "land_to: <folder> saves every answer byte for byte, as 'page-0001.json', 'page-0002.json' "
                "and so on, or as 'land_name' (one request) or 'land_name_column' (a plan) name it. With "
                "paging, a named request's first page takes the name and each later page adds its number "
                "before the ending: 'card_4820.csv', 'card_4820.p0002.csv'. A name must be a safe file name "
                "ending in .json or .csv as 'format' says; two requests naming one file are refused before "
                "any request.",
                "The 'land_to' folder is made when the folder it goes in exists. With make_folders: true, every "
                "missing folder above it is made too, once every answer has come back, just before the first is saved.",
                OWNER_ONLY_NOTE,
                "permissions: owner_only is used only with 'land_to'. Every folder the step makes is the owner's "
                "alone too, the ones make_folders makes above it included. A folder already there keeps its "
                "permissions; the landed answers, landing.json and the manifest are the owner's alone either way. It is refused "
                "with an 's3://' land_to, where the bucket's policy decides.",
                "manifest.json lists each landed file under its name, so read_json with key_column: file "
                "reads it as a table: 'request' (its name, or null for one request), 'source' (the method's "
                "address with every query value removed), 'method', 'status', 'received_at' (UTC), 'bytes', "
                "'sha256', 'rows' and 'page'; 'total' with total_at, 'after' with keyset paging, "
                "'params_left_out' when a parameter has omit_when_blank, 'headers_left_out' when a header has it, "
                "and 'error' with on_error: record.",
                "So the keys a manifest has depend on the step's settings. Within one manifest every entry has the "
                "same keys, null where one does not apply: 'error' on a page that came back, 'bytes', 'sha256', "
                "'rows' and 'page' on a failed request. read_json with paths_matching and key_column stacks the "
                "manifests of one step's runs, failed requests or not. For manifests written with other settings, "
                "or before 0.28.0, name the keys in read_json's 'fields' with missing_columns: fill_blank.",
                "landing.json beside the manifest keeps the "
                "method, format and records_at (and column_names_at, column_name_key and total_at when set), "
                "and each request's name and the SHA-256 of its body.",
                "The answers are written first, landing.json next and manifest.json last, only once every "
                "answer has been read and turned into rows. A run that fails leaves no manifest, so it can "
                "never be replayed by mistake. A folder already holding a manifest is refused unless "
                "overwrite: true. Nothing landed holds a secret: no header, no token, no query value; an "
                "answer that holds a secret value itself is refused, not saved. The folder is made if its "
                "parent exists.",
                "A preview runs get_api, as it runs every reader, but never lands in 'land_to'. The viewer's "
                "preview, and the command's 'run' without --write, land the answers in the run's own folder "
                "instead, under 'landed/<step id>', and the step's notes say so. The rows are the same. The "
                "'land_to' folder, on this computer or in S3, is not made, written or replaced, whatever "
                "'overwrite' says. A real run lands in 'land_to'. A folder on this computer is still checked, "
                "without writing: when a real run would be refused there (a manifest already there without "
                "overwrite, another step's files, a missing folder above it), a second note says so. An 's3://' "
                "folder is not checked, and the note says that. Name a folder per period, such as "
                "'landed/${rules.period}'.",
                "replay_from: <folder> reads the answers landed there instead of calling the web API: no "
                "request is made and no credential or address variable is read. Each file is checked against "
                "the SHA-256 in the manifest, and one that changed is refused, naming it. The rows are built "
                "exactly as the live call built them, by the step's records_at, format, column_types and "
                "max_rows.",
                "A replay is refused when the folder was landed with another method, format, records_at, "
                "column_names_at, column_name_key or total_at, or for other requests: a different number, a "
                "different name, or a different body. "
                "'replay_from' with 'land_to' is refused.",
                *STORAGE_WRITE_NOTES,
            ),
            field_help={
                "url": "For example 'https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json'. It may hold "
                "${rules.*} like any setting.",
                "url_from": "For example 'RATES_API_URL', set to 'https://www.bankofcanada.ca/valet'.",
                "url_path": "For example 'observations/FXUSDCAD,FXEURCAD/json'. No '?': use 'params'.",
                "params": "For example [{name: start_date, value: '2026-01-01'}]. Quote a date or a number, so "
                "YAML keeps it as text. Add omit_when_blank: true to leave one out when its value is blank, such "
                "as [{name: from_date, value: '${rules.from_date}', omit_when_blank: true}].",
                "headers": "For example [{name: Accept-Language, value: en}]. Add omit_when_blank: true to leave one "
                "out when its value is blank, such as [{name: If-Modified-Since, value: '${rules.since}', "
                "omit_when_blank: true}].",
                "header_from": "For example [{name: X-Api-Key, env: PARTNER_A_API_KEY}].",
                "auth": "For example {kind: bearer, token_from: API_TOKEN}.",
                "records_at": "For example 'observations', or 'data.items'.",
                "column_names_at": "For example 'data.cols', for {\"data\": {\"cols\": [\"region\", \"amount\"], "
                "\"rows\": [[\"North\", 1234.56]]}} with records_at: data.rows.",
                "column_name_key": "For example 'name', for cols holding [{\"name\": \"region\"}, {\"name\": "
                "\"amount\"}]. Required when the names are objects; refused when they are text.",
                "fields": FIELDS_FIELD_HELP,
                "total_at": "For example '@odata.count', for {\"@odata.count\": 2, \"value\": [...]} asked with "
                "$count=true.",
                "paging": "For example {page_param: page, start: 1}, {next_link: '@odata.nextLink'}, or {after_param: "
                "after, after_from: seq, after_start: '${rules.last_seq}'}.",
                "column_types": "For example [{column: d, type: Date}, {column: FXUSDCAD.v, type: Decimal, "
                "places: 4}].",
                "body": "For example '{\"parameters\": [{\"type\": \"date\", \"value\": \"${rules.period}\"}]}'.",
                "body_from": "For example {port: query, column: body}, the body built by a formula.",
                "requests_from": "For example {port: windows, name_column: window, params: [{name: start, column: "
                "start}, {name: end, column: end, omit_when_blank: true}], land_name_column: file}.",
                "request_column": "For example 'window'.",
                "max_rows": "For example 1048575.",
                "retry_on_timeout": "For example true, for an API that is sometimes slow to answer. A sending "
                "tool has no such setting: a send that timed out may still have arrived.",
                "retry_on_connection_error": "For example true, for a long fetch where one dropped connection at "
                "page 4,210 should not lose the whole step.",
                "on_error": "Use 'record' when some planned requests are expected to fail, such as an account that "
                "is no longer there, and check `failures` after, for example with assert_rows.",
                "land_to": "For example 'landed/${rules.period}/rates' or 's3://example-bucket/landed/rates'.",
                "land_name": "For example 'rates.json'.",
                MAKE_FOLDERS: "Set it when the folder above 'land_to' may be missing, such as 'landed/2026-01/' on "
                "a period's first run.",
                "replay_from": "For example 'landed/${rules.period}/rates', the folder a run landed in.",
                **storage_field_help(writes=True),
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse an address set twice or not at all, a bad paging or auth setting, and bad column_types.

        Then the settings for a POST, a CSV answer, a plan table, landing and replay, each against the others.
        """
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
        if config["max_rows"] is not None and config["max_rows"] < 1:
            raise ConfigError(f"config field 'max_rows' must be at least 1, got {config['max_rows']}")
        _check_method(config)
        _check_format(config)
        _check_plan_settings(config)
        _check_landing_settings(config)
        _check_failure_settings(config)

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse a bad plan or body, a missing environment variable, an unsafe address, and a folder in the way.

        All of it before any request, so nothing is asked of the web API when the run could not finish.
        A replay reads no variable and no address: it never calls the web API.
        """
        _requests(inputs, config)
        if config["replay_from"] is not None:
            refuse_unlanded_folder(_TOOL, config["replay_from"], config)
            return
        _first_address(config)
        for index, entry in enumerate(config["header_from"] or []):
            from_environment(entry["env"], f"header_from[{index}].env")
        auth = config["auth"]
        if auth is not None:
            for name in ("token_from", "username_from", "password_from", "client_id_from", "client_secret_from"):
                if auth.get(name) is not None:
                    from_environment(auth[name], f"auth.{name}")
        if config["land_to"] is not None:
            folder, landing = _landing(config)
            refuse_landed_folder(_TOOL, folder, landing["overwrite"], landing)

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        requests = _requests(inputs, config)
        client = Client(
            _TOOL,
            timeout=config["timeout"],
            retries=config["retries"],
            max_wait=config["max_wait"],
            secrets=Secrets(),
            retry_on_timeout=config["retry_on_timeout"],
            retry_on_connection_error=config["retry_on_connection_error"],
        )
        if config["replay_from"] is not None:
            reads, failures = _replayed_reads(client, requests, config)
            first = None
        else:
            first = _first_address(config)
            reads, failures = _live_reads(client, first, requests, config)
        frame = _frame(client, reads, requests, first, config)
        preview_notes: list[str] = []
        if config["land_to"] is not None:
            folder, landing = _landing(config)
            names = _land(client, reads, requests, failures, folder, landing)
            preview_notes = _preview_notes(names, config)
        failed = pl.DataFrame(
            [{"request": one.name, "url": one.source, "status": one.status, "error": one.error} for one in failures],
            schema=_FAILURES_SCHEMA,
        )
        notes = (
            [
                f"{len(failures)} of {len(requests)} request(s) failed and were left out of '{_ROWS_PORT}'; each is a "
                f"row on '{_FAILURES_PORT}'"
            ]
            if failures
            else []
        )
        notes.extend(preview_notes)
        return Ports({_ROWS_PORT: frame, _FAILURES_PORT: failed}, files_read=[read.file for read in reads], notes=notes)


# ---------------------------------------------------------------------------
# Settings checked together
# ---------------------------------------------------------------------------


def _check_method(config: Mapping[str, Any]) -> None:
    """Refuse a body with a GET, two bodies, a body that is not JSON, and paging a POST cannot follow."""
    plan = config["requests_from"] or {}
    sources = [
        (field, value)
        for field, value in (("body", config["body"]), ("body_from", config["body_from"]), ("requests_from.body_column", plan.get("body_column")))
        if value is not None
    ]
    if config["method"] == _GET:
        if sources:
            raise ConfigError(
                f"{_TOOL} sends config field {sources[0][0]!r} only with method: post; a GET sends no body. Add "
                "method: post, or leave it out"
            )
        return
    if len(sources) > 1:
        raise ConfigError(f"{_TOOL} takes one body, and was given {' and '.join(repr(field) for field, _ in sources)}")
    if config["body"] is not None:
        _check_body(config["body"], "config field 'body'")
    paging = config["paging"] or {}
    for field in (_NEXT_LINK, _LINK_HEADER):
        if paging.get(field) is not None:
            raise ConfigError(
                f"{_TOOL} cannot page a POST by paging.{field}: the next page's address would be asked by GET, without "
                "the body. Use page_param, offset_param or cursor_param, which send the same body each time"
            )


def _check_body(text: str, where: str) -> bytes:
    """``text`` as the bytes sent, refused when it is not JSON. Bodies are not secret, but are not repeated."""
    try:
        parse(text)
    except json.JSONDecodeError as error:
        raise ConfigError(
            f"{_TOOL} {where} is not valid JSON: {error.msg} at line {error.lineno}, column {error.colno}"
        ) from None
    except (ValueError, RecursionError) as error:
        raise ConfigError(f"{_TOOL} {where} is not valid JSON: {error}") from None
    return text.encode("utf-8")


def _check_format(config: Mapping[str, Any]) -> None:
    """Refuse settings that read an answer as JSON when it is CSV, and column names with nowhere to apply."""
    check_column_name_settings(_TOOL, config)
    if config["format"] != _CSV:
        check_fields(_TOOL, config, "answer")
        return
    for field, why in (
        ("column_names_at", "a CSV answer's header line names its columns"),
        ("column_name_key", "a CSV answer's header line names its columns"),
        ("total_at", "a CSV answer holds no total beside its rows"),
        ("fields", "keep a CSV answer's columns with select_columns after this step"),
    ):
        if config[field] is not None:
            raise ConfigError(f"{_TOOL} with format: csv has no {field!r}, which is read from a JSON answer; {why}")
    if config["records_at"] is not None:
        raise ConfigError(
            f"{_TOOL} with format: csv has no 'records_at': every line of a CSV answer after its header is a record"
        )
    paging = config["paging"] or {}
    for field in (_NEXT_LINK, "cursor_at", "after_from"):
        if paging.get(field) is not None:
            raise ConfigError(
                f"{_TOOL} with format: csv cannot page by paging.{field}, which is read from a JSON answer. Use "
                "link_header, page_param or offset_param"
            )


def _check_plan_settings(config: Mapping[str, Any]) -> None:
    """Refuse plan settings without a plan, a plan with the single-request settings, and a parameter set twice."""
    plan = config["requests_from"]
    if plan is None:
        if config["request_column"] is not None:
            raise ConfigError(
                f"{_TOOL} takes 'request_column' only with 'requests_from'; one request needs no column naming it"
            )
        return
    if config["body_from"] is not None:
        raise ConfigError(
            f"{_TOOL} takes 'body_from' only for one request; with 'requests_from', name the column holding each "
            "body in requests_from.body_column"
        )
    if config["land_name"] is not None:
        raise ConfigError(
            f"{_TOOL} takes 'land_name' only for one request; with 'requests_from', name the column holding each "
            "landed file's name in requests_from.land_name_column"
        )
    if plan.get("land_name_column") is not None and config["land_to"] is None and config["replay_from"] is None:
        raise ConfigError(
            f"{_TOOL} takes requests_from.land_name_column only with 'land_to', the folder it names files in, or "
            "'replay_from'"
        )
    if config["request_column"] is None:
        raise ConfigError(
            f"{_TOOL} with 'requests_from' needs 'request_column', the column naming the request each row came from"
        )
    if plan.get("url_path_column") is not None and config["url_path"] is None and config["url"] is None:
        raise ConfigError(f"{_TOOL} needs 'url' or 'url_from' for requests_from.url_path_column to add to")
    named = {entry["name"]: "params" for entry in config["params"] or []}
    paging = config["paging"] or {}
    for field in _PAGING_PARAMS:
        if paging.get(field) is not None:
            named.setdefault(paging[field], f"paging.{field}")
    for index, entry in enumerate(plan.get("params") or []):
        if entry["name"] in named:
            raise ConfigError(
                f"query parameter {entry['name']!r} is set both by requests_from.params[{index}] and by "
                f"{named[entry['name']]}; a parameter is set once"
            )
        named[entry["name"]] = f"requests_from.params[{index}]"


def _check_landing_settings(config: Mapping[str, Any]) -> None:
    """Refuse landing and replay together, a landing setting without a folder, a bad name, and storage left unused."""
    refuse_owner_only_on_windows(_TOOL, config)
    land_to, replay_from = config["land_to"], config["replay_from"]
    if land_to is not None and replay_from is not None:
        raise ConfigError(
            f"{_TOOL} takes 'land_to' or 'replay_from', not both: a replay calls nothing, so it has no answers to land"
        )
    if land_to is None:
        if config["overwrite"]:
            raise ConfigError(f"{_TOOL} takes 'overwrite' only with 'land_to', the folder answers are landed in")
        if config.get(MAKE_FOLDERS):
            raise ConfigError(f"{_TOOL} takes '{MAKE_FOLDERS}' only with 'land_to', the folder answers are landed in")
        if config.get(PERMISSIONS) is not None:
            raise ConfigError(f"{_TOOL} takes '{PERMISSIONS}' only with 'land_to', the folder answers are landed in")
        if config["land_name"] is not None and replay_from is None:
            raise ConfigError(
                f"{_TOOL} takes 'land_name' only with 'land_to', the folder answers are landed in, or 'replay_from'"
            )
    if config["land_name"] is not None:
        check_land_name(_TOOL, "land_name", config["land_name"], config["format"])
    for field in ("land_to", "replay_from"):
        if config[field] is not None:
            check_folder_setting(_TOOL, field, config[field])
    for field in (S3_ENCRYPTION, S3_KMS_KEY_ID):
        if config.get(field) is not None and not is_remote(land_to):
            raise ConfigError(
                f"{_TOOL} was given {field!r}, which says how S3 stores a landed file, but 'land_to' is not an "
                "'s3://' address, so it would do nothing. Leave it out"
            )
    as_addresses = {
        **config,
        "land_to": None if land_to is None else joined(land_to, MANIFEST),
        "replay_from": None if replay_from is None else joined(replay_from, MANIFEST),
    }
    check_addresses(_TOOL, as_addresses, ("land_to", "replay_from"), written=("land_to",))


def _check_failure_settings(config: Mapping[str, Any]) -> None:
    """Refuse on_error: record without a plan, and asking again after a lost connection with a POST."""
    if config["on_error"] == _RECORD and config["requests_from"] is None:
        raise ConfigError(
            f"{_TOOL} takes on_error: record only with 'requests_from'. With one request, recording its failure "
            "would only hide it: the step would give no rows and carry on. Leave on_error out"
        )
    if config["retry_on_connection_error"] and config["method"] == _POST:
        raise ConfigError(
            f"{_TOOL} takes retry_on_connection_error only with method: get. A POST whose connection was lost may "
            "already have been acted on, so it is never sent again. Leave retry_on_connection_error out"
        )


# ---------------------------------------------------------------------------
# The requests a step makes: one, or one per row of a plan
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Request:
    """One request: its name, the rest of its address, its query parameters, its body and its landed name.

    ``left_out`` names the plan's parameters not sent because the request's value is blank.
    """

    name: str | None
    url_path: str | None
    params: tuple[tuple[str, str], ...]
    body: bytes | None
    land_name: str | None
    left_out: tuple[str, ...] = ()

    def label(self, number: int) -> str:
        """How a refusal names one of its pages: 'page 2', or 'page 2 of request 'week 1''."""
        return f"page {number}" if self.name is None else f"page {number} of request {self.name!r}"


def _requests(inputs: Ports, config: Mapping[str, Any]) -> list[_Request]:
    """The requests the step makes, every value checked, before any is sent."""
    plan = config["requests_from"]
    if plan is None:
        body = None
        if config["body"] is not None:
            body = config["body"].encode("utf-8")
        elif config["body_from"] is not None:
            body = _body_from_port(inputs, config["body_from"])
        return [_Request(None, None, (), body, config["land_name"])]
    return _planned(inputs[plan["port"]], plan, config)


def _body_from_port(inputs: Ports, setting: Mapping[str, Any]) -> bytes:
    """The body held in the one row of the port 'body_from' names."""
    port, column = setting["port"], setting["column"]
    frame = inputs[port]
    require_columns(frame, [column], "body_from.column", port)
    if frame.schema[column] != pl.String:
        raise ConfigError(
            f"{_TOOL} body_from.column names column {column!r} of port {port!r}, which holds {frame.schema[column]}; "
            "a body is JSON text"
        )
    if frame.height != 1:
        raise ConfigError(
            f"{_TOOL} body_from names port {port!r}, which holds {frame.height} rows; it must hold exactly one, the "
            "row whose column holds the body"
        )
    text = frame[column][0]
    if text is None or not text.strip():
        raise ConfigError(f"{_TOOL} body_from: column {column!r} of port {port!r} holds no body")
    return _check_body(text, f"body_from: column {column!r} of port {port!r}")


def _planned(frame: pl.DataFrame, plan: Mapping[str, Any], config: Mapping[str, Any]) -> list[_Request]:
    """One request per row of the plan, refusing a column that is missing or not text, and a value that cannot be used."""
    port = plan["port"]
    columns = {field: plan[field] for field in _PLAN_COLUMNS if plan.get(field) is not None}
    params = list(plan.get("params") or [])
    every = [*columns.values(), *(entry["column"] for entry in params)]
    require_columns(frame, list(dict.fromkeys(every)), "requests_from", port)
    for column in every:
        if frame.schema[column] != pl.String:
            raise ConfigError(
                f"{_TOOL} requests_from names column {column!r} of port {port!r}, which holds {frame.schema[column]}; "
                "each part of a request is text. Make it text in a step before this one, for example with a formula"
            )
    if frame.height == 0 and not config["allow_empty"]:
        raise ConfigError(
            f"{_TOOL} requests_from names port {port!r}, which holds no rows, so no request would be made. If no "
            "request is a correct plan, set allow_empty: true and list every column in column_types"
        )
    name_column = plan["name_column"]
    names = frame[name_column].to_list()
    seen: set[str] = set()
    for row, name in enumerate(names, start=1):
        if name is None or not name.strip():
            raise ConfigError(f"{_TOOL} requests_from: row {row} of port {port!r} has no request name in {name_column!r}")
        if name in seen:
            raise ConfigError(
                f"{_TOOL} requests_from: request name {name!r} in {name_column!r} of port {port!r} is given twice; "
                "each request needs its own name"
            )
        seen.add(name)
    land_column = plan.get("land_name_column")
    if land_column is not None:
        check_land_names(_TOOL, frame, land_column, config["format"], port)

    def value(row: Mapping[str, Any], column: str, name: str) -> str:
        found = row[column]
        if found is None or found == "":
            raise ConfigError(
                f"{_TOOL} requests_from: request {name!r} has no value in column {column!r} of port {port!r}. If a blank "
                "value means the parameter is not sent, add omit_when_blank: true to it in requests_from.params"
            )
        return found

    requests: list[_Request] = []
    for row in frame.iter_rows(named=True):
        name = row[name_column]
        url_path = None
        if plan.get("url_path_column") is not None:
            url_path = value(row, plan["url_path_column"], name)
            if "?" in url_path or "#" in url_path:
                raise ConfigError(
                    f"{_TOOL} requests_from: request {name!r} has {url_path!r} in column {plan['url_path_column']!r}; "
                    "give query parameters in requests_from.params"
                )
        body = None
        if plan.get("body_column") is not None:
            body = _check_body(value(row, plan["body_column"], name), f"requests_from: the body of request {name!r}")
        elif config["body"] is not None:
            body = config["body"].encode("utf-8")
        sent = [entry for entry in params if not _omitted(entry, row[entry["column"]])]
        requests.append(
            _Request(
                name=name,
                url_path=url_path,
                params=tuple((entry["name"], value(row, entry["column"], name)) for entry in sent),
                body=body,
                land_name=None if land_column is None else row[land_column],
                left_out=tuple(entry["name"] for entry in params if entry not in sent),
            )
        )
    return requests


def _request_address(first: str, request: _Request) -> str:
    """One request's first address: the step's address, with the request's path and parameters added."""
    parts = urllib.parse.urlsplit(first)
    path = parts.path
    if request.url_path is not None:
        path = path.rstrip("/") + "/" + request.url_path.lstrip("/")
    query = "&".join(part for part in (parts.query, urllib.parse.urlencode(request.params)) if part)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, ""))


# ---------------------------------------------------------------------------
# Reading the answers, live or landed
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Read:
    """One answer read: whose it is, its rows (records or a frame), what to land, and what the run records."""

    request: int
    page: int
    body: bytes
    records: list[Any] | None
    frame: pl.DataFrame | None
    rows: int
    file: FileRead
    names: list[str] | None = None
    total: int | None = None
    method: str = ""
    source: str = ""
    status: int = 0
    received_at: str = ""
    extra: tuple[tuple[str, Any], ...] = ()


def _live_reads(
    client: Client, first: str, requests: Sequence[_Request], config: Mapping[str, Any]
) -> tuple[list[_Read], list[Failure]]:
    """Every page of every request, asked in order, one request after another, and the requests that failed.

    Under on_error: record, a request that gets an error status or no answer is left out whole, every
    page of it, and listed as failed. A 401, an answer that cannot be read, and every request failing
    still stop the run.
    """
    headers: dict[str, str] = {"Accept": "text/csv"} if config["format"] == _CSV else {}
    headers.update({entry["name"]: entry["value"] for entry in config["headers"] or [] if not _omitted(entry, entry["value"])})
    headers.update(credential_headers(client, config["auth"], config["header_from"] or []))
    reads: list[_Read] = []
    failures: list[Failure] = []
    keyset = (config["paging"] or {}).get("after_param") is not None
    step_left_out = _left_out(config)
    # The names only: a header's value is never landed.
    headers_left_out = tuple(entry["name"] for entry in config["headers"] or [] if _omitted(entry, entry["value"]))
    for index, request in enumerate(requests):
        total = 0
        stated: int | None = None
        before = len(reads)
        left_out = (("params_left_out", [*step_left_out, *request.left_out]),) if _records_left_out(config) else ()
        if any(entry.get("omit_when_blank") for entry in config["headers"] or []):
            left_out += (("headers_left_out", list(headers_left_out)),)
        try:
            for page in _pages(client, _request_address(first, request), headers, config, request):
                prefix = "" if request.name is None else f"request {request.name!r}, "
                if page.number == 1 and config["total_at"] is not None:
                    stated = _stated_total(client, page.parsed.document, config["total_at"], request.label(1))
                reads.append(
                    _Read(
                        request=index,
                        page=page.number,
                        body=page.response.body,
                        records=page.parsed.records,
                        frame=page.parsed.frame,
                        rows=page.parsed.rows,
                        file=file_read(f"{prefix}page {page.number}: {shown(page.response.url)}", page.response.body, page.parsed.rows),
                        names=page.parsed.names,
                        total=stated,
                        method=config["method"].upper(),
                        source=client.secrets.clean(shown(page.asked)),
                        status=page.response.status,
                        received_at=page.received_at,
                        extra=((("after", page.after),) if keyset else ()) + left_out,
                    )
                )
                total += page.parsed.rows
                _refuse_max_rows(client, request, total, config)
        except RequestFailed as failure:
            if config["on_error"] != _RECORD or failure.status == _UNAUTHORISED:
                raise
            # A request is all or nothing: the pages it gave before the failure go too.
            del reads[before:]
            failures.append(
                Failure(
                    index,
                    str(request.name),
                    config["method"].upper(),
                    _as_named(failure.url, config),
                    failure.status,
                    _now(),
                    failure.reason,
                )
            )
            continue
        if stated is not None:
            _refuse_short_of_total(client, request, total, stated, sum(1 for read in reads if read.request == index), config)
    if requests and len(failures) == len(requests):
        one = failures[0]
        raise client.refusal(
            f"got nothing: every one of the {len(requests)} planned request(s) failed, so the run stops rather than "
            f"give no rows. The first, request {one.name!r}, failed at {one.source}: {one.error}"
        )
    return reads, failures


def _as_named(place: str, config: Mapping[str, Any]) -> str:
    """An address as a message shows it, with url_from's variable named in place of its value.

    So a failed request reads alike against a test service and a live one, and a replay, which reads
    no variable, shows it as the live run did. post_api shows its addresses the same way.
    """
    if config["url_from"] is None:
        return place
    start = urllib.parse.urlsplit(shown(from_environment(config["url_from"], "url_from")))
    base = urllib.parse.urlunsplit((start.scheme, start.netloc, start.path.rstrip("/"), "", ""))
    if place == base or place.startswith((f"{base}/", f"{base}?")):
        return "${" + config["url_from"] + "}" + place[len(base):]
    return place


def _now() -> str:
    """The time now, in UTC, as the manifest writes it."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _replayed_reads(
    client: Client, requests: Sequence[_Request], config: Mapping[str, Any]
) -> tuple[list[_Read], list[Failure]]:
    """Every landed answer, read back as the live call read it, and the requests the landing lists as failed.

    Nothing is asked of the web API. A landing that lists failed requests replays only under
    on_error: record, so its failures are on `failures` again; under stop it is refused.
    """
    folder = config["replay_from"]
    settings = {name: config[name] for name in MATCHED_SETTINGS}
    landed, failures = replayed(_TOOL, folder, settings, [(request.name, request.body) for request in requests], config)
    if failures and config["on_error"] != _RECORD:
        one = failures[0]
        raise client.refusal(
            f"cannot replay '{folder}' with on_error: stop: its manifest lists {len(failures)} request(s) that failed "
            f"when it was landed, such as request {one.name!r} ({one.error}). Set on_error: record to replay it with "
            f"those on '{_FAILURES_PORT}'"
        )
    reads: list[_Read] = []
    totals = [0] * len(requests)
    stated: list[int | None] = [None] * len(requests)
    for item in landed:
        request = requests[item.request]
        parsed = _parse(client, item.body, config, f"landed file '{item.file}'", None, "")
        if item.page == 1 and config["total_at"] is not None:
            stated[item.request] = _stated_total(client, parsed.document, config["total_at"], f"landed file '{item.file}'")
        if item.total is not None and item.total != stated[item.request]:
            raise client.refusal(
                f"read a total of {stated[item.request]} at total_at {config['total_at']!r} from the first answer of "
                f"{_named(request)} in '{folder}', and its manifest says {item.total} for '{item.file}'; the "
                "manifest does not match the answers landed"
            )
        if parsed.rows != item.rows:
            raise client.refusal(
                f"read {parsed.rows} rows from landed file '{item.file}' in '{folder}', and its manifest says it gave "
                f"{item.rows}; the replay would not give the rows the landing did"
            )
        reads.append(
            _Read(
                request=item.request,
                page=item.page,
                body=item.body,
                records=parsed.records,
                frame=parsed.frame,
                rows=parsed.rows,
                file=file_read(f"landed {joined(folder, item.file)}", item.body, parsed.rows),
                names=parsed.names,
                total=stated[item.request],
            )
        )
        totals[item.request] += parsed.rows
        _refuse_max_rows(client, request, totals[item.request], config)
    for index, request in enumerate(requests):
        count = stated[index]
        if count is not None:
            _refuse_short_of_total(client, request, totals[index], count, sum(1 for read in reads if read.request == index), config)
    return reads, failures


def _refuse_max_rows(client: Client, request: _Request, total: int, config: Mapping[str, Any]) -> None:
    """Refuse a request whose answers have reached max_rows: an export stopped at a cap looks complete."""
    limit = config["max_rows"]
    if limit is None or total < limit:
        return
    raise client.refusal(
        f"got {total} rows for {_named(request)}, reaching max_rows ({limit}). An answer stopped at a cap looks complete when it "
        "is not. Ask for less in each request, such as a shorter window, or raise max_rows"
    )


def _named(request: _Request) -> str:
    """How a refusal names a whole request: 'the request', or 'request 'week 1''."""
    return "the request" if request.name is None else f"request {request.name!r}"


def _stated_total(client: Client, document: Any, total_at: str, label: str) -> int:
    """The number of records a request's first answer says the source has, at ``total_at``."""
    found, value = found_at(document, total_at)
    if not found:
        keys = ", ".join(document) if isinstance(document, dict) else kind_of(document)
        raise client.refusal(
            f"found no {total_at!r} (total_at) on {label}, the first answer of the request; the answer has: {keys}"
        )
    # Only a JSON whole number is a total. Text such as "41250" is refused rather than read: a count
    # written as text may be formatted or rounded ("41,250", "41K"), and the check is only worth
    # having when the number is exactly the one the source counted.
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        shown_value = json_text(value) if not isinstance(value, dict | list) else kind_of(value)
        raise client.refusal(
            f"found {shown_value} ({kind_of(value)}) at total_at {total_at!r} on {label}; a total is a whole number "
            "of records, 0 or more"
        )
    return value


def _refuse_short_of_total(
    client: Client, request: _Request, rows: int, stated: int, pages: int, config: Mapping[str, Any]
) -> None:
    """Refuse a request whose rows are not the number of records its first answer said the source has."""
    if rows == stated:
        return
    raise client.refusal(
        f"got {rows} rows for {_named(request)} over {pages} page(s), and its first answer says at total_at "
        f"{config['total_at']!r} that the source has {stated}. The rows do not match the source's own count, so "
        "the figures would be wrong; the run stops here, before anything is landed or returned"
    )


@dataclass(frozen=True)
class _Parsed:
    """One answer read: its document (JSON only), its records or its frame, and how many rows it gave.

    ``last`` is the answer's last record as it came, before 'fields' picks its keys, for keyset paging.
    """

    document: Any
    records: list[Any] | None
    frame: pl.DataFrame | None
    rows: int
    names: list[str] | None = None
    last: Any = None


def _parse(client: Client, body: bytes, config: Mapping[str, Any], label: str, url: str | None, kind: str) -> _Parsed:
    """One answer's rows, by the step's format. ``label`` and ``url`` say where it came from in a refusal."""
    if config["format"] == _CSV:
        named = label if url is None else f"{label} ({shown(url)})"
        frame = csv_frame(_TOOL, body, named, {**_CSV_SETTINGS, "column_types": config["column_types"] or []})
        return _Parsed(None, None, frame, frame.height)
    try:
        document = parse(body)
    except (ValueError, RecursionError):
        if url is None:
            raise client.refusal(f"read {label}, which is not JSON: {excerpt(body, client.secrets) or '(empty)'}") from None
        raise client.refusal(
            f"got an answer to {label} from {shown(url)} that is not JSON ({kind}): {excerpt(body, client.secrets) or '(empty)'}"
        ) from None
    where = label if url is None else f"{label} ({shown(url)})"
    if config["column_names_at"] is not None:
        names = column_names(document, config["column_names_at"], config["column_name_key"], where, client.refusal)
        rows, place = _found_records(client, document, config["records_at"], where)
        records = named_rows(rows, names, place, client.refusal)
        return _Parsed(document, records, None, len(records), names, records[-1] if records else None)
    records = _records(client, document, config["records_at"], where, config["fields"])
    found, _ = _found_records(client, document, config["records_at"], where)
    last = found if isinstance(found, dict) else found[-1] if isinstance(found, list) and found else None
    return _Parsed(document, records, None, len(records), last=last)


def _frame(
    client: Client, reads: Sequence[_Read], requests: Sequence[_Request], first: str | None, config: Mapping[str, Any]
) -> pl.DataFrame:
    """Every answer's rows stacked in request and page order, with the request column when there is a plan."""
    names = _same_names(client, reads, requests)
    total = sum(read.rows for read in reads)
    if total == 0 and not config["allow_empty"]:
        source = (
            f"{shown(first)} over {len(reads)} page(s)"
            if first is not None and config["requests_from"] is None
            else f"{len(requests)} request(s) over {len(reads)} page(s)"
            if first is not None
            else f"the {len(reads)} answer(s) landed in '{config['replay_from']}'"
        )
        raise client.refusal(
            f"got no records from {source}. If none is a correct answer, set allow_empty: true and list every column "
            "in column_types"
        )
    column_types = config["column_types"] or []
    if config["format"] == _CSV:
        frame = _csv_rows(reads, requests, column_types, config["allow_empty"])
    else:
        records = [record for read in reads for record in read.records or []]
        frame = records_frame(
            _TOOL, records, column_types, config["allow_empty"], source="response", names=names, fields=config["fields"]
        )
    column = config["request_column"]
    if column is None:
        return frame
    check_output_column(frame, column, "request_column", replace=None)
    names = [requests[read.request].name for read in reads for _ in range(read.rows)]
    return frame.with_columns(pl.Series(column, names, dtype=pl.String))


def _same_names(client: Client, reads: Sequence[_Read], requests: Sequence[_Request]) -> list[str] | None:
    """The column names every answer gave (column_names_at), refused when one gives others than the first.

    Each row is read by its own answer's names, so a different order is read right; a name added or
    lost would leave a column filled on some pages only, so that is refused.
    """
    named = [read for read in reads if read.names is not None]
    if not named:
        return None
    first = named[0]
    for read in named[1:]:
        assert read.names is not None and first.names is not None
        if set(read.names) != set(first.names):
            raise client.refusal(
                f"got column names ({', '.join(read.names)}) on {requests[read.request].label(read.page)} that differ "
                f"from those on {requests[first.request].label(first.page)} ({', '.join(first.names)}). Every answer "
                "must name the same columns, or the stacked table's columns would shift"
            )
    return first.names


def _csv_rows(
    reads: Sequence[_Read], requests: Sequence[_Request], column_types: Sequence[Mapping[str, Any]], allow_empty: bool
) -> pl.DataFrame:
    """CSV answers stacked as read_csv stacks files; with allow_empty, every column declared, in column_types' order."""
    declared = {entry["column"]: entry for entry in column_types}
    if not reads:
        return records_frame(_TOOL, [], column_types, True, source="response")
    frames = [(requests[read.request].label(read.page), read.frame) for read in reads]
    first_name, first = frames[0]
    for name, frame in frames[1:]:
        if frame is not None and first is not None and set(frame.columns) != set(first.columns):
            raise ConfigError(
                f"{_TOOL} refuses {name}: its columns ({', '.join(frame.columns)}) differ from those of {first_name} "
                f"({', '.join(first.columns)}). Every answer must have the same columns"
            )
    assert first is not None
    marker = "\0request"
    stacked = stacked_files(_TOOL, [(name, frame) for name, frame in frames if frame is not None], marker).drop(marker)
    if allow_empty:
        undeclared = [name for name in stacked.columns if name not in declared]
        if undeclared:
            raise ConfigError(
                f"{_TOOL} with allow_empty: true needs every column in column_types, so an empty response gives "
                f"the same columns; not listed: {', '.join(undeclared)}"
            )
        stacked = stacked.select(list(declared))
    return stacked


def _landing(config: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
    """The folder answers land in, and the settings the landing reads.

    In a real run that is 'land_to' and the step's own settings. In a preview it is a folder of the
    step's own inside the run the viewer saves, so a preview never changes 'land_to'. That folder is
    new each preview, so it is made whatever 'make_folders' says, and nothing in it is replaced.
    Why: docs/design/viewer.md#a-preview-lands-in-its-own-run
    """
    preview = preview_landing_folder()
    if preview is None:
        return config["land_to"], config
    return str(preview), {**config, MAKE_FOLDERS: True, "overwrite": False}


def _preview_notes(names: Sequence[str], config: Mapping[str, Any]) -> list[str]:
    """In a preview, where the answers were landed instead of 'land_to', and what a real run would meet there.

    A folder on this computer is checked as a real landing checks it, without writing: a manifest
    already there without overwrite, another step's files, a missing folder above it. A folder in
    S3 is not checked, since that would be a call to S3, and the note says so. Nothing in a real run.
    """
    preview = preview_landing_folder()
    if preview is None:
        return []
    land_to = config["land_to"]
    notes = [
        f"a preview: the answers were landed in this run's folder, under '{preview.parent.name}/{preview.name}', "
        f"not in '{land_to}', which a preview never changes"
    ]
    if is_remote(land_to):
        notes.append(
            f"the real folder '{land_to}' was not checked: a preview makes no call to S3. A real run checks it "
            "before any request"
        )
        return notes
    refusal = what_a_real_landing_would_refuse(_TOOL, land_to, names, config)
    if refusal is not None:
        notes.append(f"the real run will be refused: {refusal}")
    return notes


def _land(
    client: Client,
    reads: Sequence[_Read],
    requests: Sequence[_Request],
    failures: Sequence[Failure],
    folder: str,
    config: Mapping[str, Any],
) -> list[str]:
    """Land every answer read in ``folder``, once all of them have been turned into rows. A secret is never saved.

    The manifest also lists each request that failed under on_error: record, with no file. Returns the
    landed files' names.
    """
    answers = [
        Answer(
            read.request,
            requests[read.request].name,
            read.page,
            read.method,
            read.source,
            read.status,
            read.received_at,
            read.body,
            read.rows,
            read.total,
            read.extra,
        )
        for read in reads
    ]
    named = [request.land_name for request in requests]
    names = file_names(answers, named if requests and all(name is not None for name in named) else None, config["format"])
    for name, read in zip(names, reads):
        if client.secrets.found_in(read.body):
            raise client.refusal(
                f"refuses to land {requests[read.request].label(read.page)} as '{name}': the answer holds a secret "
                "value this step sent, and a secret is never saved. Nothing was landed"
            )
    settings = landing_settings(
        config["method"],
        config["format"],
        config["records_at"],
        [(request.name, request.body) for request in requests],
        {name: config[name] for name in OPTIONAL_SETTINGS},
    )
    land(_TOOL, folder, answers, names, settings, config, failures, record_failures=config["on_error"] == _RECORD)
    return names


# ---------------------------------------------------------------------------
# Paging
# ---------------------------------------------------------------------------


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
    if paging.get("after_start") is not None and not paging["after_start"].strip():
        raise ConfigError(
            f"config field 'paging.after_start' holds {paging['after_start']!r}, which is blank. Give the value to start "
            "after, such as '0', or leave it out to send the first request without it"
        )
    named = {entry["name"] for entry in params}
    for field in _PAGING_PARAMS:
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
    for name in _PAGING_PARAMS:
        if paging.get(name) is not None and paging[name] in present:
            raise ConfigError(f"query parameter {paging[name]!r} is in the address and is set by paging.{name}; paging sets it")
    added = urllib.parse.urlencode(
        [(entry["name"], entry["value"]) for entry in config["params"] or [] if not _omitted(entry, entry["value"])]
    )
    query = "&".join(part for part in (parts.query, added) if part)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, ""))


def _omitted(entry: Mapping[str, Any], value: str | None) -> bool:
    """Whether a parameter or header is left out: it says omit_when_blank and its value is null, empty or only spaces."""
    return bool(entry.get("omit_when_blank")) and (value is None or not value.strip())


def _left_out(config: Mapping[str, Any]) -> tuple[str, ...]:
    """The names of the step's own 'params' left out because their value is blank."""
    return tuple(entry["name"] for entry in config["params"] or [] if _omitted(entry, entry["value"]))


def _records_left_out(config: Mapping[str, Any]) -> bool:
    """Whether the manifest records the parameters each request left out: when any may be left out."""
    plan = config["requests_from"] or {}
    return any(entry.get("omit_when_blank") for entry in [*(config["params"] or []), *(plan.get("params") or [])])


def _with_params(url: str, extra: Sequence[tuple[str, str]]) -> str:
    parts = urllib.parse.urlsplit(url)
    query = "&".join(part for part in (parts.query, urllib.parse.urlencode(extra)) if part)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


@dataclass(frozen=True)
class _Page:
    number: int
    asked: str
    response: Response
    parsed: "_Parsed"
    received_at: str
    after: str | None = None


def _pages(
    client: Client, first: str, headers: Mapping[str, str], config: Mapping[str, Any], request: _Request
) -> Iterator[_Page]:
    """Every page of one request in order, asking for the next until the paging says there is none."""
    paging = config["paging"] or {}
    max_pages = config["max_pages"]
    page_number = paging.get("start") if paging.get("start") is not None else 1
    offset = 0
    cursor: str | None = None
    after: str | None = paging.get("after_start")
    sent = [] if after is None else [after]
    url = _paged_address(first, paging, page_number, offset, cursor, after)
    asked: set[str] = set()
    number = 0
    while True:
        if number == max_pages:
            named = "" if request.name is None else f" for request {request.name!r}"
            raise client.refusal(
                f"reached max_pages ({max_pages}){named} and {shown(url)} still has a next page. Raise max_pages, "
                "or ask for fewer records with 'params'; the rows are never cut short"
            )
        number += 1
        label = request.label(number)
        asked.add(url)
        if config["method"] == _POST:
            response = client.post_json(url, request.body or b"", headers, label)
        else:
            response = client.get(url, headers, label)
        received_at = _now()
        kind = response.headers.get("Content-Type", "no content type")
        parsed = _parse(client, response.body, config, label, response.url, kind)
        yield _Page(number, url, response, parsed, received_at, after)
        if not paging:
            return
        document = parsed.document
        if paging.get(_NEXT_LINK) is not None or paging.get(_LINK_HEADER):
            link = (
                _value_at(document, paging[_NEXT_LINK], "paging.next_link", client, label)
                if paging.get(_NEXT_LINK) is not None
                else _link_header_next(response)
            )
            if link is None:
                return
            url = _next_address(client, first, response.url, link, asked, label)
        elif paging.get("cursor_param") is not None:
            cursor = _value_at(document, paging["cursor_at"], "paging.cursor_at", client, label)
            if cursor is None:
                return
            url = _paged_address(first, paging, page_number, offset, cursor)
            if url in asked:
                raise client.refusal(f"{label} gave back a cursor already used; the paging would never end")
        elif paging.get("after_param") is not None:
            if not parsed.rows:
                return
            after = _next_after(client, parsed.last, paging["after_from"], sent, f"{label} ({shown(response.url)})")
            sent.append(after)
            url = _paged_address(first, paging, page_number, offset, cursor, after)
        else:
            if not parsed.rows:
                return
            page_number += 1
            offset += paging.get("limit") or 0
            url = _paged_address(first, paging, page_number, offset, cursor)


def _next_after(client: Client, last: Any, after_from: str, sent: Sequence[str], where: str) -> str:
    """The value the next page asks for the records after: the last record's 'after_from', checked to move forward.

    Refused when the last record lacks it, holds null, blank text or something that is not a value,
    or when it does not move forward: two whole numbers must grow, and anything else must differ from
    every value sent before. So keyset paging can never ask for the same page twice.
    """
    found, value = found_at(last, after_from) if isinstance(last, dict) else (False, None)

    def refused(why: str) -> ConfigError:
        return client.refusal(
            f"paging.after_from {after_from!r}: the last record of {where} {why}, so the next page cannot be asked for"
        )

    if not found:
        keys = ", ".join(last) if isinstance(last, dict) else kind_of(last)
        raise refused(f"has no such key; it has: {keys}")
    if value is None or isinstance(value, bool | dict | list) or (isinstance(value, str) and not value.strip()):
        shown_value = json_text(value) if not isinstance(value, dict | list) else kind_of(value)
        raise refused(f"holds {shown_value}, not a value to start after")
    text = value if isinstance(value, str) else json_text(value)
    previous = sent[-1] if sent else None
    if previous is not None and _WHOLE.fullmatch(previous) and _WHOLE.fullmatch(text):
        if int(text) <= int(previous):
            raise refused(f"holds {json_text(value)}, which does not move forward from {previous}, the value sent before")
    elif text in sent:
        raise refused(f"holds {json_text(value)}, a value already sent; the paging would never end")
    return text


def _paged_address(
    first: str, paging: Mapping[str, Any], page_number: int, offset: int, cursor: str | None, after: str | None = None
) -> str:
    if paging.get("after_param") is not None:
        return first if after is None else _with_params(first, [(paging["after_param"], after)])
    if paging.get("page_param") is not None:
        return _with_params(first, [(paging["page_param"], str(page_number))])
    if paging.get("offset_param") is not None:
        return _with_params(first, [(paging["offset_param"], str(offset)), (paging["limit_param"], str(paging["limit"]))])
    if paging.get("cursor_param") is not None and cursor is not None:
        return _with_params(first, [(paging["cursor_param"], cursor)])
    return first


def _next_address(client: Client, first: str, current: str, link: str, asked: set[str], label: str) -> str:
    """The next page's address from a link, checked: safe, the same host as the first, not asked before."""
    target = urllib.parse.urljoin(current, link)
    check_address(target, f"the next page named by {label}")
    if not same_place(first, target):
        raise client.refusal(
            f"{label} names its next page at {shown(target)}, another host than {shown(first)}; it is not "
            "followed, so credentials stay with the address named"
        )
    if target in asked:
        raise client.refusal(f"{label} names a next page already read, {shown(target)}; the paging would never end")
    return target


def _link_header_next(response: Response) -> str | None:
    """The address the Link header gives with rel="next", or None when it gives none."""
    for header in response.headers.get_all("Link") or []:
        for match in _LINK_ENTRY.finditer(header):
            for rel in _LINK_REL.finditer(match.group(2)):
                if "next" in (rel.group(1) or rel.group(2) or "").lower().split():
                    return match.group(1).strip()
    return None


def _value_at(document: Any, path: str, field: str, client: Client, label: str) -> str | None:
    """The text at ``path``, or None when it is missing, null or empty: the paging has ended."""
    found, value = found_at(document, path)
    if not found or value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise client.refusal(f"{field} {path!r} holds {kind_of(value)} on {label}, not a link or cursor")
    return str(value)


def _records(
    client: Client, document: Any, records_at: str | None, where: str, fields: Sequence[str] | None = None
) -> list[Any]:
    """The records in one answer: a list of objects, or one object read as one record.

    Refused when they are not there, or are something else. The rule for one object is read_json's.
    With ``fields``, one object is always one record, and each record keeps only those keys.
    """
    records, place = _found_records(client, document, records_at, where)
    one_object = isinstance(records, dict)
    if one_object and fields is not None:
        return picked_fields([records], fields, place, client.refusal)
    if one_object:
        records = _one_record(client, records, records_at, place)
    if not isinstance(records, list):
        hint = ". Name where the list is in records_at" if records_at is None else ""
        raise client.refusal(f"got {kind_of(records)} at {place}, not a list of records or one record{hint}")
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise client.refusal(
                f"found {kind_of(record)} as record {index + 1} on {where}; each record must be an object"
            )
    return records if fields is None else picked_fields(records, fields, place, client.refusal)


def _found_records(client: Client, document: Any, records_at: str | None, where: str) -> tuple[Any, str]:
    """What sits at ``records_at`` in one answer, or the answer itself, and how a refusal names that place."""
    if records_at is None:
        return document, where
    found, records = found_at(document, records_at)
    if not found:
        keys = ", ".join(document) if isinstance(document, dict) else kind_of(document)
        raise client.refusal(f"found no {records_at!r} (records_at) on {where}; the answer has: {keys}")
    return records, f"records_at {records_at!r} on {where}"


def _one_record(client: Client, found: Mapping[str, Any], records_at: str | None, place: str) -> list[Any]:
    """An object as one record, or a refusal saying why it cannot be one."""
    problem = not_one_record(found, records_at=records_at)
    if problem is None:
        return [found]
    reason, paths = problem
    keys = ", ".join(found)
    if reason == HOLDS_RECORDS:
        raise client.refusal(
            f"got an object at {place}, not a list of records, and it cannot be one record: {records_hint(paths)}. "
            f"The answer has keys: {keys}"
        )
    if reason == OBJECT_OF_OBJECTS:
        raise client.refusal(
            f"got an object of objects at {place} (keys: {keys}), not a list of records or one record. Point "
            "records_at at a list, or at one of the inner objects; or land the answers with land_to and read "
            "them with read_json and key_column"
        )
    raise client.refusal(f"got an empty object at {place}, with no fields to make a row")


# The worked examples call a small server on this computer, so the check never reaches the internet.


class _ExampleHandler(BaseHTTPRequestHandler):
    """Answers the examples' requests with fixed, made-up JSON."""

    answers: Mapping[str, bytes] = {}

    def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
        body = self.answers.get(self.path)
        if body is None or (self.path.startswith("/invoices") and self.headers.get("Authorization") != "Bearer example-token"):
            missing = _MISSING_ANSWERS.get(self.path, b"")
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(missing)))
            self.end_headers()
            self.wfile.write(missing)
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
    """Serve the examples' answers on this computer, with RATES_API_URL and LEDGER_API_URL naming the server, for the block."""
    handler = type("Handler", (_ExampleHandler,), {"answers": {"/valet/observations/FXUSDCAD/json?start_date=2026-01-01": _RATES_ANSWER, **_INVOICE_PAGES, **_WEEKLY_ANSWERS, **_QUERY_ANSWER, **_LEDGER_ANSWERS}})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    here = f"http://127.0.0.1:{server.server_port}"
    try:
        with temporary_environment(**{_EXAMPLE_VARIABLE: here, _EXAMPLE_LEDGER_VARIABLE: here, **variables}):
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
                _FAILURES_PORT: _no_failures(),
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
                _FAILURES_PORT: _no_failures(),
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


_WEEKLY_ANSWERS: Final[dict[str, bytes]] = {
    "/valet/observations/FXUSDCAD/json?start_date=2026-01-01&end_date=2026-01-07": json.dumps(
        {"observations": [{"d": "2026-01-02", "FXUSDCAD": {"v": "1.3708"}}, {"d": "2026-01-05", "FXUSDCAD": {"v": "1.3721"}}]}
    ).encode(),
    "/valet/observations/FXUSDCAD/json?start_date=2026-01-08&end_date=2026-01-14": json.dumps(
        {"observations": [{"d": "2026-01-08", "FXUSDCAD": {"v": "1.3695"}}]}
    ).encode(),
}


def _landed_plan_example() -> WorkedExample:
    return WorkedExample(
        scenario="one request per week, every answer landed",
        configuration={
            "url_from": _EXAMPLE_VARIABLE,
            "url_path": "valet/observations/FXUSDCAD/json",
            "requests_from": {
                "port": "weeks",
                "name_column": "week",
                "params": [{"name": "start_date", "column": "start"}, {"name": "end_date", "column": "end"}],
                "land_name_column": "file",
            },
            "request_column": "week",
            "records_at": "observations",
            "column_types": [
                {"column": "d", "type": "Date"},
                {"column": "FXUSDCAD.v", "type": "Decimal", "places": 4},
            ],
            "land_to": f"{SCRATCH_TOKEN}/rates_2026-01",
        },
        explanation="The plan on 'weeks' asks for one week at a time, in its order. Each answer is saved as it came, "
        "under the name in 'file', with manifest.json listing them, so a later run can replay them with "
        "replay_from instead of calling the API again. 'week' says which request each row came from.",
        inputs=Ports(
            {
                "weeks": pl.DataFrame(
                    {
                        "week": ["2026-01 week 1", "2026-01 week 2"],
                        "start": ["2026-01-01", "2026-01-08"],
                        "end": ["2026-01-07", "2026-01-14"],
                        "file": ["rates_week_1.json", "rates_week_2.json"],
                    }
                )
            }
        ),
        outputs=Ports(
            {
                _FAILURES_PORT: _no_failures(),
                "rows": pl.DataFrame(
                    {
                        "d": pl.Series(["2026-01-02", "2026-01-05", "2026-01-08"]).str.to_date(),
                        "FXUSDCAD.v": pl.Series(
                            [decimal.Decimal("1.3708"), decimal.Decimal("1.3721"), decimal.Decimal("1.3695")],
                            dtype=pl.Decimal(38, 4),
                        ),
                        "week": ["2026-01 week 1", "2026-01 week 1", "2026-01 week 2"],
                    }
                )
            }
        ),
        check_row_order=True,
        setup=_example_server,
    )


_QUERY_ANSWER: Final[dict[str, bytes]] = {
    "/api/query/totals": json.dumps(
        {
            "data": {"cols": [{"name": "region"}, {"name": "amount"}], "rows": [["North", 1234.56], ["South", 100.1]]},
            "row_count": 2,
            "status": "completed",
        }
    ).encode(),
}


def _named_rows_example() -> WorkedExample:
    return WorkedExample(
        scenario="rows given as lists, named in the answer, checked against its count",
        configuration={
            "url_from": _EXAMPLE_VARIABLE,
            "url_path": "api/query/totals",
            "records_at": "data.rows",
            "column_names_at": "data.cols",
            "column_name_key": "name",
            "total_at": "row_count",
            "column_types": [{"column": "amount", "type": "Decimal", "places": 2}],
        },
        explanation="The service gives each row as a list of values and the column names once, under 'data.cols', "
        "each in an object's 'name'. Each list becomes a row in the names' order. 'row_count' says the source has 2 "
        "rows, and 2 were read; any other number would stop the run.",
        inputs=Ports({}),
        outputs=Ports(
            {
                _FAILURES_PORT: _no_failures(),
                "rows": pl.DataFrame(
                    {
                        "region": ["North", "South"],
                        "amount": pl.Series([decimal.Decimal("1234.56"), decimal.Decimal("100.10")], dtype=pl.Decimal(38, 2)),
                    }
                )
            }
        ),
        check_row_order=True,
        setup=_example_server,
    )


_REPLAYED_CSV: Final[bytes] = b"region,amount\nNorth,1234.56\nSouth,100.10\n"
_REPLAY_FOLDER: Final[str] = f"{SCRATCH_TOKEN}/landed_2026-01"


@contextmanager
def _landed_folder() -> Iterator[None]:
    """Land one CSV answer in the example's scratch folder, as a run with 'land_to' would have."""
    answer = Answer(
        request=0,
        name=None,
        page=1,
        method="POST",
        source="https://reports.example.com/api/card/4820/query/csv",
        status=200,
        received_at="2026-02-01T06:00:00Z",
        body=_REPLAYED_CSV,
        rows=2,
    )
    settings = landing_settings(_POST, _CSV, None, [(None, None)])
    land(_TOOL, str(scratch_path(_REPLAY_FOLDER)), [answer], ["card_4820.csv"], settings, {})
    yield


def _replay_example() -> WorkedExample:
    return WorkedExample(
        scenario="replay landed answers without calling the API",
        configuration={
            "url_from": _EXAMPLE_QUERY_VARIABLE,
            "url_path": "api/card/4820/query/csv",
            "method": "post",
            "format": "csv",
            "column_types": [{"column": "amount", "type": "Decimal", "places": 2}],
            "replay_from": _REPLAY_FOLDER,
        },
        explanation="A month-end run landed this saved report's CSV answer. The replay reads card_4820.csv from the "
        "folder, checks it against the SHA-256 in manifest.json, and reads it exactly as the live answer was read. "
        "No request is made, so REPORTS_API_URL and any credential need not be set.",
        inputs=Ports({}),
        outputs=Ports(
            {
                _FAILURES_PORT: _no_failures(),
                "rows": pl.DataFrame(
                    {
                        "region": ["North", "South"],
                        "amount": pl.Series([decimal.Decimal("1234.56"), decimal.Decimal("100.10")], dtype=pl.Decimal(38, 2)),
                    }
                )
            }
        ),
        check_row_order=True,
        setup=_landed_folder,
    )


def _no_failures() -> pl.DataFrame:
    """`failures` with its columns and no rows, as every run without a failed request gives it."""
    return pl.DataFrame(schema=_FAILURES_SCHEMA)


_LEDGER_ANSWERS: Final[dict[str, bytes]] = {
    "/entries?after=0": json.dumps(
        {"entries": [{"seq": 1, "account": "4000", "amount": "1234.56"}, {"seq": 2, "account": "1000", "amount": "100.10"}]}
    ).encode(),
    "/entries?after=2": json.dumps({"entries": [{"seq": 7, "account": "4000", "amount": "25.00"}]}).encode(),
    "/entries?after=7": json.dumps({"entries": []}).encode(),
    "/balances?account=4000": json.dumps({"account_name": "Sales", "balance": "1234.56"}).encode(),
}
# The answers the example server gives with its 404, by address.
_MISSING_ANSWERS: Final[dict[str, bytes]] = {"/balances?account=9999": b'{"error": "no account 9999"}'}


def _keyset_example() -> WorkedExample:
    return WorkedExample(
        scenario="page by the last record's number",
        configuration={
            "url_from": _EXAMPLE_LEDGER_VARIABLE,
            "url_path": "entries",
            "records_at": "entries",
            "paging": {"after_param": "after", "after_from": "seq", "after_start": "0"},
            "column_types": [{"column": "amount", "type": "Decimal", "places": 2}],
        },
        explanation="The service gives the entries after a number. The first request sends after=0. The last entry "
        "of that page has seq 2, so the next sends after=2, and the one after that after=7, which has no entries, so "
        "the paging stops. seq jumps from 2 to 7, and nothing is skipped or read twice, as counting by an offset "
        "could.",
        inputs=Ports({}),
        outputs=Ports(
            {
                _ROWS_PORT: pl.DataFrame(
                    {
                        "seq": [1, 2, 7],
                        "account": ["4000", "1000", "4000"],
                        "amount": pl.Series(
                            [decimal.Decimal("1234.56"), decimal.Decimal("100.10"), decimal.Decimal("25.00")],
                            dtype=pl.Decimal(38, 2),
                        ),
                    }
                ),
                _FAILURES_PORT: _no_failures(),
            }
        ),
        check_row_order=True,
        setup=_example_server,
    )


def _recorded_failures_example() -> WorkedExample:
    return WorkedExample(
        scenario="one request per account, a failed one recorded",
        configuration={
            "url_from": _EXAMPLE_LEDGER_VARIABLE,
            "url_path": "balances",
            "requests_from": {
                "port": "accounts",
                "name_column": "account",
                "params": [{"name": "account", "column": "account"}],
            },
            "request_column": "account",
            "column_types": [{"column": "balance", "type": "Decimal", "places": 2}],
            "on_error": "record",
        },
        explanation="Account 9999 is not there, so its request gets HTTP 404. With on_error: record the run goes on: "
        "account 4000's balance is on `rows`, and the failed request is one row on `failures`, with its status and the "
        "start of the answer. The address shows LEDGER_API_URL by name, so it reads the same against any service.",
        inputs=Ports({"accounts": pl.DataFrame({"account": ["4000", "9999"]})}),
        outputs=Ports(
            {
                _ROWS_PORT: pl.DataFrame(
                    {
                        "account_name": ["Sales"],
                        "balance": pl.Series([decimal.Decimal("1234.56")], dtype=pl.Decimal(38, 2)),
                        "account": ["4000"],
                    }
                ),
                _FAILURES_PORT: pl.DataFrame(
                    {
                        "request": ["9999"],
                        "url": ["${LEDGER_API_URL}/balances?account=..."],
                        "status": [404],
                        "error": ['HTTP 404 Not Found: {"error": "no account 9999"}'],
                    },
                    schema=_FAILURES_SCHEMA,
                ),
            }
        ),
        check_row_order=True,
        setup=_example_server,
    )


REGISTRY.register(GetApi())

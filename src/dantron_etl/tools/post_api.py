"""PostApi: send rows to a web API as JSON with POST, one request per row or one for them all.

Each request's answer becomes a row on `responses`. A failed request stops the run unless
on_error: record. Everything that can be checked is checked before the first request. The shared
work is in _send_api.py; put_api is the same tool sending PUT.

Why: docs/design/tools.md#post_api-and-put_api
"""

import decimal
from collections.abc import Mapping
from typing import Any

import polars as pl

from ..authoring import REGISTRY, ConfigField, Ports, ToolHelp, WorkedExample
from . import _send_api
from ._send_api import EXAMPLE_URL_VARIABLE, INPUT_PORT, POST, RESPONSES_PORT, example_server, responses_frame


class PostApi:
    """Send the rows on `rows` to a JSON web API with POST, and record each answer on `responses`."""

    name = POST.tool
    description = "Send rows to a web API as JSON with POST, one request per row or one for them all."
    category = "output"
    input_ports = (INPUT_PORT,)
    output_ports = (RESPONSES_PORT,)

    def config_template(self) -> Mapping[str, ConfigField]:
        return _send_api.config_template(POST)

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use post_api to send rows to a web API that takes JSON, such as adding new invoices to "
                "another system. Each row is sent as its own POST, its body the row as a JSON object, or "
                "every row goes in one POST with send: all_rows. Each answer becomes a row on `responses`, "
                "with its status. A POST usually adds something new: use put_api to replace what is at an "
                "address."
            ),
            examples=(_per_row_example(), _all_rows_example()),
            notes=(
                *_send_api.shared_notes(POST),
                "Retries: 'too many requests' (429) and 'unavailable' (503) are sent again up to 'retries' "
                "times, waiting as long as the Retry-After header says, or 1, 2, 4 seconds without it. Those "
                "two say the server did not take the request. Any other failure, 500, 502 and 504 included, "
                "is not sent again: the server may have acted on it, and a second POST could add a second "
                "record.",
            ),
            field_help=_send_api.field_help(),
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse an address set twice or not at all, a placeholder that cannot work, and settings that clash."""
        _send_api.validate_config(POST, config)

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse a missing column or variable, a type JSON cannot carry, or no rows, before any request."""
        _send_api.validate_inputs(POST, inputs, config)

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        return _send_api.execute(POST, inputs, config)


def _invoices() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "invoice": ["INV-1", "INV-2"],
            "partner": ["Partner A", "Partner B"],
            "amount": pl.Series([decimal.Decimal("1234.56"), decimal.Decimal("100.10")], dtype=pl.Decimal(38, 2)),
        }
    )


def _per_row_example() -> WorkedExample:
    sent = (
        '{"invoice":"INV-1","partner":"Partner A","amount":1234.56}',
        '{"invoice":"INV-2","partner":"Partner B","amount":100.10}',
    )
    return WorkedExample(
        scenario="add each invoice with its own request",
        configuration={"url_from": EXAMPLE_URL_VARIABLE, "url_path": "invoices"},
        explanation="Each row is sent as one POST to the address in INVOICES_API_URL with '/invoices' added. The "
        "server here answers 201 and sends back the body it was given, so `responses` shows exactly what was "
        "sent: the Decimal 100.10 arrives as 100.10.",
        inputs=Ports({INPUT_PORT: _invoices()}),
        outputs=Ports(
            {
                RESPONSES_PORT: responses_frame(
                    [
                        {
                            "row": position,
                            "method": "POST",
                            "url": "${INVOICES_API_URL}/invoices",
                            "status": 201,
                            "ok": True,
                            "body": body,
                            "error": None,
                        }
                        for position, body in enumerate(sent, start=1)
                    ]
                )
            }
        ),
        check_row_order=True,
        setup=example_server,
    )


def _all_rows_example() -> WorkedExample:
    return WorkedExample(
        scenario="send every invoice in one request",
        configuration={
            "url_from": EXAMPLE_URL_VARIABLE,
            "url_path": "invoices/batch",
            "send": "all_rows",
            "wrap_in": "items",
            "columns": ["invoice", "amount"],
        },
        explanation="One POST carries both rows as "
        '{"items": [{"invoice": "INV-1", "amount": 1234.56}, {"invoice": "INV-2", "amount": 100.10}]}. '
        "'columns' leaves the partner out. With one request for all rows, 'row' is null.",
        inputs=Ports({INPUT_PORT: _invoices()}),
        outputs=Ports(
            {
                RESPONSES_PORT: responses_frame(
                    [
                        {
                            "row": None,
                            "method": "POST",
                            "url": "${INVOICES_API_URL}/invoices/batch",
                            "status": 200,
                            "ok": True,
                            "body": '{"accepted": 2}',
                            "error": None,
                        }
                    ]
                )
            }
        ),
        check_row_order=True,
        setup=example_server,
    )


REGISTRY.register(PostApi())

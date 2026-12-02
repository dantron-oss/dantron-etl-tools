"""PutApi: send rows to a web API as JSON with PUT, usually one request per row to its own address.

A PUT replaces what is at its address, so the address usually holds a column, as in
'invoices/{invoice_id}'. Each answer becomes a row on `responses`. A failed request stops the run
unless on_error: record. The shared work is in _send_api.py; post_api is the same tool sending POST.

Why: docs/design/tools.md#post_api-and-put_api
"""

import decimal
from collections.abc import Mapping
from typing import Any

import polars as pl

from ..authoring import REGISTRY, ConfigField, Ports, ToolHelp, WorkedExample
from . import _send_api
from ._send_api import (
    EXAMPLE_TOKEN,
    EXAMPLE_TOKEN_VARIABLE,
    EXAMPLE_URL_VARIABLE,
    INPUT_PORT,
    PUT,
    RESPONSES_PORT,
    example_server,
    responses_frame,
)


class PutApi:
    """Send the rows on `rows` to a JSON web API with PUT, and record each answer on `responses`."""

    name = PUT.tool
    description = "Send rows to a web API as JSON with PUT, replacing what is at each row's address."
    category = "output"
    input_ports = (INPUT_PORT,)
    output_ports = (RESPONSES_PORT,)

    def config_template(self) -> Mapping[str, ConfigField]:
        return _send_api.config_template(PUT)

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use put_api to send rows to a web API that takes JSON, replacing what is at an address, "
                "such as updating each invoice in another system. The address usually names the row, as "
                "in 'invoices/{invoice_id}'. Each row is sent as its own PUT, its body the row as a JSON "
                "object, or every row goes in one PUT with send: all_rows. Each answer becomes a row on "
                "`responses`, with its status. Use post_api to add something new."
            ),
            examples=(_update_example(),),
            notes=(
                *_send_api.shared_notes(PUT),
                "Retries: a PUT leaves the same result however many times it arrives, so 'too many requests' "
                "(429) and a server failure (500, 502, 503, 504) are sent again up to 'retries' times, waiting "
                "as long as the Retry-After header says, or 1, 2, 4 seconds without it. post_api sends again "
                "only after 429 and 503.",
            ),
            field_help=_send_api.field_help(),
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse an address set twice or not at all, a placeholder that cannot work, and settings that clash."""
        _send_api.validate_config(PUT, config)

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse a missing column or variable, a type JSON cannot carry, or no rows, before any request."""
        _send_api.validate_inputs(PUT, inputs, config)

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        return _send_api.execute(PUT, inputs, config)


def _update_example() -> WorkedExample:
    return WorkedExample(
        scenario="update each invoice at its own address, carrying on past one that is not there",
        configuration={
            "url_from": EXAMPLE_URL_VARIABLE,
            "url_path": "invoices/{invoice}",
            "columns": ["partner", "amount"],
            "auth": {"kind": "bearer", "token_from": EXAMPLE_TOKEN_VARIABLE},
            "on_error": "record",
        },
        explanation="Each row is sent as one PUT to its own address, '/invoices/INV-1' and '/invoices/INV-9', with "
        "the token from INVOICES_API_TOKEN. The invoice fills the address, so 'columns' leaves it out of the body. "
        "The server has no INV-9 and answers 404; with on_error: record the run carries on, and that row has ok "
        "false. Without it, the run would stop there.",
        inputs=Ports(
            {
                INPUT_PORT: pl.DataFrame(
                    {
                        "invoice": ["INV-1", "INV-9"],
                        "partner": ["Partner A", "Partner B"],
                        "amount": pl.Series(
                            [decimal.Decimal("1234.56"), decimal.Decimal("100.10")], dtype=pl.Decimal(38, 2)
                        ),
                    }
                )
            }
        ),
        outputs=Ports(
            {
                RESPONSES_PORT: responses_frame(
                    [
                        {
                            "row": 1,
                            "method": "PUT",
                            "url": "${INVOICES_API_URL}/invoices/INV-1",
                            "status": 200,
                            "ok": True,
                            "body": '{"partner":"Partner A","amount":1234.56}',
                            "error": None,
                        },
                        {
                            "row": 2,
                            "method": "PUT",
                            "url": "${INVOICES_API_URL}/invoices/INV-9",
                            "status": 404,
                            "ok": False,
                            "body": '{"error": "no invoice INV-9"}',
                            "error": "HTTP 404 Not Found",
                        },
                    ]
                )
            }
        ),
        check_row_order=True,
        setup=lambda: example_server(**{EXAMPLE_TOKEN_VARIABLE: EXAMPLE_TOKEN}),
    )


REGISTRY.register(PutApi())

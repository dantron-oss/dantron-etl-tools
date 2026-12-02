"""ShowMessage: show a few lines of text at the end of a run, one line per row of a text column.

It changes no data and writes no file. The lines go to `shown`, so they are kept with the run, and
the command prints them once the run has finished.

Why: docs/design/tools.md#show_message
"""

from collections.abc import Mapping
from typing import Any, Final

import polars as pl

from ..authoring import (
    REGISTRY,
    ConfigError,
    ConfigField,
    DataError,
    Ports,
    ToolHelp,
    WorkedExample,
    require_columns,
)

#: The port the lines go to, and its one column.
SHOWN_PORT: Final[str] = "shown"
LINE_COLUMN: Final[str] = "line"
#: What `shown` holds when the input has no rows.
NO_LINES: Final[str] = "(no lines)"
#: Control characters, all but tab. Taken out of every line so a value cannot move the cursor or
#: change the colours of the terminal it is printed in. The same pattern serves Python's `re`.
CONTROL_CHARACTERS: Final[str] = "[\\x00-\\x08\\x0A-\\x1F\\x7F-\\x9F]"


def more_lines(count: int) -> str:
    """The last line shown when `count` lines did not fit under 'max_lines'."""
    noun = "line" if count == 1 else "lines"
    return f"... and {count:,} more {noun}, not shown here; this step's input has every one"


class ShowMessage:
    """Show the values of one text column as lines at the end of a run, and pass them on as `shown`."""

    name = "show_message"
    description = "Show a few lines of text when the run ends, one per row, such as a total or a count."
    # Terminal, like the writers, but it writes nothing: a preview runs it.
    category = "output"
    input_ports = ("rows",)
    output_ports = (SHOWN_PORT,)

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "column": ConfigField(
                type="string",
                description="The text column to show. Each row's value is one line, in row order.",
                required=True,
                non_empty=True,
            ),
            "title": ConfigField(
                type="string",
                description="A heading shown above the lines. Left out, there is none.",
            ),
            "max_lines": ConfigField(
                type="integer",
                description="The most lines to show. Past it, one last line says how many more there are.",
                default=50,
            ),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use show_message to see a few key lines when a run ends, without opening its output, "
                "such as '3 invoices due; total 1,234.56', or one line per row that needs a look. "
                "Build each line first with formula, concat or format_number, then point 'column' at it. "
                "The command prints the lines after the run's other output, under the step's id and "
                "'title'. The lines also go to `shown`, so the viewer shows them with the run. It is "
                "Alteryx's Message tool. It never stops a run: that is assert_rows."
            ),
            examples=(_summary_example(), _cut_short_example()),
            notes=(
                "It mirrors RAISE NOTICE in a SQL procedure: it reports text and changes no data. It "
                "writes no file, so a preview runs it too.",
                "The lines are printed only when the whole run finishes. A run that stops prints none.",
                "Lines past 'max_lines' are not dropped quietly: the last line says how many more there "
                "are. With exactly 'max_lines' rows, every row is shown and there is no such line.",
                "No rows shows '(no lines)'. That is not an error.",
                "A null value is refused, naming its row, because a missing line would go unseen. An "
                "empty text value is a blank line.",
                "Each value is shown as it is. Control characters other than tab are taken out, so a "
                "value cannot change the terminal it is printed in.",
                "A column that is not text is refused: build the line with formula, concat or "
                "format_number first.",
            ),
            field_help={
                "column": "A text column, such as one a formula built with concat(format_number([count], 0, "
                "',', '.'), ' invoices due; total ', format_number([total], 2, ',', '.')).",
                "title": "For example 'Invoices due'. Printed above the lines.",
                "max_lines": "A whole number, at least 1. The default, 50, keeps a long list from "
                "filling the screen.",
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse a 'max_lines' below 1, which would show nothing."""
        limit = config["max_lines"]
        if limit < 1:
            raise ConfigError(
                f"config field 'max_lines' is {limit}, and it must be at least 1; showing no lines "
                f"would hide every one"
            )

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse a column that is missing or does not hold text."""
        frame = inputs["rows"]
        column = config["column"]
        require_columns(frame, [column], "column", "rows")
        dtype = frame.schema[column]
        if dtype != pl.String:
            raise ConfigError(
                f"config field 'column' names column {column!r}, which holds {dtype}, not text. Build the "
                f"line as text first, with formula, concat or format_number"
            )

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        """The column's values as lines, cut at 'max_lines' with a line saying how many more there are."""
        frame = inputs["rows"]
        column = config["column"]
        values = frame.get_column(column)
        missing = values.is_null()
        if missing.any():
            first = int(missing.arg_true()[0]) + 1
            raise DataError(
                f"config field 'column' names column {column!r}, which has no value at row {first} "
                f"(counting from 1), so there is no line to show. Give it a value, such as '' for a "
                f"blank line, or filter the row out first",
                offending=frame.filter(missing),
                total=frame.height,
            )
        lines = values.str.replace_all(CONTROL_CHARACTERS, "").alias(LINE_COLUMN)
        limit = config["max_lines"]
        if frame.height == 0:
            lines = pl.Series(LINE_COLUMN, [NO_LINES], dtype=pl.String)
        elif frame.height > limit:
            extra = pl.Series(LINE_COLUMN, [more_lines(frame.height - limit)], dtype=pl.String)
            lines = pl.concat([lines.head(limit), extra])
        return Ports({SHOWN_PORT: lines.to_frame()})


def _summary_example() -> WorkedExample:
    inputs = Ports(
        {
            "rows": pl.DataFrame(
                {"region": ["North", "South"], "line": ["2 invoices due; total 1,000.00", "1 invoice due; total 234.56"]}
            )
        }
    )
    outputs = Ports(
        {SHOWN_PORT: pl.DataFrame({LINE_COLUMN: ["2 invoices due; total 1,000.00", "1 invoice due; total 234.56"]})}
    )
    return WorkedExample(
        scenario="show what is due by region when the run ends",
        configuration={"column": "line", "title": "Invoices due"},
        explanation="A group_by counted and totalled the invoices by region, and a formula wrote each line with "
        "concat and format_number. The command prints 'Invoices due' and then the two lines.",
        inputs=inputs,
        outputs=outputs,
    )


def _cut_short_example() -> WorkedExample:
    inputs = Ports({"rows": pl.DataFrame({"finding": ["Partner A: no address", "Partner B: no address", "Partner C: no address"]})})
    outputs = Ports(
        {SHOWN_PORT: pl.DataFrame({LINE_COLUMN: ["Partner A: no address", more_lines(2)]})}
    )
    return WorkedExample(
        scenario="show one line per finding, but no more than one",
        configuration={"column": "finding", "max_lines": 1},
        explanation="Three rows and 'max_lines: 1': the first line is shown, then a line saying 2 more were "
        "not shown. Nothing is dropped without a word.",
        inputs=inputs,
        outputs=outputs,
    )


REGISTRY.register(ShowMessage())

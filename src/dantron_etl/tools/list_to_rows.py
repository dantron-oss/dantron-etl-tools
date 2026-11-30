"""ListToRows: make a table from a list, one row per item, from a run setting or typed text.

It starts a table, like read_csv, but from a list a person types for one run rather than a file.
Nothing typed gives zero rows with the columns still there, so later joins and checks run as usual.

Why: docs/design/tools.md#list_to_rows
"""

from collections.abc import Mapping, Sequence
from typing import Any, Final

import polars as pl

from ..authoring import (
    REGISTRY,
    ConfigError,
    ConfigField,
    Ports,
    ToolHelp,
    WorkedExample,
    require_not_blank,
)

_DEFAULT_SEPARATOR: Final[str] = ";"


class ListToRows:
    """Make the `rows` port from `text` split on a separator, or from a `values` list."""

    name = "list_to_rows"
    description = "Make a table from a list: one row per item, from a run setting or typed text."
    # It starts a table, like the read tools.
    category = "input"
    input_ports = ()
    output_ports = ("rows",)

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "text": ConfigField(
                type="string",
                description="The list as text, such as \"${rules.names_to_add}\". Give this or 'values', not both.",
            ),
            "values": ConfigField(
                type="array",
                description="The list as a list of text, such as \"${rules.names_to_add}\" where the rule "
                "is a list. Give this or 'text', not both.",
            ),
            "separator": ConfigField(
                type="string",
                description="What separates the items in 'text'. Leave it out for ';'. Only with 'text'.",
                non_empty=True,
            ),
            "column": ConfigField(
                type="string",
                description="The name of the column the items go into. It holds text.",
                required=True,
            ),
            "trim": ConfigField(
                type="boolean",
                description="Remove spaces, tabs and line breaks at both ends of each item.",
                default=True,
            ),
            "drop_blank": ConfigField(
                type="boolean",
                description="Leave out items that are empty, after trimming when 'trim' is on.",
                default=True,
            ),
            "position_column": ConfigField(
                type="string",
                description="When given, a whole-number column numbering the kept items 1, 2, 3 in the order typed.",
            ),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use list_to_rows to turn a short list into a table, one row per item. The list is "
                "usually a run setting, such as the names to add this run, typed as 'A;B'. The table "
                "can then be joined, filtered and checked like any other. Use it for a list a person "
                "types for one run. For a list that lives in a file, use read_csv."
            ),
            examples=(_two_items_example(), _trim_and_blanks_example(), _nothing_typed_example()),
            notes=(
                "Nothing typed is normal, not an error. Empty text, text of only spaces, or an empty "
                "list gives zero rows, and the columns are still there. A join against it then "
                "behaves as a join against an empty table.",
                "Items come out in the order typed. Case is kept and duplicates are kept: use "
                "remove_duplicates or normalize_text after it for those.",
                "There is no quoting. An item cannot hold the separator, so pick a separator no item uses.",
                "Every item in 'values' must be text. A number, a date or true/false is refused rather "
                "than turned into text quietly: quote it in the file, or convert the column with "
                "cast_columns afterwards.",
                "A rule left blank in a settings file (a name with nothing after the colon) is read "
                "by YAML as no value at all, and is refused like a step given no list. Write '' for "
                "empty text, or [] for an empty list.",
                "With 'trim' and 'drop_blank' both off, it splits like SQL's string_to_table: every "
                "item kept exactly as typed, an empty one as empty text, never null.",
            ),
            field_help={
                "text": "Usually a whole rule reference, \"${rules.names_to_add}\", where the rule holds "
                "text such as 'A;B'.",
                "values": "Usually a whole rule reference to a rule that is a list, such as a chain "
                "parameter whose default is [A, B].",
                "separator": "Any text of one character or more, such as ',' or ' | '.",
                "column": "For example: name.",
                "trim": "Inner spaces are kept: '  A  B ' becomes 'A  B'.",
                "drop_blank": "Turn it off only if an empty item means something.",
                "position_column": "Counts only the items kept, so it runs 1 to the number of rows with no gaps.",
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse a list given twice or not at all, a separator with 'values', and bad column names."""
        text, values = config["text"], config["values"]
        if text is None and values is None:
            raise ConfigError(
                "list_to_rows needs config field 'text' or 'values', and neither has a value. If it "
                "names a rule left blank in a settings file, YAML reads that as no value: write '' "
                "for empty text, or [] for an empty list"
            )
        if text is not None and values is not None:
            raise ConfigError("list_to_rows needs exactly one of config fields 'text' and 'values', but both were given")
        if values is not None and config["separator"] is not None:
            raise ConfigError(
                "config field 'separator' splits 'text', but this step gives 'values', which is "
                "already a list. Leave 'separator' out"
            )
        if values is not None:
            _refuse_item_that_is_not_text(values)
        require_not_blank(config["column"], "column")
        position = config["position_column"]
        if position is not None:
            require_not_blank(position, "position_column")
            if position == config["column"]:
                raise ConfigError(
                    f"config field 'position_column' is {position!r}, the same name as 'column'. "
                    f"Give the numbers a column of their own"
                )

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        return None

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        items = _items(config)
        if config["trim"]:
            items = items.str.strip_chars()
        if config["drop_blank"]:
            items = items.filter(items.str.len_chars() > 0)
        frame = items.alias(config["column"]).to_frame()
        position = config["position_column"]
        if position is not None:
            frame = frame.with_columns(pl.int_range(1, pl.len() + 1, dtype=pl.Int64).alias(position))
        return Ports({"rows": frame})


def _items(config: Mapping[str, Any]) -> pl.Series:
    """Every item as given, before trimming or dropping, as one text series."""
    if config["values"] is not None:
        return pl.Series("item", config["values"], dtype=pl.String)
    text: str = config["text"]
    if not text.strip():
        # Nothing typed. Splitting '' would give one empty item, which 'drop_blank: false' would keep.
        return pl.Series("item", [], dtype=pl.String)
    separator = config["separator"] if config["separator"] is not None else _DEFAULT_SEPARATOR
    return pl.Series("item", [text], dtype=pl.String).str.split(separator, inclusive=False).explode(empty_as_null=False)


def _refuse_item_that_is_not_text(values: Sequence[Any]) -> None:
    """Refuse the first item of 'values' that is not text, naming it and its place in the list."""
    for position, item in enumerate(values, start=1):
        if isinstance(item, str):
            continue
        kind = "no value (null)" if item is None else f"{item!r}, which is {type(item).__name__}, not text"
        raise ConfigError(
            f"config field 'values' must hold only text, but item {position} is {kind}. Quote it in "
            f"the file, such as '2026-01', or leave it out; convert the column with cast_columns afterwards"
        )


def _example(scenario: str, configuration: Mapping[str, Any], explanation: str, rows: pl.DataFrame) -> WorkedExample:
    return WorkedExample(
        scenario=scenario,
        configuration=configuration,
        explanation=explanation,
        inputs=Ports({}),
        outputs=Ports({"rows": rows}),
        check_row_order=True,
    )


def _two_items_example() -> WorkedExample:
    return _example(
        "make a table of the two names typed for this run",
        {"text": "PARTNER A;PARTNER B", "column": "name"},
        "The text is split on ';', the default separator. Each name becomes one row, in the order typed.",
        pl.DataFrame({"name": ["PARTNER A", "PARTNER B"]}),
    )


def _trim_and_blanks_example() -> WorkedExample:
    return _example(
        "a list typed with stray spaces and empty places, numbered",
        {"text": " PARTNER A ; ;PARTNER B; ", "column": "name", "position_column": "position"},
        "The spaces around each name are removed, and the two empty places are left out. The kept "
        "names are numbered 1 and 2.",
        pl.DataFrame({"name": ["PARTNER A", "PARTNER B"], "position": [1, 2]}),
    )


def _nothing_typed_example() -> WorkedExample:
    return _example(
        "nothing was typed for this run",
        {"text": "", "column": "name"},
        "An empty setting gives no rows. The 'name' column is still there, so a join against it "
        "works and finds nothing.",
        pl.DataFrame({"name": []}, schema={"name": pl.String}),
    )


REGISTRY.register(ListToRows())

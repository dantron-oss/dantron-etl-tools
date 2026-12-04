"""JsonToRows: turn a JSON list held in a column into rows, one row per item.

read_json and get_api keep a nested list as its JSON text. This tool reads that text back: each
item of the list becomes a row, beside the parent row's 'keep' columns, its keys made into columns
by read_json's rules. A parent whose list is empty or null goes, whole, to `no_items`.

Why: docs/design/tools.md#json_to_rows
"""

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final

import polars as pl

from ..column_types import DECLARED_TYPES
from ..authoring import (
    REGISTRY,
    ConfigError,
    ConfigField,
    DataError,
    Ports,
    ToolHelp,
    WorkedExample,
    require_columns,
    require_not_blank,
)
from ._declared_types import validate_column_types
from ._json_records import (
    RepeatedKey,
    check_fields,
    flattened_or_clash,
    found_at,
    kind_of,
    parse,
    picked_fields,
    records_frame,
)
from ._picked_columns import (
    FILL_BLANK,
    MISSING_COLUMNS,
    MISSING_EVERYWHERE,
    REFUSE,
    check_fill_blank_has_a_list,
    check_missing_everywhere,
)

_TOOL: Final[str] = "json_to_rows"
#: How many characters of a row's text a refusal shows.
_HELD_CHARS: Final[int] = 60
#: The name a refusal gives a row's place in the input, counted from 1.
_ROW: Final[str] = "input row"


class _ItemProblem(Exception):
    """One row's list could not be read; the text says why."""


class JsonToRows:
    """Turn the JSON list in `column` into rows on `rows`; parents with no items go to `no_items`."""

    name = _TOOL
    description = "Turn a JSON list held in a column into rows: one row per item, beside its parent's columns."
    # It changes the table's shape, one row into many, like unpivot and expand_date_range.
    category = "transform"
    input_ports = ("rows",)
    output_ports = ("rows", "no_items")

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "column": ConfigField(
                type="string",
                description="The text column holding the JSON list, such as 'lines'.",
                required=True,
                non_empty=True,
            ),
            "keep": ConfigField(
                type="array",
                description="The columns of the parent row repeated on each of its item rows, in this order, "
                "such as [order_id]. Write [] to keep none.",
                required=True,
                items=ConfigField(type="string", description="One input column.", non_empty=True),
            ),
            "records_at": ConfigField(
                type="string",
                description="Where the list sits inside each row's JSON, as keys joined with dots, such as "
                "'data.items'. Left out, the whole text is the list.",
                non_empty=True,
            ),
            "key_column": ConfigField(
                type="string",
                description="When the items are an object of objects keyed by name, such as {\"0\": {...}, "
                "\"1\": {...}}: the column each item's key goes in. Each inner object becomes a row.",
                non_empty=True,
            ),
            "position_column": ConfigField(
                type="string",
                description="When given, a whole-number column numbering each parent's items 1, 2, 3 in the "
                "list's order.",
                non_empty=True,
            ),
            "value_column": ConfigField(
                type="string",
                description="For a list of plain values, such as [\"a\", \"b\"]: the column each value goes in. "
                "Left out, each item must be an object.",
                non_empty=True,
            ),
            "fields": ConfigField(
                type="array",
                description="Only these keys of each item, in this order, each a column named as written, such as "
                "[sku, rate.v]. Left out, every key of every item is a column.",
                items=ConfigField(type="string", description="One key, with dots for a nested key.", non_empty=True),
                non_empty=True,
            ),
            MISSING_COLUMNS: ConfigField(
                type="string",
                description="With 'fields': what to do when an item lacks one of them. 'refuse' (left out) stops "
                "the run, naming the row; 'fill_blank' leaves that item's row blank in it.",
                default=REFUSE,
                enum=(REFUSE, FILL_BLANK),
            ),
            MISSING_EVERYWHERE: ConfigField(
                type="string",
                description=f"With '{MISSING_COLUMNS}: {FILL_BLANK}': what to do when no item at all has one of the "
                "'fields'. 'refuse' (left out) stops the run, as the name is most likely a typo; 'fill_blank' "
                "gives a column that is blank on every row.",
                default=REFUSE,
                enum=(REFUSE, FILL_BLANK),
            ),
            "column_types": ConfigField(
                type="array",
                description="Item columns whose worked-out type is wrong, with the type they should be.",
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
                            description="For a date or time: how it is written, such as '%d/%m/%Y'. Left out, a "
                            "Date reads 2026-11-30; a Datetime 2026-11-30, 2026-11-30 14:05 or 2026-11-30T14:05:09.5; "
                            "a Time 14:05 or 14:05:09.5.",
                            non_empty=True,
                        ),
                    },
                ),
            ),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use json_to_rows when a column holds a JSON list, such as an order's lines kept as text by "
                "read_json or get_api. Each item of the list becomes a row on `rows`: first the parent's 'keep' "
                "columns, then 'position_column', then 'key_column', then one column per key of the item, named "
                "and typed as read_json names and types them. 'records_at' says where the list sits inside each "
                "row's JSON. A parent whose list is empty or null goes, whole and unchanged, to `no_items`. This "
                "is Alteryx's JSON Parse, for a list."
            ),
            examples=(_order_lines_example(), _plain_values_example(), _fields_example(), _keyed_example()),
            notes=(
                "It follows SQL's lateral join over a JSON array (CROSS JOIN LATERAL "
                "jsonb_array_elements): one row per item, beside its parent's columns. Unlike that join, a "
                "parent with no items is not dropped silently: a list that is [] or a null cell sends the whole "
                "input row to `no_items`. Every other row goes to `rows` only.",
                "Rows come out in the input's order, each parent's items in the list's order. "
                "'position_column' numbers them 1, 2, 3 within each parent.",
                "Each item is read as read_json reads a record. A nested object's keys become columns named "
                "with dots, such as 'rate.v'. A list inside an item is kept as its JSON text, so a second "
                "json_to_rows step on that column turns it into rows of its own, such as an order line's "
                "taxes. A key missing from an item is null in its row.",
                "A column's type is worked out from its values across every item: whole numbers (Int64), "
                "decimals (Float64), true/false or text. 'column_types' says otherwise, as in read_json. A "
                "Decimal is built from the number exactly as the text wrote it, never through a float, so "
                "10.50 stays 10.50.",
                "fields: [sku, amount] reads only those keys of each item, one column each, in that order, "
                "named as written; a dotted name reaches into a nested object. A field an item lacks stops the "
                "run, naming the row, unless missing_columns: fill_blank. A field no item has at all is still "
                "refused, as a typo, unless missing_everywhere: fill_blank too. A field holding an object is "
                "refused; name its keys instead. A field holding a list is kept as its JSON text. "
                "'column_types' may then name only fields.",
                "value_column reads a list of plain values, such as [\"North\", \"South\"] or [1, 2]: one row "
                "per value, in that column, typed from the values. Without it, a plain value in a list is "
                "refused; with it, an object is. A list mixing objects and plain values is refused either way. "
                "With value_column, 'fields' and 'missing_columns' are refused, and 'column_types' may name only "
                "the value column.",
                "records_at: data.items reads the list at that place inside each row's JSON, by read_json's "
                "rules: keys joined with dots, and a key that holds dots itself read whole when present. Left "
                "out, the whole text is the list. A row whose JSON has no such place, or holds null, [] or {} "
                "there, goes to `no_items`, as a jsonb_typeof guard would leave it out in SQL: there is no list "
                "to read. JSON that is not an object has no such place either. A plain value there, such as "
                "text, a number or true/false, is refused, naming the row.",
                "Some JSON writes a list as an object keyed by name, such as {\"0\": {...}, \"1\": {...}}. "
                "key_column reads such an object of objects, as read_json's key_column does: one row per inner "
                "object, in the order written, its key as text in key_column. Without key_column, an object "
                "where the list should be is refused, saying to give it. With key_column, a list that is not "
                "empty is refused, as it has no keys to put in the column; an empty list or an empty object "
                "goes to `no_items`. With value_column too, an object of plain values, such as {\"a\": 1, "
                "\"b\": 2}, gives one row per key and value; a mix of objects and plain values is refused.",
                "Refused when a row is read, before anything is written, naming each row by its place in the "
                "input (counted from 1) and its 'keep' values, with what it held: text that is not valid JSON "
                "(with the line and column), blank text, JSON that is not a list, an item of the wrong kind, an "
                "object naming one key twice, and NaN or Infinity, which JSON does not allow.",
                "Refused before any row is read: a 'column' that is not text, a 'keep' column the input lacks, "
                "'keep' naming 'column' itself (its text would repeat on every row; nobody needs it), and any "
                "two of 'keep', 'position_column', 'value_column', 'key_column' and 'fields' naming one column. "
                "An item key that clashes with a 'keep' column, 'position_column' or 'key_column' is refused when "
                "it is read, naming the key and the rows.",
                "Without 'fields', the item columns come from the items. With no items at all, `rows` has "
                "only the 'keep', 'position_column' and 'key_column' columns. List the keys in 'fields' when later steps "
                "need the item columns whatever the data holds: they are then there with no rows, typed by "
                "'column_types' or as text.",
                "It reads each row's text with Python's JSON reader, one row at a time, like format_number "
                "and uuid5. That is the known exception to working a column at a time; 100,000 rows of three "
                "items each take a few seconds.",
            ),
            field_help={
                "column": "For example 'lines', holding [{\"sku\": \"P1\", \"qty\": 2}] on each order. It must "
                "be a text column.",
                "keep": "For example [order_id, placed_on]. Leave out the column being read: it is refused.",
                "records_at": "For example 'items', for {\"items\": [...]} in each row, or "
                "'data.items' one level further in.",
                "key_column": "For example 'item_key', for {\"0\": {\"sku\": \"P1\"}, \"1\": {\"sku\": "
                "\"P2\"}}. The key is text.",
                "position_column": "For example 'line_number'. It starts at 1 for each parent.",
                "value_column": "For example 'region', for a list such as [\"North\", \"South\"].",
                "fields": "For example [sku, qty], to read {\"sku\": \"P1\", \"qty\": 2, \"note\": \"x\"} as one "
                "row with those two columns.",
                MISSING_COLUMNS: "For example fill_blank, when only some items carry a key, such as a discount.",
                MISSING_EVERYWHERE: "For example fill_blank, when no item in this run may carry a key that later "
                "ones will.",
                "column_types": "For example [{column: amount, type: Decimal, places: 2}].",
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse two settings naming one column, 'keep' naming the source, and settings that do not go together."""
        column, keep = config["column"], config["keep"]
        position, value, key = config["position_column"], config["value_column"], config["key_column"]
        column_types = config["column_types"] or []
        validate_column_types(_TOOL, column_types)
        for index, name in enumerate(keep):
            if name in keep[:index]:
                raise ConfigError(
                    f"config field 'keep' names {name!r} twice, as entries {keep.index(name) + 1} and {index + 1}; "
                    "list each column once"
                )
        if column in keep:
            raise ConfigError(
                f"config field 'keep' names {column!r}, the column config field 'column' reads; its JSON text would "
                "repeat on every item row. Leave it out of 'keep'"
            )
        added = (("position_column", position), ("value_column", value), ("key_column", key))
        for setting, name in added:
            if name is None:
                continue
            require_not_blank(name, setting)
            if name == column:
                raise ConfigError(
                    f"config field {setting!r} names {name!r}, the column config field 'column' reads; give the "
                    f"new column a name of its own"
                )
            if name in keep:
                raise ConfigError(
                    f"config field {setting!r} names {name!r}, which config field 'keep' also names; one column "
                    "cannot hold both. Rename one of them"
                )
        for first, (setting, name) in enumerate(added):
            for other, other_name in added[first + 1 :]:
                if name is not None and name == other_name:
                    raise ConfigError(
                        f"config fields {setting!r} and {other!r} both name {name!r}; one column cannot hold both. "
                        "Give each a name of its own"
                    )
        declared = [entry["column"] for entry in column_types]
        if value is not None:
            _check_value_column_settings(config, declared)
            return
        fields = config["fields"]
        if fields is not None:
            check_fields(_TOOL, config, "list")
            for setting, name in [("keep", name) for name in keep] + [("position_column", position), ("key_column", key)]:
                if name is not None and name in fields:
                    raise ConfigError(
                        f"config field 'fields' names {name!r}, which config field {setting!r} also names; one "
                        "column cannot hold both. Rename one of them"
                    )
        check_fill_blank_has_a_list(_TOOL, config, "fields")
        check_missing_everywhere(_TOOL, config)
        for name in declared:
            if name in keep or name in (position, key):
                setting = "keep" if name in keep else "position_column" if name == position else "key_column"
                raise ConfigError(
                    f"{_TOOL} declares column_types for column {name!r}, which config field {setting!r} names; "
                    "column_types gives the type of an item's columns"
                )

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse a 'column' that is missing or not text, and a 'keep' column the input lacks."""
        frame = inputs["rows"]
        column = config["column"]
        require_columns(frame, [column], "column", "rows")
        dtype = frame.schema[column]
        if dtype != pl.String:
            raise ConfigError(
                f"config field 'column' names {column!r}, which holds {dtype}, not text; json_to_rows reads a JSON "
                "list written as text. Cast it to String first, or name the column that holds the JSON"
            )
        require_columns(frame, config["keep"], "keep", "rows")

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        frame = inputs["rows"]
        column, keep = config["column"], config["keep"]
        position = config["position_column"]
        fields = config["fields"]
        fill_blank = config[MISSING_COLUMNS] == FILL_BLANK
        parents: list[int] = []
        places: list[int] = []
        items: list[Any] = []
        keys: list[str] = []
        no_items: list[bool] = []
        problems: list[tuple[int, str]] = []
        found: set[str] = set()
        for index, text in enumerate(frame.get_column(column).to_list()):
            if text is None:
                no_items.append(True)
                continue
            try:
                read, read_keys = _items_of(text, config, fill_blank, found)
            except _ItemProblem as problem:
                problems.append((index, str(problem)))
                no_items.append(False)
                continue
            no_items.append(not read)
            parents.extend([index] * len(read))
            places.extend(range(1, len(read) + 1))
            items.extend(read)
            keys.extend(read_keys)
        if problems:
            raise DataError(
                f"{_TOOL} cannot read the JSON list in column {column!r} of some rows",
                offending=_rows_shown(frame, problems, keep, column),
                total=frame.height,
            )
        if fields is not None and fill_blank and items and config[MISSING_EVERYWHERE] != FILL_BLANK:
            nowhere = [name for name in fields if name not in found]
            if nowhere:
                raise ConfigError(
                    f"{_TOOL} found no {', '.join(map(repr, nowhere))} (fields) in any of the {len(items)} item(s) "
                    f"read. A field no item has is most likely a typo, so it is refused even with "
                    f"'{MISSING_COLUMNS}: {FILL_BLANK}'. Set '{MISSING_EVERYWHERE}: {FILL_BLANK}' when no item "
                    "having it is right"
                )
        item_frame = _item_frame(items, config)
        _refuse_clashing_keys(frame, item_frame, items, parents, config)
        index = pl.Series("index", parents, dtype=pl.Int64)
        series = [frame.get_column(name).gather(index) for name in keep]
        if position is not None:
            series.append(pl.Series(position, places, dtype=pl.Int64))
        if config["key_column"] is not None:
            series.append(pl.Series(config["key_column"], keys, dtype=pl.String))
        series.extend(item_frame.get_columns())
        if items and not series:
            raise DataError(
                f"{_TOOL} found items with no keys, and neither 'keep' nor 'position_column' adds a column, so "
                "the item rows would have nothing to show. Set position_column to count them",
                offending=None,
                total=frame.height,
            )
        return Ports({"rows": pl.DataFrame(series), "no_items": frame.filter(pl.Series(no_items, dtype=pl.Boolean))})


def _check_value_column_settings(config: Mapping[str, Any], declared: Sequence[str]) -> None:
    """Refuse 'fields', 'missing_columns' and a column_types entry for another column, beside 'value_column'."""
    value = config["value_column"]
    if config["fields"] is not None:
        raise ConfigError(
            f"{_TOOL} takes 'value_column' or 'fields', not both: value_column reads a list of plain values, "
            "which have no keys to pick"
        )
    for setting in (MISSING_COLUMNS, MISSING_EVERYWHERE):
        if config[setting] == FILL_BLANK:
            raise ConfigError(
                f"{_TOOL} config field {setting!r} is '{FILL_BLANK}', but it is only used with 'fields', and "
                "value_column reads plain values, which have no keys. Leave it out"
            )
    others = [name for name in declared if name != value]
    if others:
        raise ConfigError(
            f"{_TOOL} declares column_types for column(s) {', '.join(map(repr, others))}; with value_column "
            f"{value!r} the items give that one column only"
        )


def _items_of(
    text: str, config: Mapping[str, Any], fill_blank: bool, found: set[str]
) -> tuple[list[Any], list[str]]:
    """One row's items, as flat records or as plain values, and their keys under 'key_column'.

    No items is an empty list: the row goes to `no_items`. Raises ``_ItemProblem`` saying why a row
    cannot be read.
    """
    document = _document(text)
    records_at, key_column, plain = config["records_at"], config["key_column"], config["value_column"] is not None
    where = ""
    if records_at is not None:
        present, document = found_at(document, records_at)
        # Like a jsonb_typeof guard: no list there is no items, not a refusal.
        if not present or document is None or document == [] or document == {}:
            return [], []
        where = f" at records_at {records_at!r}"
    if isinstance(document, dict):
        if key_column is None:
            raise _ItemProblem(
                f"holds an object{where} (keys: {', '.join(document) or 'none'}) where the list should be. To read "
                "each inner object as a row, give key_column to read an object of objects"
            )
        keys, entries = list(document), list(document.values())
    elif isinstance(document, list):
        if key_column is not None and document:
            raise _ItemProblem(
                f"holds a list{where}, and key_column {key_column!r} reads an object of objects keyed by name; a "
                "list has no keys. Leave key_column out to read the list"
            )
        keys, entries = [], document
    else:
        raise _ItemProblem(f"holds {kind_of(document)}{where}, not a list")
    label = _Labels(keys)
    objects = [number for number, item in enumerate(entries, start=1) if isinstance(item, dict)]
    if plain:
        if objects:
            raise _ItemProblem(_wrong_kind(entries, objects[0], label, plain=True))
        return entries, keys
    others = [number for number, item in enumerate(entries, start=1) if not isinstance(item, dict)]
    if others:
        raise _ItemProblem(_wrong_kind(entries, others[0], label, plain=False))
    if config["fields"] is not None:
        place = f"records_at {records_at!r} in {config['column']!r}" if records_at else f"the list in {config['column']!r}"
        picked = picked_fields(
            entries,
            config["fields"],
            place,
            _ItemProblem,
            fill_blank=fill_blank,
            found=found,
            lists_of_objects=True,
        )
        return picked, keys
    flat: list[dict[str, Any]] = []
    for number, item in enumerate(entries, start=1):
        record, twice = flattened_or_clash(item)
        if twice is not None:
            raise _ItemProblem(
                f"{label(number)} gives column {twice!r} twice: once as a key holding a dot and once as a nested key"
            )
        flat.append(record)
    return flat, keys


class _Labels:
    """How a refusal names an item: 'item 2' in a list, 'the item under key 'b'' in an object of objects."""

    def __init__(self, keys: Sequence[str]) -> None:
        self.keys = keys

    def __call__(self, number: int) -> str:
        return f"the item under key {self.keys[number - 1]!r}" if self.keys else f"item {number}"


def _document(text: str) -> Any:
    """``text`` read as JSON, or ``_ItemProblem`` saying what is wrong, with the line and column."""
    if not text.strip():
        raise _ItemProblem("is blank, which is not valid JSON; a row with no items holds [] or null")
    try:
        return parse(text, unique_keys=True)
    except json.JSONDecodeError as error:
        raise _ItemProblem(f"is not valid JSON: {error.msg} at line {error.lineno}, column {error.colno}") from None
    except RepeatedKey as error:
        raise _ItemProblem(
            f"has an object naming the key {error.key!r} twice, and reading it would keep only the last"
        ) from None
    except ValueError as error:
        raise _ItemProblem(f"cannot be read: {error}") from None
    except RecursionError:
        raise _ItemProblem("is nested too deeply to read") from None


def _wrong_kind(entries: Sequence[Any], number: int, label: _Labels, *, plain: bool) -> str:
    """Why item ``number`` cannot be read: an object under value_column, or a plain value without it."""
    item = entries[number - 1]
    holder = "an object" if label.keys else "a list"
    mixed = any(isinstance(other, dict) != isinstance(item, dict) for other in entries)
    if mixed:
        return (
            f"has {holder} mixing objects and plain values: {label(number)} is {kind_of(item)}; its items must be "
            "all objects or all plain values"
        )
    if plain:
        return (
            f"has an object as {label(number)} (keys: {', '.join(item) or 'none'}); value_column reads plain values. "
            "Leave value_column out to read each object as a row"
        )
    return (
        f"has {kind_of(item)} as {label(number)}, not an object. For plain values, name the column they go in with "
        "value_column"
    )


def _item_frame(items: Sequence[Any], config: Mapping[str, Any]) -> pl.DataFrame:
    """The items' own columns, one row per item: typed as declared, or worked out from every value."""
    column_types = config["column_types"] or []
    value = config["value_column"]
    if value is not None:
        records = [{value: item} for item in items]
        return records_frame(_TOOL, records, column_types, False, source="data", fields=[value])
    if config["fields"] is not None:
        return records_frame(_TOOL, items, column_types, False, source="data", fields=config["fields"])
    if not items:
        return pl.DataFrame()
    return records_frame(_TOOL, items, column_types, False, source="data")


def _refuse_clashing_keys(
    frame: pl.DataFrame, item_frame: pl.DataFrame, items: Sequence[Any], parents: Sequence[int], config: Mapping[str, Any]
) -> None:
    """Refuse an item key that is also a 'keep' column, 'position_column' or 'key_column', naming the key and the rows."""
    taken = {name: "keep" for name in config["keep"]}
    for setting in ("position_column", "key_column"):
        if config[setting] is not None:
            taken[config[setting]] = setting
    for name in item_frame.columns:
        setting = taken.get(name)
        if setting is None:
            continue
        rows = sorted({parent for item, parent in zip(items, parents) if isinstance(item, dict) and name in item})
        problem = f"an item has the key {name!r}, the column config field {setting!r} names"
        raise DataError(
            f"{_TOOL} found item key {name!r}, which config field {setting!r} also names; one column cannot hold "
            "both. Rename the column in config, or read the items with 'fields' to leave the key out",
            offending=_rows_shown(frame, [(row, problem) for row in rows], config["keep"], config["column"]),
            total=frame.height,
        )


def _rows_shown(frame: pl.DataFrame, problems: Sequence[tuple[int, str]], keep: Sequence[str], column: str) -> pl.DataFrame:
    """The rows a refusal names: each one's place in the input, its 'keep' values, what was wrong and what it held."""
    indices = [index for index, _ in problems]
    kept = frame.select(keep)[indices].to_dicts() if keep else [{} for _ in indices]
    texts = frame.get_column(column).gather(pl.Series(indices, dtype=pl.Int64)).to_list()
    shown: list[dict[str, Any]] = []
    for (index, problem), values, text in zip(problems, kept, texts):
        row: dict[str, Any] = {_ROW: index + 1}
        for name, held in values.items():
            row.setdefault(name, held)
        row.setdefault("problem", problem)
        row.setdefault("held", _shortened(text))
        shown.append(row)
    return pl.DataFrame(shown, infer_schema_length=None)


def _shortened(text: str | None) -> str | None:
    """``text`` cut to a length a message can show, saying how long it was."""
    if text is None or len(text) <= _HELD_CHARS:
        return text
    return f"{text[:_HELD_CHARS]}... ({len(text)} characters)"


_ORDERS: Final[pl.DataFrame] = pl.DataFrame(
    {
        "order_id": ["A-1", "A-2", "A-3"],
        "placed_on": ["2026-01-05", "2026-01-06", "2026-01-07"],
        "lines": [
            '[{"sku": "P1", "qty": 2, "amount": 10.50}, {"sku": "P2", "qty": 1, "amount": 4.00}]',
            "[]",
            None,
        ],
    },
    schema={"order_id": pl.String, "placed_on": pl.String, "lines": pl.String},
)


def _order_lines_example() -> WorkedExample:
    return WorkedExample(
        scenario="turn each order's lines into rows",
        configuration={
            "column": "lines",
            "keep": ["order_id"],
            "position_column": "line_number",
            "column_types": [{"column": "amount", "type": "Decimal", "places": 2}],
        },
        explanation="Order A-1's list holds two lines, so it gives two rows, numbered 1 and 2, each with its "
        "order_id. The amounts are exact Decimals from the digits as written. A-2's list is empty and A-3 has "
        "none, so both go whole to 'no_items'.",
        inputs=Ports({"rows": _ORDERS}),
        outputs=Ports(
            {
                "rows": pl.DataFrame(
                    {
                        "order_id": ["A-1", "A-1"],
                        "line_number": [1, 2],
                        "sku": ["P1", "P2"],
                        "qty": [2, 1],
                        "amount": pl.Series([Decimal("10.50"), Decimal("4.00")], dtype=pl.Decimal(38, 2)),
                    }
                ),
                "no_items": _ORDERS.slice(1, 2),
            }
        ),
        check_row_order=True,
    )


def _plain_values_example() -> WorkedExample:
    parents = pl.DataFrame({"partner": ["Partner A", "Partner B"], "regions": ['["North", "South"]', '["South"]']})
    return WorkedExample(
        scenario="turn a list of plain values into rows",
        configuration={"column": "regions", "keep": ["partner"], "value_column": "region"},
        explanation="Each list holds text, not objects, so value_column names the column each value goes in.",
        inputs=Ports({"rows": parents}),
        outputs=Ports(
            {
                "rows": pl.DataFrame({"partner": ["Partner A", "Partner A", "Partner B"], "region": ["North", "South", "South"]}),
                "no_items": parents.clear(),
            }
        ),
        check_row_order=True,
    )


def _fields_example() -> WorkedExample:
    invoices = pl.DataFrame(
        {
            "invoice": ["INV-1"],
            "payments": ['[{"paid_on": "2026-02-01", "amount": 1234.56, "method": {"code": "BANK"}, "note": "x"}]'],
        }
    )
    return WorkedExample(
        scenario="read only some keys of each item, one of them nested",
        configuration={
            "column": "payments",
            "keep": ["invoice"],
            "fields": ["paid_on", "method.code"],
            "column_types": [{"column": "paid_on", "type": "Date"}],
        },
        explanation="Only 'paid_on' and the nested 'method.code' are read, in that order; 'amount' and 'note' "
        "are left out. paid_on is read as a Date.",
        inputs=Ports({"rows": invoices}),
        outputs=Ports(
            {
                "rows": pl.DataFrame(
                    {"invoice": ["INV-1"], "paid_on": pl.Series(["2026-02-01"]).str.to_date(), "method.code": ["BANK"]}
                ),
                "no_items": invoices.clear(),
            }
        ),
        check_row_order=True,
    )


def _keyed_example() -> WorkedExample:
    parents = pl.DataFrame(
        {
            "id": [7, 8, 9],
            "info": [
                '{"items": {"0": {"sku": "X-1", "cost": "1050"}, '
                '"1": {"sku": "X-2", "cost": "400"}}}',
                '{"items": []}',
                '{"other": 1}',
            ],
        }
    )
    return WorkedExample(
        scenario="read an object of objects keyed \"0\", \"1\", inside each row's JSON",
        configuration={"column": "info", "keep": ["id"], "records_at": "items", "key_column": "item_key"},
        explanation="Row 7 holds its items under 'items' as an object keyed \"0\" and \"1\". Each inner "
        "object becomes a row, in the order written, its key in 'item_key'. Row 8's list is empty and row 9 "
        "has no 'items', so both go whole to 'no_items'.",
        inputs=Ports({"rows": parents}),
        outputs=Ports(
            {
                "rows": pl.DataFrame(
                    {"id": [7, 7], "item_key": ["0", "1"], "sku": ["X-1", "X-2"], "cost": ["1050", "400"]}
                ),
                "no_items": parents.slice(1, 2),
            }
        ),
        check_row_order=True,
    )


REGISTRY.register(JsonToRows())

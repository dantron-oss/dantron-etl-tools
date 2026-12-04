"""ReadTable: read the rows of one named database table onto the `rows` port.

The step names a schema and a table, never a query. `columns` reads only some columns, `where`
asks the database for only the rows a condition keeps, and `where_in` for only the rows whose key is
among the keys on the `keys` port, so a large table is not read in full.
`connection` names an environment variable that holds the address, or, for Postgres, the
address's parts. `require_read_only` checks the session cannot write. Column types come from the
values; an empty read is typed from the table's definition. A Postgres numeric arrives exact, at its
declared places when it states them.

Why: docs/design/tools.md#read_table
"""

import json
import sqlite3
from collections.abc import Mapping, Sequence, Set
from contextlib import AbstractContextManager
from typing import Any, Final

import polars as pl

from ..column_types import DECLARED_DTYPE, EXACT_DIGITS, exact_dtype, exact_from_text
from ..db import (
    CONNECTION_DESCRIPTION,
    CONNECTION_FIELD_HELP,
    CONNECTION_PARTS_NOTE,
    ConditionColumn,
    RowLoader,
    check_connection_setting,
    connection_uri,
    describe_connection,
    driver_for,
    open_connection,
    probe_columns,
    qualified_name,
    quoted_identifier,
    require_read_only_session,
    validate_identifier,
)
from ..authoring import (
    REGISTRY,
    ConfigError,
    ConfigField,
    DataError,
    Ports,
    SqlCondition,
    ToolHelp,
    WorkedExample,
    compile_predicate_for,
    example_database,
    references,
    require_columns,
    sql_condition_for,
)

_EXAMPLE_CONNECTION = "SOURCE_DATABASE_URL"
_EXAMPLE_URI = "file:read_table_example?mode=memory&cache=shared"


#: The kinds of value a key may be, named as a refusal names them. A whole number pairs with an exact
#: decimal, as in join. Why: docs/design/sql-target.md#keys-from-an-earlier-step
_KEY_KINDS: Final[dict[str, str]] = {
    "whole": "whole numbers",
    "decimal": "exact decimals",
    "text": "text",
    "date": "dates",
}
_KIND_OF_COLUMN: Final[dict[str, str]] = {"Int64": "whole", "Decimal": "decimal", "String": "text", "Date": "date"}
_POSTGRES_ARRAYS: Final[dict[str, str]] = {"whole": "bigint[]", "decimal": "numeric[]", "text": "text[]", "date": "date[]"}
_KEYS_PORT: Final[str] = "keys"


class ReadTable:
    """Read the rows of one named table onto the `rows` port: all of them, or those a condition keeps."""

    name = "read_table"
    description = "Read the rows of one database table: every row, or only those a condition keeps."
    category = "input"
    input_ports = ()
    output_ports = ("rows",)

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "connection": ConfigField(
                type="string_or_object",
                description=CONNECTION_DESCRIPTION.format(example=_EXAMPLE_CONNECTION),
                required=True,
                non_empty=True,
            ),
            "schema": ConfigField(
                type="string",
                description="The schema the table is in, such as 'sales'. Left out, the table name is "
                "used on its own.",
                required=False,
                default=None,
            ),
            "table": ConfigField(
                type="string",
                description="The table to read, such as 'orders'. A plain name, never a query.",
                required=True,
                non_empty=True,
            ),
            "columns": ConfigField(
                type="array",
                description="The columns to read, in the order they should arrive. Left out, every column is "
                "read.",
                required=False,
                default=None,
                non_empty=True,
                items=ConfigField(
                    type="string",
                    description="One column name, spelled exactly as the table spells it.",
                    non_empty=True,
                ),
            ),
            "where": ConfigField(
                type="expression",
                description="A condition the database keeps rows by, such as \"[posted_on] >= date'2026-01-01'\". "
                "Left out, every row is read.",
                required=False,
                default=None,
            ),
            "where_in": ConfigField(
                type="object",
                description="Read only the rows whose key is among the keys on the `keys` port, which then "
                "has to be wired to an earlier step. Left out, the step has no input.",
                required=False,
                default=None,
                fields={
                    "column": ConfigField(
                        type="string",
                        description="The table's column to match, such as 'order_id'.",
                        required=True,
                        non_empty=True,
                    ),
                    "key": ConfigField(
                        type="string",
                        description="The column on the `keys` port holding the values to match, such as 'order_id'.",
                        required=True,
                        non_empty=True,
                    ),
                },
            ),
            "require_read_only": ConfigField(
                type="boolean",
                description="Set true to stop the step unless the connection cannot write: on Postgres the "
                "session must say transaction_read_only is on; a SQLite file must be opened with mode=ro. "
                "It checks only, and changes nothing.",
                required=False,
                default=False,
            ),
        }

    def input_ports_for(self, config: Mapping[str, Any]) -> Sequence[str]:
        """`keys` when the step matches rows to keys from an earlier step; otherwise none."""
        return (_KEYS_PORT,) if config.get("where_in") is not None else ()

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use read_table to start a flow from a database table. The rows go to `rows`, each "
                "column typed by the values it holds. On a large table, 'columns' and 'where' make the "
                "database send only the columns and rows the flow needs, instead of the whole table."
            ),
            examples=(_reads_a_table_example(), _reads_part_of_a_table_example(), _reads_rows_for_keys_example()),
            notes=(
                "'connection' names an environment variable that holds the address, so the address "
                "and its password never sit in the pipeline file.",
                CONNECTION_PARTS_NOTE,
                "require_read_only: true checks, right after connecting and before the table is read, that "
                "the connection cannot write. On Postgres it asks SHOW transaction_read_only, and anything but "
                "'on' stops the step: connect as an account whose default is read-only, or to a read-only "
                "replica. A SQLite file is read-only only when its address says so, as "
                "file:<path>?mode=ro. The library never changes the session and never tries a write to find "
                "out.",
                "Each column's type comes from all its values, not a sample. A column that is null in "
                "every row has type Null.",
                "An empty table is typed from its definition instead: whole numbers, decimals and "
                "text, and on Postgres also true/false, dates, timestamps without a zone and times.",
                "In an empty table, a column whose values could arrive as more than one kind (a "
                "numeric with no places stated, a zone-aware timestamp, any SQLite column of another "
                "type) stays Null.",
                "A Postgres numeric(p,s) column arrives as Decimal with s places, whatever its values, "
                "and so does an empty table's. 38 digits are kept in all.",
                "A Postgres numeric with no places stated arrives at the most places any of its values "
                "has, so its type can change from one night to the next. Declare the places at the "
                "source, such as numeric(18,2), and the type stays put.",
                "A numeric value a Decimal cannot hold (more than 38 digits, or NaN) stops the step, "
                "naming the column.",
                "SQLite has no exact type: its numbers arrive as Int64 or Float64.",
                "A Postgres json or jsonb column arrives as text: each value's JSON, its numbers' digits as "
                "the database keeps them. Use json_to_rows to turn a list in it into rows.",
                "Rows arrive in no particular order. Put a sort after it if order matters.",
                "The schema and table names must be plain names. Anything else is refused before a "
                "connection opens.",
                "'where' keeps a row the way filter does: a row where the condition is null is not read.",
                "With 'where', a column with no value in any row read is typed from the table's definition, "
                "as in an empty read, so a narrow window arrives with the types of a wide one. A numeric "
                "with no places stated still arrives at the most places its values have.",
                "'where' takes only what a database answers exactly as this library does: a column "
                "compared with a value written in the condition, 'in' and 'not in' a list of values, "
                "'is null' and 'is not null', a true/false column on its own, joined with 'and', 'or' and "
                "'not'. A function, a calculation or two columns compared is refused before the "
                "connection opens. Put a filter step after the read for those.",
                "The one exception is the run's date. today(), and a value worked out from it alone, such "
                "as add_days(today(), -120), is worked out by this library with the run's date and sent "
                "as a value: [loaded_at] >= add_days(today(), -120) reads the last 120 days. The database's "
                "own clock is never asked. A flow whose 'where' calls today() needs a date, as any flow "
                "calling it does: --as-of, or the project's time_zone.",
                "Text can be tested with '=', '!=', 'in' and 'not in', never put in order with '<' or "
                "'>', because each database orders text its own way.",
                "'where' may test whole numbers, decimals, double-precision floats, true/false, dates and "
                "timestamps without a time zone, and text held as text or varchar that compares byte for "
                "byte. A condition on any other column, such as real, char(n) or a timestamp with a time "
                "zone, is refused before a row is read.",
                "A whole-number column is compared with whole numbers only: write [qty] >= 2, not "
                "[qty] > 1.5. The database and this library would compare a decimal with it differently.",
                "Each value written in 'where', including a value from ${rules.*}, is sent to the "
                "database apart from the SQL, never pasted into it.",
                "With 'columns', 'where' may test only columns 'columns' reads, so each row on the page "
                "shows why it was kept.",
                "After the read, every row is tested against 'where' again. A row the condition does not "
                "keep stops the step, naming the rows: the database and this library disagreed.",
                "'where' works on SQLite, and on Postgres through psycopg. A connection opened by another driver is refused.",
                "'where_in' reads only the rows whose 'column' holds one of the values in the 'key' column of "
                "the `keys` port, for a table with no date to cut a window by. Each row arrives once, however "
                "many times its key appears. With 'where' too, a row must meet both.",
                "'where_in' pairs keys as join does: a blank key matches nothing, and a blank in the table's "
                "column is matched by no key. No keys at all reads no rows, with the table's columns and types.",
                "The key column and the table's column must hold the same kind of value: whole numbers, text, "
                "exact decimals or dates. A whole number pairs with an exact decimal. A float key, or a key of "
                "another kind than the column, is refused before a row is read: convert it first, with "
                "cast_columns or a formula.",
                "The keys go to the database in one statement, however many there are. Every row that arrives "
                "is checked against the keys again, and a row that matches none stops the step.",
            ),
            field_help={
                "connection": CONNECTION_FIELD_HELP.format(example=_EXAMPLE_CONNECTION),
                "require_read_only": "Set it on a step that reads from a system of record, so a login that "
                "could change that system is refused before a row is read.",
                "schema": "For example 'sales'. The table is then read as sales.orders.",
                "table": "For example 'orders'.",
                "columns": "For example [order_id, posted_on, amount]. A name the table does not have is "
                "refused, listing the names it has.",
                "where": "For example [posted_on] >= ${rules.window_start} and [status] in ('open', "
                "'paid'). It is the same language as filter's predicate, with fewer things allowed.",
                "where_in": "For example {column: order_id, key: order_id}, with the step's inputs saying "
                "keys: cleaned.rows. With 'columns', 'column' must be one of them.",
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse a schema or table that is not a plain name, before any connection opens.

        A name is put into the SQL text and cannot be a parameter, so this check is the defence against a
        name carrying a second statement.
        """
        check_connection_setting(config["connection"])
        if config["schema"] is not None:
            validate_identifier(config["schema"], "schema")
        validate_identifier(config["table"], "table")
        listed = config["columns"]
        if listed is not None:
            repeated = sorted({name for name in listed if listed.count(name) > 1})
            if repeated:
                raise ConfigError(
                    f"config field 'columns' names {', '.join(map(repr, repeated))} more than once; name each column once"
                )
        where_in = config["where_in"]
        if where_in is not None and listed is not None and where_in["column"] not in listed:
            raise ConfigError(
                f"config field 'where_in.column' matches [{where_in['column']}], which 'columns' does not read. "
                f"Add it to 'columns', so each row on the page shows the key it was read for"
            )
        if config["where"] is not None:
            # The shape of the condition does not depend on the database, so it is checked here, before
            # any connection opens. Which database, and the columns' types, are checked when it runs.
            sql_condition_for(config["where"], "where", "postgres")
            if listed is not None:
                untold = sorted(references(config["where"]) - set(listed))
                if untold:
                    raise ConfigError(
                        f"config field 'where' tests {', '.join(f'[{name}]' for name in untold)}, which 'columns' "
                        f"does not read. Add it to 'columns', so each row on the page shows why it was kept"
                    )

    def column_references(self, config: Mapping[str, Any]) -> Mapping[str, frozenset[str]]:
        """None: the brackets in 'where' name columns of the table, not of an input."""
        return {"where": frozenset()} if config.get("where") is not None else {}

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse a key column the `keys` port does not have, or one holding a kind of value keys cannot be."""
        if config["where_in"] is not None:
            _key_kind(inputs[_KEYS_PORT], config["where_in"]["key"])

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        uri = connection_uri(config["connection"])
        schema, table, where, where_in = config["schema"], config["table"], config["where"], config["where_in"]
        qualified = qualified_name(schema, table)
        keys = None if where_in is None else _keys(inputs[_KEYS_PORT], where_in["key"])
        narrowed = where is not None or where_in is not None
        with open_connection(uri) as connection:
            if config["require_read_only"]:
                # Before anything of the table is read. Why: docs/design/database.md#a-read-only-connection-is-checked-not-made
                require_read_only_session(connection, uri, describe_connection(config["connection"]), self.name)
            available = probe_columns(connection, qualified)
            columns = _chosen_columns(config["columns"], available, qualified)
            numeric = {
                name: declared
                for name, declared in _numeric_columns(connection, schema, table).items()
                if name in columns
            }
            for name, (digits, places) in numeric.items():
                _refuse_places_past_the_limit(name, digits, places, qualified)
            # A JSON column is read as its text, as a numeric is. Why: docs/design/tools.md#read_table
            as_text = set(numeric) | {name for name in _json_columns(connection, schema, table) if name in columns}
            # Every row decides the type, not a sample. Why: docs/design/tools.md#read_table
            if not narrowed:
                query = select_statement(qualified, columns, as_text, every_column=config["columns"] is None)
                frame = pl.read_database(query, connection, infer_schema_length=None)
            else:
                reader = _reader(connection, "where_in" if where is None else "where")
                described = reader.condition_columns(connection, schema, table)
                clauses: list[str] = []
                parameters: list[Any] = []
                if where is not None:
                    condition = _condition(reader, described, where, available, qualified)
                    clauses.append(condition.sql)
                    parameters.extend(condition.parameters)
                if where_in is not None and keys is not None:
                    clause, values = _keys_clause(reader, described, where_in, keys, available, qualified)
                    clauses.append(clause)
                    parameters.append(values)
                query = select_statement(
                    qualified, columns, as_text, condition=" and ".join(clauses), dialect=reader.dialect
                )
                frame = pl.read_database(
                    query,
                    connection,
                    infer_schema_length=None,
                    execute_options={reader.parameters_option: parameters},
                )
            frame = exact_from_numeric_text(frame, numeric, qualified)
            if frame.height == 0 or narrowed:
                # A column with no value in the rows read takes its type from the table, so a narrow
                # window has the types a wide one has. Why: docs/design/sql-target.md#types-of-a-narrow-read
                frame = _typed_from_the_table(frame, connection, schema, table)
            frame = frame.with_columns(
                pl.col(name).cast(pl.String) for name in as_text - set(numeric) if frame.schema[name] == pl.Null
            )
        frame = exact_at_full_width(frame)
        if where is not None:
            _refuse_rows_the_condition_does_not_keep(frame, where, qualified)
        if where_in is not None and keys is not None:
            _refuse_rows_matching_no_key(frame, where_in["column"], keys, qualified)
        return Ports({"rows": frame})


def _chosen_columns(listed: Sequence[str] | None, available: Sequence[str], qualified: str) -> tuple[str, ...]:
    """The columns to read, in the order listed, or every column of the table when none are listed."""
    if listed is None:
        return tuple(available)
    missing = [name for name in listed if name not in available]
    if missing:
        raise ConfigError(
            f"config field 'columns' names {', '.join(map(repr, missing))}, which table {qualified!r} does not "
            f"have; the table has: {', '.join(available)}"
        )
    return tuple(listed)


def _reader(connection: Any, field: str) -> RowLoader:
    """The driver's own reader, which knows how to write a condition for it, or a refusal naming ``field``."""
    try:
        return driver_for(connection)
    except ConfigError:
        raise ConfigError(
            f"config field {field!r} needs a SQLite connection or a Postgres connection through psycopg. This "
            f"connection was opened by another driver, which happens when psycopg is not installed: install "
            f"'psycopg', or leave {field!r} out and narrow the rows after the read"
        ) from None


def _condition(
    reader: RowLoader, described: Mapping[str, ConditionColumn], where: str, available: Sequence[str], qualified: str
) -> SqlCondition:
    """The condition as SQL for this database, after checking each column it tests, before a row is read.

    Each column must be one the database compares the way this library does. The condition is then
    compiled against the types the table declares, so a date compared with text, say, is refused here
    rather than after reading a million rows.
    """
    tested = sorted(references(where))
    missing = [name for name in tested if name not in available]
    if missing:
        raise ConfigError(
            f"config field 'where' tests {', '.join(f'[{name}]' for name in missing)}, which table {qualified!r} "
            f"does not have; the table has: {', '.join(available)}"
        )
    declared: dict[str, pl.DataType] = {}
    for name in tested:
        column = described.get(name)
        if column is None or column.type_name is None:
            spelling = column.spelling if column is not None else "a type this database does not state"
            raise ConfigError(
                f"config field 'where' tests [{name}], which is {spelling} in table {qualified!r}. The database "
                f"compares a column of that type differently from this library, so the condition is not asked "
                f"of it. Test [{name}] in a filter step after the read instead"
            )
        # A numeric with no places stated is checked as a whole number: only its kind matters here.
        declared[name] = exact_dtype(column.places or 0) if column.type_name == "Decimal" else DECLARED_DTYPE[column.type_name]
    compile_predicate_for(pl.DataFrame(schema=declared), where, "where")
    return sql_condition_for(where, "where", reader.dialect, declared)


def _key_kind(frame: pl.DataFrame, key: str) -> str | None:
    """The kind of value the key column holds, or None for a column with no value of any kind (type Null).

    Refuses a column the port does not have, and one holding a kind of value keys cannot be.
    """
    require_columns(frame, [key], "where_in.key", _KEYS_PORT)
    dtype = frame.schema[key]
    if dtype == pl.Null:
        return None
    if dtype.is_integer():
        return "whole"
    if isinstance(dtype, pl.Decimal):
        return "decimal"
    if dtype in (pl.String, pl.Categorical) or isinstance(dtype, pl.Enum):
        return "text"
    if dtype == pl.Date:
        return "date"
    advice = (
        "A float cannot be matched exactly: convert it to whole numbers or text first"
        if dtype.is_float()
        else "Convert it first"
    )
    raise ConfigError(
        f"config field 'where_in.key' names column {key!r} on port {_KEYS_PORT!r}, which holds {dtype}. Keys are "
        f"{', '.join(_KEY_KINDS.values())}. {advice}, with cast_columns or a formula"
    )


def _keys(frame: pl.DataFrame, key: str) -> pl.Series:
    """Each distinct key once, blanks left out: a blank key matches nothing, as in join."""
    kind = _key_kind(frame, key)
    values = frame[key].drop_nulls().unique()
    if kind == "whole":
        held = values.cast(pl.Int64, strict=False)
        if held.null_count():
            unheld = frame.filter(pl.col(key).is_not_null() & pl.col(key).cast(pl.Int64, strict=False).is_null())
            raise DataError(
                f"column {key!r} on port {_KEYS_PORT!r} holds whole numbers too large or too small for any "
                f"database column, which holds them in 64 bits",
                offending=unheld,
                total=frame.height,
            )
        return held
    return values.cast(pl.String) if kind == "text" else values


def _keys_clause(
    reader: RowLoader,
    described: Mapping[str, ConditionColumn],
    where_in: Mapping[str, str],
    keys: pl.Series,
    available: Sequence[str],
    qualified: str,
) -> tuple[str, Any]:
    """The clause that keeps a row whose column holds one of ``keys``, and the one value that carries them all.

    One value, so any number of keys fits in one statement: an array on Postgres, a JSON list on SQLite.
    Why: docs/design/sql-target.md#keys-from-an-earlier-step
    """
    name = where_in["column"]
    if name not in available:
        raise ConfigError(
            f"config field 'where_in.column' names [{name}], which table {qualified!r} does not have; the table "
            f"has: {', '.join(available)}"
        )
    column = described.get(name)
    column_kind = None if column is None or column.type_name is None else _KIND_OF_COLUMN.get(column.type_name)
    if column_kind is None:
        spelling = column.spelling if column is not None else "a type this database does not state"
        raise ConfigError(
            f"config field 'where_in.column' matches [{name}], which is {spelling} in table {qualified!r}. Keys are "
            f"matched only in a column of {', '.join(_KEY_KINDS.values())} the database compares as this library "
            f"does. Read without 'where_in' and join to the keys after the read instead"
        )
    key_kind = _kind_of_keys(keys)
    if key_kind is not None and key_kind != column_kind and {key_kind, column_kind} != {"whole", "decimal"}:
        raise ConfigError(
            f"config field 'where_in' matches [{name}], which holds {_KEY_KINDS[column_kind]} in table "
            f"{qualified!r}, with column {where_in['key']!r} on port {_KEYS_PORT!r}, which holds "
            f"{_KEY_KINDS[key_kind]}. They would never be equal. Convert the keys first, with cast_columns or a "
            f"formula"
        )
    quoted = '"' + name.replace('"', '""') + '"'
    if reader.dialect == "postgres":
        array = _POSTGRES_ARRAYS[key_kind or column_kind]
        return f"({quoted.replace('%', '%%')} = any(%s::{array}))", keys.to_list()
    if key_kind == "decimal":
        raise ConfigError(
            f"config field 'where_in' matches [{name}] with column {where_in['key']!r} on port {_KEYS_PORT!r}, "
            f"which holds exact decimals. SQLite holds no exact decimals, so it cannot compare them exactly. "
            f"Convert the keys to whole numbers first, with cast_columns"
        )
    collation = " COLLATE BINARY" if column_kind == "text" else ""
    return f"({quoted}{collation} in (select value from json_each(?)))", json.dumps(keys.to_list())


def _kind_of_keys(keys: pl.Series) -> str | None:
    if keys.dtype == pl.Null:
        return None
    if keys.dtype == pl.Int64:
        return "whole"
    if isinstance(keys.dtype, pl.Decimal):
        return "decimal"
    return "text" if keys.dtype == pl.String else "date"


def _refuse_rows_matching_no_key(frame: pl.DataFrame, column: str, keys: pl.Series, qualified: str) -> None:
    """Stop when the database sent a row whose column matches none of the keys.

    Why: docs/design/sql-target.md#every-row-is-tested-again
    """
    if frame.height == 0:
        return
    values = frame[column]
    if keys.dtype == pl.Null or keys.len() == 0 or values.dtype == pl.Null:
        matched = pl.Series([False] * frame.height)
    elif isinstance(values.dtype, pl.Decimal) or isinstance(keys.dtype, pl.Decimal):
        # By their digits, so no value is brought to other places, where it might no longer fit.
        matched = _digits(values).is_in(_digits(keys).implode()).fill_null(False)
    else:
        matched = values.is_in(keys.implode()).fill_null(False)
    if matched.all():
        return
    outside = frame.filter(~matched)
    raise DataError(
        f"table {qualified!r} sent {outside.height} of {frame.height} rows whose [{column}] matches none of the keys: "
        f"the database matched the keys differently from this library, so its rows cannot be trusted. Leave "
        f"'where_in' out and join to the keys after the read",
        offending=outside,
        total=frame.height,
    )


def _digits(numbers: pl.Series) -> pl.Series:
    """Each whole number or exact decimal as its plain digits, without trailing zeros: 5.00 and 5 are both '5'."""
    trimmed = (
        pl.when(pl.col("n").str.contains(".", literal=True))
        .then(pl.col("n").str.replace(r"0+$", "").str.replace(r"\.$", ""))
        .otherwise(pl.col("n"))
    )
    # An exact decimal or a whole number has no negative zero, so -0.00 is written 0.00 and becomes '0'.
    return pl.DataFrame({"n": numbers.cast(pl.String)}).select(trimmed)["n"]


def _refuse_rows_the_condition_does_not_keep(frame: pl.DataFrame, where: str, qualified: str) -> None:
    """Stop when the database sent a row this library's own reading of the condition does not keep.

    Why: docs/design/sql-target.md#every-row-is-tested-again
    """
    kept = frame.select(compile_predicate_for(frame, where, "where").fill_null(False)).to_series()
    if kept.all():
        return
    outside = frame.filter(~kept)
    raise DataError(
        f"table {qualified!r} sent {outside.height} of {frame.height} rows that config field 'where' does not "
        f"keep: the database answered `{where}` differently from this library, so its rows cannot be trusted. "
        f"Leave 'where' out and put a filter step after the read",
        offending=outside,
        total=frame.height,
    )


def _numeric_columns(connection: Any, schema: str | None, table: str) -> dict[str, tuple[int | None, int | None]]:
    """Each exact numeric column of the table and what it declares; none for a driver this library does not load."""
    try:
        loader = driver_for(connection)
    except ConfigError:
        return {}
    return loader.exact_columns(connection, schema, table)


def _json_columns(connection: Any, schema: str | None, table: str) -> frozenset[str]:
    """Each JSON column of the table; none for a driver this library does not load."""
    try:
        loader = driver_for(connection)
    except ConfigError:
        return frozenset()
    return loader.json_columns(connection, schema, table)


def _typed_from_the_table(frame: pl.DataFrame, connection: Any, schema: str | None, table: str) -> pl.DataFrame:
    """Each column with no value in the read, typed as a value of it would have arrived, from the table's definition.

    A column whose type depends on the value stays Null. A connection opened by ADBC is left alone: that
    driver already types an empty read.
    """
    try:
        loader = driver_for(connection)
    except ConfigError:
        return frame
    types = loader.value_types(connection, schema, table)
    return frame.with_columns(
        pl.col(name).cast(DECLARED_DTYPE[types[name]])
        for name, dtype in frame.schema.items()
        if dtype == pl.Null and types.get(name) is not None
    )


def select_statement(
    qualified: str,
    columns: Sequence[str],
    numeric: Set[str],
    *,
    every_column: bool = True,
    condition: str | None = None,
    dialect: str | None = None,
) -> str:
    """The query that reads the rows: each column in ``numeric`` as its text, every other column as it is.

    ``numeric`` holds the numeric columns and the JSON ones. The text of a numeric keeps every digit,
    which a driver's own number might not; a JSON value's text keeps its digits and its shape. Every
    column of a table with none of them, and no condition, is read with a plain ``SELECT *``. ``condition`` is a
    clause for ``dialect`` with its values bound apart. On Postgres a ``%`` in a column name is then
    doubled, since psycopg reads it as the start of a value's place.
    """
    if every_column and not numeric and condition is None:
        return f"SELECT * FROM {qualified}"

    def named(name: str) -> str:
        quoted = quoted_identifier(name)
        return quoted.replace("%", "%%") if condition is not None and dialect == "postgres" else quoted

    listed = (f"{named(name)}::text AS {named(name)}" if name in numeric else named(name) for name in columns)
    query = f"SELECT {', '.join(listed)} FROM {qualified}"
    return query if condition is None else f"{query} WHERE {condition}"


def exact_from_numeric_text(
    frame: pl.DataFrame, declared: Mapping[str, tuple[int | None, int | None]], qualified: str
) -> pl.DataFrame:
    """``frame`` with each numeric column, read as text, made exact.

    ``declared`` gives each numeric column's stated digits and places, both None when none were
    stated. A column with places stated arrives with those places, whatever its values, even with
    none. A column without arrives at the most places any of its values has, and stays Null when it
    has no value. A value an exact column cannot hold stops the read, naming the column.
    """
    for name, (digits, places) in declared.items():
        _refuse_places_past_the_limit(name, digits, places, qualified)
    converted: list[pl.Series] = []
    for name, (digits, places) in declared.items():
        text = frame[name].cast(pl.String)
        if places is None:
            if text.null_count() == text.len():
                converted.append(pl.Series(name, [None] * text.len(), dtype=pl.Null))
                continue
            longest = text.str.extract(r"\.([0-9]+)$", 1).str.len_chars().max()
            held = min(int(longest or 0), EXACT_DIGITS)
        else:
            held = max(places, 0)
        conversion = exact_from_text(text, held)
        if conversion.misfits.any():
            shown = ", ".join(text.filter(conversion.misfits).unique(maintain_order=True).head(3).to_list())
            raise DataError(
                _numeric_refusal(name, digits, places, held, shown, qualified),
                offending=frame.filter(conversion.misfits),
                total=frame.height,
            )
        converted.append(conversion.values)
    return frame.with_columns(converted) if converted else frame


def exact_at_full_width(frame: pl.DataFrame) -> pl.DataFrame:
    """``frame`` with each exact column held to 38 digits in all, keeping its places.

    A driver may hand over a ``numeric(12,2)`` as 12 digits. Every exact column in a pipeline has 38,
    so two columns of the same places always match. Widening the total loses nothing.
    """
    narrow = {
        name: exact_dtype(dtype.scale or 0)
        for name, dtype in frame.schema.items()
        if isinstance(dtype, pl.Decimal) and dtype.precision != EXACT_DIGITS
    }
    return frame.cast(narrow) if narrow else frame


def _refuse_places_past_the_limit(name: str, digits: int | None, places: int | None, qualified: str) -> None:
    if places is not None and places > EXACT_DIGITS:
        raise ConfigError(
            f"column {name!r} of table {qualified!r} is declared numeric({digits},{places}): {places} places, "
            f"more than an exact column holds. An exact column holds {EXACT_DIGITS} digits in all, so at most "
            f"{EXACT_DIGITS} places. Declare fewer places at the source, or read the table through a view that "
            f"rounds the column"
        )


def _numeric_refusal(
    name: str, digits: int | None, places: int | None, held: int, shown: str, qualified: str
) -> str:
    if places is None:
        how = (
            f"It is declared numeric with no places stated, so it arrives at the most places any of its values "
            f"has, {held} here"
        )
        remedy = "Declare its places at the source, such as numeric(18,2)"
    else:
        how = f"It is declared numeric({digits},{places}), so it arrives with {held} places"
        remedy = f"Declare it with at most {EXACT_DIGITS} digits at the source, such as numeric({EXACT_DIGITS},{held})"
    return (
        f"column {name!r} of table {qualified!r} holds values an exact column cannot hold, such as {shown}. {how}. "
        f"An exact column holds {EXACT_DIGITS} digits in all, so at {held} places it holds at most "
        f"{EXACT_DIGITS - held} digits before the point, and it holds no NaN or Infinity. {remedy}, or read the "
        f"table through a view that converts the column to double precision"
    )


def _seed_example(connection: sqlite3.Connection) -> None:
    """The tables the examples read."""
    connection.execute("create table sample (key integer, label text)")
    connection.executemany("insert into sample values (?, ?)", [(1, "first"), (2, "second")])
    connection.execute("create table payments (key integer, region text, amount real, note text)")
    connection.executemany(
        "insert into payments values (?, ?, ?, ?)",
        [(1, "north", 40.0, "a"), (2, "south", 75.0, "b"), (3, "north", 5.0, "c"), (4, "north", 120.0, None)],
    )


def _example_database() -> AbstractContextManager[None]:
    """The in-memory database the example runs against, named by its connection variable for the run."""
    return example_database(_EXAMPLE_URI, _EXAMPLE_CONNECTION, _seed_example)


def _reads_a_table_example() -> WorkedExample:
    outputs = Ports({"rows": pl.DataFrame({"key": [1, 2], "label": ["first", "second"]})})
    return WorkedExample(
        scenario="read a table from a database",
        configuration={"connection": _EXAMPLE_CONNECTION, "table": "sample"},
        explanation="'connection' names the environment variable that holds the database address. Each column "
        "comes in with the type of its values.",
        inputs=Ports({}),
        outputs=outputs,
        setup=_example_database,
    )


def _reads_part_of_a_table_example() -> WorkedExample:
    outputs = Ports({"rows": pl.DataFrame({"key": [1, 4], "region": ["north", "north"], "amount": [40.0, 120.0]})})
    return WorkedExample(
        scenario="read only some columns and rows of a large table",
        configuration={
            "connection": _EXAMPLE_CONNECTION,
            "table": "payments",
            "columns": ["key", "region", "amount"],
            "where": "[region] = 'north' and [amount] >= 10",
        },
        explanation="The database sends only the three columns listed, and only the rows where the region is "
        "north and the amount at least 10. The note column, and the other rows, never leave the database.",
        inputs=Ports({}),
        outputs=outputs,
        setup=_example_database,
    )


def _reads_rows_for_keys_example() -> WorkedExample:
    inputs = Ports({"keys": pl.DataFrame({"wanted": [4, 2, 4, None, 9]})})
    outputs = Ports({"rows": pl.DataFrame({"key": [2, 4], "region": ["south", "north"], "amount": [75.0, 120.0]})})
    return WorkedExample(
        scenario="read only the rows for keys an earlier step found",
        configuration={
            "connection": _EXAMPLE_CONNECTION,
            "table": "payments",
            "columns": ["key", "region", "amount"],
            "where_in": {"column": "key", "key": "wanted"},
        },
        explanation="The `keys` port holds the keys wanted. The database sends only the rows whose key is one of "
        "them. Key 4 is asked for twice and arrives once. The blank key matches nothing, and key 9 is not in "
        "the table, so it brings no row.",
        inputs=inputs,
        outputs=outputs,
        setup=_example_database,
    )


REGISTRY.register(ReadTable())

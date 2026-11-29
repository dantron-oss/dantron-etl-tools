"""ReadTable: read the rows of one named database table onto the `rows` port.

The step names a schema and a table, never a query. `columns` reads only some columns, and `where`
asks the database for only the rows a condition keeps, so a large table is not read in full.
`connection` names an environment variable that holds the address. Column types come from the
values; an empty read is typed from the table's definition. A Postgres numeric arrives exact, at its
declared places when it states them.

Why: docs/design/tools.md#read_table
"""

import sqlite3
from collections.abc import Mapping, Sequence, Set
from contextlib import AbstractContextManager
from typing import Any

import polars as pl

from ..column_types import DECLARED_DTYPE, EXACT_DIGITS, exact_dtype, exact_from_text
from ..db import (
    RowLoader,
    driver_for,
    open_connection,
    probe_columns,
    qualified_name,
    quoted_identifier,
    resolve_connection_uri,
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
    sql_condition_for,
)

_EXAMPLE_CONNECTION = "SOURCE_DATABASE_URL"
_EXAMPLE_URI = "file:read_table_example?mode=memory&cache=shared"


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
                type="string",
                description="The name of the environment variable that holds the database address, "
                "such as 'SOURCE_DATABASE_URL'. Never the address itself.",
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
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use read_table to start a flow from a database table. The rows go to `rows`, each "
                "column typed by the values it holds. On a large table, 'columns' and 'where' make the "
                "database send only the columns and rows the flow needs, instead of the whole table."
            ),
            examples=(_reads_a_table_example(), _reads_part_of_a_table_example()),
            notes=(
                "'connection' names an environment variable that holds the address, so the address "
                "and its password never sit in the pipeline file.",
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
            ),
            field_help={
                "connection": "For example 'SOURCE_DATABASE_URL'. Set that variable in the environment "
                "the flow runs in.",
                "schema": "For example 'sales'. The table is then read as sales.orders.",
                "table": "For example 'orders'.",
                "columns": "For example [order_id, posted_on, amount]. A name the table does not have is "
                "refused, listing the names it has.",
                "where": "For example [posted_on] >= ${rules.window_start} and [status] in ('open', "
                "'paid'). It is the same language as filter's predicate, with fewer things allowed.",
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse a schema or table that is not a plain name, before any connection opens.

        A name is put into the SQL text and cannot be a parameter, so this check is the defence against a
        name carrying a second statement.
        """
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
        return None

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        uri = resolve_connection_uri(config["connection"], "connection")
        schema, table, where = config["schema"], config["table"], config["where"]
        qualified = qualified_name(schema, table)
        with open_connection(uri) as connection:
            available = probe_columns(connection, qualified)
            columns = _chosen_columns(config["columns"], available, qualified)
            numeric = {
                name: declared
                for name, declared in _numeric_columns(connection, schema, table).items()
                if name in columns
            }
            for name, (digits, places) in numeric.items():
                _refuse_places_past_the_limit(name, digits, places, qualified)
            # Every row decides the type, not a sample. Why: docs/design/tools.md#read_table
            if where is None:
                query = select_statement(qualified, columns, set(numeric), every_column=config["columns"] is None)
                frame = pl.read_database(query, connection, infer_schema_length=None)
            else:
                reader, condition = _condition(connection, where, available, schema, table, qualified)
                query = select_statement(
                    qualified, columns, set(numeric), condition=condition.sql, dialect=reader.dialect
                )
                frame = pl.read_database(
                    query,
                    connection,
                    infer_schema_length=None,
                    execute_options={reader.parameters_option: list(condition.parameters)},
                )
            frame = exact_from_numeric_text(frame, numeric, qualified)
            if frame.height == 0 or where is not None:
                # A column with no value in the rows read takes its type from the table, so a narrow
                # window has the types a wide one has. Why: docs/design/sql-target.md#types-of-a-narrow-read
                frame = _typed_from_the_table(frame, connection, schema, table)
        frame = exact_at_full_width(frame)
        if where is not None:
            _refuse_rows_the_condition_does_not_keep(frame, where, qualified)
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


def _condition(
    connection: Any, where: str, available: Sequence[str], schema: str | None, table: str, qualified: str
) -> tuple[RowLoader, SqlCondition]:
    """The condition as SQL for this database, after checking each column it tests, before a row is read.

    Each column must be one the database compares the way this library does. The condition is then
    compiled against the types the table declares, so a date compared with text, say, is refused here
    rather than after reading a million rows.
    """
    try:
        reader = driver_for(connection)
    except ConfigError:
        raise ConfigError(
            "config field 'where' needs a SQLite connection or a Postgres connection through psycopg. This "
            "connection was opened by another driver, which happens when psycopg is not installed: install "
            "'psycopg', or leave 'where' out and put a filter step after the read"
        ) from None
    tested = sorted(references(where))
    missing = [name for name in tested if name not in available]
    if missing:
        raise ConfigError(
            f"config field 'where' tests {', '.join(f'[{name}]' for name in missing)}, which table {qualified!r} "
            f"does not have; the table has: {', '.join(available)}"
        )
    described = reader.condition_columns(connection, schema, table)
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
    return reader, sql_condition_for(where, "where", reader.dialect, declared)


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
    """The query that reads the rows: each numeric column as its text, every other column as it is.

    The text of a numeric keeps every digit, which a driver's own number might not. Every column of a
    table with no numeric, and no condition, is read with a plain ``SELECT *``. ``condition`` is a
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


REGISTRY.register(ReadTable())

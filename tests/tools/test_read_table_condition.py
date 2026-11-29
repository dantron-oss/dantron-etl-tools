"""Tests for read_table's 'columns' and 'where': a read that keeps fewer columns and rows at the database.

The rule that matters most: a condition answered by the database must keep exactly the rows the
same condition keeps in memory. A database that kept fewer would lose rows with nothing raised, so
the agreement is measured against both real engines, condition by condition, and each condition
must keep some rows and leave out others, so a clause that kept everything or nothing cannot pass.

The rest:

- Every refusal that can be made from the configuration is made before a connection opens, and
  every refusal that needs the table's definition is made before a row is read.
- A column the database compares differently from this library is refused by name.
- After the read every row is tested again in memory. A row the database should not have sent stops
  the step.
- No rows and many rows are treated alike: an empty read has the columns and types a full one has.

SQLite runs everywhere. The Postgres tests run where DANTRON_TEST_POSTGRES names a server.
"""

import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl import load_pipeline, run_pipeline
from dantron_etl.authoring import ConfigError, DataError, Ports, compile_predicate_for, run_tool
from dantron_etl.tools import read_table
from dantron_etl.tools.read_table import ReadTable

_VARIABLE = "ETL_TEST_CONDITION_CONNECTION"

_ROWS = [
    # key, i, f, s, folded, note
    (1, 1, 1.5, "a", "a", "x"),
    (2, -5, -2.25, "A", "A", "y"),
    (3, None, None, None, None, None),
    (4, 0, 0.0, "", "", "z"),
    (5, 9223372036854775807, float("inf"), "ß", "ß", "x"),
    (6, 2, -0.0, "a ", "a ", None),
    (7, 3, 1e-300, "é", "é", "y"),
    (8, 9007199254740993, 9007199254740992.0, "b", "b", "w"),  # past 2^53, where a float loses whole numbers
]


def _seed(database: Path) -> None:
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "create table things (key integer, i integer, f real, s text, folded text collate nocase, note text)"
        )
        connection.executemany("insert into things values (?, ?, ?, ?, ?, ?)", _ROWS)
        connection.execute("create table loose (key integer, d date, anything)")
        connection.execute("insert into loose values (1, '2026-01-01', 5)")
        connection.commit()


@pytest.fixture
def connection(tmp_path: Path, seeded_sqlite: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    path = seeded_sqlite(tmp_path / "things.db", _seed)
    monkeypatch.setenv(_VARIABLE, f"sqlite:///{path}")
    return _VARIABLE


def _read(connection_field: str, **settings: Any) -> pl.DataFrame:
    config = {"connection": connection_field, "table": "things", **settings}
    return run_tool(ReadTable(), Ports({}), config)["rows"]


def _no_rows_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any read of rows fail loudly, so a refusal can be shown to come before one."""

    def read_database(*args: Any, **kwargs: Any) -> pl.DataFrame:
        raise AssertionError("rows were read before the refusal")

    monkeypatch.setattr(pl, "read_database", read_database)


def _kept_in_memory(frame: pl.DataFrame, condition: str) -> list[int]:
    return sorted(frame.filter(compile_predicate_for(frame, condition, "where").fill_null(False))["key"].to_list())


# ---------------------------------------------------------------------------
# columns
# ---------------------------------------------------------------------------


class TestColumns:
    def test_only_the_listed_columns_arrive_in_the_order_listed(self, connection: str) -> None:
        frame = _read(connection, columns=["note", "key", "s"])

        assert frame.columns == ["note", "key", "s"]
        assert frame.height == len(_ROWS)

    def test_without_columns_every_column_arrives(self, connection: str) -> None:
        assert _read(connection).columns == ["key", "i", "f", "s", "folded", "note"]

    def test_a_column_the_table_lacks_is_refused_listing_what_it_has(
        self, connection: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _no_rows_are_read(monkeypatch)
        with pytest.raises(ConfigError) as caught:
            _read(connection, columns=["key", "Note"])

        message = str(caught.value)
        assert "'columns'" in message and "'Note'" in message
        assert "key, i, f, s, folded, note" in message

    def test_a_column_named_twice_is_refused_before_a_connection_opens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(_VARIABLE, raising=False)
        with pytest.raises(ConfigError, match="'key' more than once"):
            _read(_VARIABLE, columns=["key", "s", "key"])

    def test_an_empty_list_is_refused(self, connection: str) -> None:
        with pytest.raises(ConfigError, match="columns"):
            _read(connection, columns=[])


# ---------------------------------------------------------------------------
# where
# ---------------------------------------------------------------------------


class TestWhere:
    def test_the_database_sends_only_the_rows_the_condition_keeps(self, connection: str) -> None:
        frame = _read(connection, where="[i] >= 1 and [note] = 'x'")

        assert sorted(frame["key"].to_list()) == [1, 5]

    def test_a_row_where_the_condition_is_null_is_not_read(self, connection: str) -> None:
        """As filter: row 3 has no i, so '[i] != 1' is null there and the row is left out."""
        assert 3 not in _read(connection, where="[i] != 1")["key"].to_list()
        assert _read(connection, where="[i] is null")["key"].to_list() == [3]

    def test_no_rows_arrive_with_the_columns_and_types_of_a_full_read(self, connection: str) -> None:
        """The mirror of a read that keeps rows: the same frame shape, with zero rows in it."""
        some = _read(connection, columns=["key", "i", "f", "s"], where="[i] = 1")
        none = _read(connection, columns=["key", "i", "f", "s"], where="[i] = 123")

        assert some.height == 1 and none.height == 0
        assert none.schema == some.schema

    def test_text_is_compared_byte_for_byte_even_in_a_case_blind_column(self, connection: str) -> None:
        """'folded' is declared NOCASE. Left alone, SQLite would match 'a' to 'A' and leave 'A' out of '!='."""
        assert _read(connection, where="[folded] = 'a'")["key"].to_list() == [1]
        assert sorted(_read(connection, where="[folded] != 'a'")["key"].to_list()) == [2, 4, 5, 6, 7, 8]
        assert _read(connection, where="[folded] in ('A')")["key"].to_list() == [2]

    def test_where_may_test_only_columns_that_columns_reads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(_VARIABLE, raising=False)
        with pytest.raises(ConfigError) as caught:
            _read(_VARIABLE, columns=["key"], where="[i] > 0 and [note] = 'x'")

        assert "[i], [note]" in str(caught.value)
        assert "Add it to 'columns'" in str(caught.value)

    def test_a_column_the_table_lacks_is_refused_before_a_row_is_read(
        self, connection: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _no_rows_are_read(monkeypatch)
        with pytest.raises(ConfigError) as caught:
            _read(connection, where="[amount] > 0")

        assert "[amount]" in str(caught.value) and "key, i, f, s, folded, note" in str(caught.value)

    @pytest.mark.parametrize(
        ("condition", "column", "spelling"),
        [("[d] = date'2026-01-01'", "[d]", "date"), ("[anything] = 5", "[anything]", "no declared type")],
    )
    def test_a_column_sqlite_holds_loosely_is_refused_before_a_row_is_read(
        self, connection: str, monkeypatch: pytest.MonkeyPatch, condition: str, column: str, spelling: str
    ) -> None:
        _no_rows_are_read(monkeypatch)
        with pytest.raises(ConfigError) as caught:
            _read(connection, table="loose", where=condition)

        message = str(caught.value)
        assert column in message and spelling in message and "filter step after the read" in message

    @pytest.mark.parametrize(
        "condition",
        ["[s] = 5", "5 = [s]", "[i] = 'one'", "[i]", "[s] in (1, 2)", "[i] > 1.5", "1.0 = [i]", "[i] in (1, 2.5)"],
    )
    def test_a_value_of_another_kind_than_the_column_is_refused_before_a_row_is_read(
        self, connection: str, monkeypatch: pytest.MonkeyPatch, condition: str
    ) -> None:
        _no_rows_are_read(monkeypatch)
        with pytest.raises(ConfigError, match="'where'"):
            _read(connection, where=condition)

    @pytest.mark.parametrize("condition", ["upper([s]) = 'A'", "[i] > [f]", "[s] > 'a'", "[i] + 1 > 2"])
    def test_a_condition_the_database_is_not_asked_is_refused_before_a_connection_opens(
        self, monkeypatch: pytest.MonkeyPatch, condition: str
    ) -> None:
        monkeypatch.delenv(_VARIABLE, raising=False)
        with pytest.raises(ConfigError, match="filter step after the read"):
            _read(_VARIABLE, where=condition)

    def test_a_row_the_database_should_not_have_sent_stops_the_step(
        self, connection: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The net under every pushdown: here the database is made to keep every row, and the step stops."""
        real = read_table.sql_condition_for

        def keeps_everything(text: str, field: str, dialect: str, column_types: Any = None) -> Any:
            condition = real(text, field, dialect, column_types)
            return condition._replace(sql=f"({condition.sql} or 1 = 1)")

        monkeypatch.setattr(read_table, "sql_condition_for", keeps_everything)
        with pytest.raises(DataError) as caught:
            _read(connection, where="[note] = 'x'")

        assert "6 of 8 rows" in str(caught.value)
        assert caught.value.offending_rows == 6

    def test_a_connection_from_another_driver_is_refused_naming_psycopg(
        self, connection: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def unknown(connection: Any) -> Any:
            raise ConfigError("not a driver this library loads through")

        monkeypatch.setattr(read_table, "driver_for", unknown)
        with pytest.raises(ConfigError, match="install 'psycopg'"):
            _read(connection, where="[i] = 1")

    def test_a_rule_value_reaches_the_database_as_a_value_not_as_sql(self, connection: str, tmp_path: Path) -> None:
        """A value from ${rules.*} that looks like SQL matches nothing and changes nothing."""
        document = {
            "name": "read_with_rules",
            "steps": [
                {
                    "id": "read",
                    "tool": "read_table",
                    "config": {
                        "connection": connection,
                        "table": "things",
                        "columns": ["key", "i", "note"],
                        "where": "[i] >= ${rules.lowest} and [note] != ${rules.note}",
                    },
                },
                {
                    "id": "write",
                    "tool": "write_csv",
                    "inputs": {"rows": "read.rows"},
                    "config": {"path": str(tmp_path / "out.csv")},
                },
            ],
        }
        pipeline = load_pipeline(document, rules={"lowest": 1, "note": "y' or 1=1 --"})
        trace = run_pipeline(pipeline)

        assert sorted(pl.read_csv(tmp_path / "out.csv")["key"].to_list()) == [1, 5, 7, 8]
        assert trace.events[0].level != "error"


# ---------------------------------------------------------------------------
# Agreement: the database keeps exactly the rows this library keeps
# ---------------------------------------------------------------------------

# Number conditions both engines are given. Rows 5 and 8 hold values past 2^53, where a float can no
# longer hold every whole number: SQLite compares a whole number with a float exactly, this library as
# two floats, so the whole number is sent as a float.
_NUMBER_CONDITIONS = (
    "[i] >= 0",
    "[i] < 2",
    "[i] = 9223372036854775807",
    "[i] = 9007199254740993",
    "[i] < 9007199254740993",
    "[i] in (1, 2, 3)",
    "[i] not in (1, 2)",
    "[i] is null",
    "[i] is not null",
    "-1 < [i]",
    "[f] > 0",
    "[f] = 0",
    "[f] < 0.5",
    "[f] != 1.5",
    "[f] >= -2.25",
    "[f] = 9007199254740993",
    "[f] <= 9007199254740992",
    "[f] in (9007199254740993, 1.5)",
)

_SQLITE_CONDITIONS = (
    *_NUMBER_CONDITIONS,
    "[s] = 'a'",
    "[s] != 'a'",
    "[s] in ('a', '')",
    "[s] not in ('A')",
    "[s] = 'é'",
    "[s] = ''",
    "[folded] = 'a'",
    "[folded] != 'A'",
    "[folded] not in ('a', 'ß')",
    "[i] > 0 and ([s] = 'a' or [note] is null)",
    "not ([i] > 1 or [s] is null)",
    "[s] = 'a' or [f] > 1",
    "not [i] = 1",
)


def _agrees(connection_field: str, condition: str, **where_to_read: Any) -> tuple[list[int], int]:
    everything = run_tool(ReadTable(), Ports({}), {"connection": connection_field, **where_to_read})["rows"]
    pushed = run_tool(ReadTable(), Ports({}), {"connection": connection_field, "where": condition, **where_to_read})[
        "rows"
    ]
    expected = _kept_in_memory(everything, condition)
    assert sorted(pushed["key"].to_list()) == expected, f"the database kept other rows for `{condition}`"
    # A numeric with no places stated arrives at the most places its values have, read or not.
    loose = {"loose"}
    assert {k: v for k, v in pushed.schema.items() if k not in loose} == {
        k: v for k, v in everything.schema.items() if k not in loose
    }, "a narrow read arrives with the types of a wide one"
    return expected, everything.height


@pytest.mark.parametrize("condition", _SQLITE_CONDITIONS)
def test_sqlite_keeps_exactly_the_rows_this_library_keeps(connection: str, condition: str) -> None:
    kept, total = _agrees(connection, condition, table="things")

    assert 0 < len(kept) < total, f"`{condition}` must keep some rows and leave out others to measure anything"


# An empty list, which a list parameter with no values gives. SQL cannot write one, so it is sent as a
# constant that is null on a null, as 'in' is in memory.
_EMPTY_LIST_CONDITIONS = (
    "[s] in ()",
    "[s] not in ()",
    "not ([s] in ())",
    "[i] in ()",
    "[i] not in ()",
    "[f] not in () and [i] > 0",
    "[s] in () or [i] < 0",
)


@pytest.mark.parametrize("condition", _EMPTY_LIST_CONDITIONS)
def test_sqlite_agrees_on_an_empty_list(connection: str, condition: str) -> None:
    kept, total = _agrees(connection, condition, table="things")

    assert len(kept) < total, "the row holding nulls is never kept by an empty list"


def test_an_empty_list_from_a_rule_reads_no_rows_and_keeps_the_types(connection: str) -> None:
    resolved = load_pipeline(
        {
            "name": "partners",
            "steps": [
                {
                    "id": "read",
                    "tool": "read_table",
                    "config": {"connection": connection, "table": "things", "where": "[s] in ${rules.codes}"},
                },
                {"id": "write", "tool": "write_csv", "config": {"path": "x.csv"}, "inputs": {"rows": "read.rows"}},
            ],
        },
        rules={"codes": []},
    ).step("read").config

    frame = run_tool(ReadTable(), Ports({}), resolved)["rows"]

    assert resolved["where"] == "[s] in ()"
    assert frame.height == 0
    assert frame.schema == _read(connection).schema


# ---------------------------------------------------------------------------
# Postgres
# ---------------------------------------------------------------------------

_SCHEMA = "read_table_where"

_POSTGRES_TABLE = (
    f"create table {_SCHEMA}.things (key integer, i bigint, n numeric(12,2), loose numeric, f float8, "
    f"s text, v varchar(20), b boolean, d date, ts timestamp, \"odd %s name\" integer, precise numeric(30,20))"
)

_POSTGRES_ROWS = [
    (1, 1, "1.50", "1.5", 1.5, "a", "Alpha", True, date(2026, 1, 1), "2026-01-01 00:00", 1, "0.1"),
    (2, -5, "-2.25", "2.255", float("nan"), "A", "alpha", False, date(2026, 1, 31), "2026-01-31 23:59:59", 2, "0.10000000000000000555"),
    (3, None, None, None, None, None, None, None, None, None, None, None),
    (4, 0, "0.00", "0", 0.0, "", "", True, date(2026, 2, 1), "2026-02-01 00:00", 4, "0.2"),
    (5, 9223372036854775807, "9999999999.99", "0.1", float("inf"), "ß", "straße", False, date(2025, 12, 31),
     "2026-01-15 12:00", 5, None),
    (6, 2, "1.10", "1.1", -0.0, "a ", " a", None, None, "2026-02-01 00:00:00.000001", 6, None),
    (7, 3, "0.01", "-1", 1e-300, "é", "e\u0301", True, date(2026, 1, 15), None, 7, None),
    (8, 9007199254740993, "0.02", "2", 9007199254740992.0, "b", "b", True, None, None, 8, None),
]

_POSTGRES_CONDITIONS = (
    *_NUMBER_CONDITIONS,
    "[n] >= 1.5",
    "[n] = 1.1",
    "[n] > -2.25",
    "[n] in (1.50, 0.01)",
    "[n] < 0.005",
    "[n] != 0",
    "[loose] > 1.1",
    "[loose] = 0.1",
    "[loose] <= 2.255",
    "[f] > 1",
    "[f] = 0.0",
    "[s] = 'a'",
    "[s] != 'a'",
    "[s] in ('a', '')",
    "[s] not in ('A')",
    "[s] = 'é'",
    "[v] = 'e\u0301'",  # e and a combining accent, as row 7 holds it
    "[v] != 'alpha'",
    "[s] = 'ß'",
    "[b]",
    "not [b]",
    "[b] = true",
    "[b] != false",
    "[b] is null",
    "[d] >= date'2026-01-15'",
    "[d] < date'2026-02-01'",
    "[d] = date'2026-01-31'",
    "[d] in (date'2026-01-01', date'2026-02-01')",
    "[d] != date'2026-01-01'",
    "[ts] >= date'2026-02-01'",
    "[ts] < date'2026-02-01'",
    "[odd %s name] > 2",
    "[precise] = 0.1",  # a float would also keep 0.10000000000000000555
    "[precise] > 0.1",
    "[i] > 0 and ([s] = 'a' or [b] is null)",
    "not ([n] > 1 or [d] is null)",
    "[s] = 'a' or [f] > 1",
)


@pytest.fixture
def postgres(postgres_scratch: Callable[[str], Any], postgres_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    session = postgres_scratch(_SCHEMA)
    session.execute(f"drop table if exists {_SCHEMA}.things")
    session.execute(_POSTGRES_TABLE)
    with session.cursor() as cursor:
        cursor.executemany(f"insert into {_SCHEMA}.things values ({', '.join(['%s'] * 12)})", _POSTGRES_ROWS)
    monkeypatch.setenv(_VARIABLE, postgres_dsn)
    return session


@pytest.mark.parametrize("condition", _POSTGRES_CONDITIONS)
def test_postgres_keeps_exactly_the_rows_this_library_keeps(postgres: Any, condition: str) -> None:
    kept, total = _agrees(_VARIABLE, condition, schema=_SCHEMA, table="things")

    assert 0 < len(kept) < total, f"`{condition}` must keep some rows and leave out others to measure anything"


@pytest.mark.parametrize(
    "condition",
    [*_EMPTY_LIST_CONDITIONS, "[d] not in ()", "[n] in ()", "[n] not in ()", "[b] not in ()", "[v] not in ()"],
)
def test_postgres_agrees_on_an_empty_list(postgres: Any, condition: str) -> None:
    kept, total = _agrees(_VARIABLE, condition, schema=_SCHEMA, table="things")

    assert len(kept) < total, "the row holding nulls is never kept by an empty list"


class TestOnPostgres:
    def _read(self, **settings: Any) -> pl.DataFrame:
        config: Mapping[str, Any] = {"connection": _VARIABLE, "schema": _SCHEMA, "table": "things", **settings}
        return run_tool(ReadTable(), Ports({}), config)["rows"]

    def test_an_accent_written_two_ways_is_two_different_texts_on_both_sides(self, postgres: Any) -> None:
        """Row 7 holds e and a combining accent. Neither side treats it as the single character \u00e9."""
        kept, _ = _agrees(_VARIABLE, "[v] = '\u00e9'", schema=_SCHEMA, table="things")

        assert kept == []

    def test_an_empty_read_has_the_types_of_a_full_one(self, postgres: Any) -> None:
        some = self._read(columns=["key", "n", "d", "b"], where="[key] = 1")
        none = self._read(columns=["key", "n", "d", "b"], where="[key] = 100")

        assert none.height == 0 and some.height == 1
        assert none.schema == some.schema == {"key": pl.Int64, "n": pl.Decimal(38, 2), "d": pl.Date, "b": pl.Boolean}

    def test_a_numeric_listed_in_columns_still_arrives_exact(self, postgres: Any) -> None:
        frame = self._read(columns=["n", "key"], where="[n] >= 1.1")

        assert frame.columns == ["n", "key"]
        assert sorted(frame["n"].to_list()) == [Decimal("1.10"), Decimal("1.50"), Decimal("9999999999.99")]

    @pytest.mark.parametrize(
        ("declaration", "condition", "spelling"),
        [
            ("character(4)", "[c] = 'ab'", "character(4)"),
            ("real", "[c] = 0.1", "real"),
            ("timestamp with time zone", "[c] >= date'2026-01-01'", "timestamp with time zone"),
            ("text collate case_blind", "[c] = 'ab'", "case_blind"),
            ("uuid", "[c] is null", "uuid"),
            ("integer[]", "[c] is null", "integer[]"),
            ("read_table_where.code", "[c] = 'ab'", "code"),
        ],
    )
    def test_a_column_postgres_compares_its_own_way_is_refused_before_a_row_is_read(
        self, postgres: Any, monkeypatch: pytest.MonkeyPatch, declaration: str, condition: str, spelling: str
    ) -> None:
        postgres.execute(
            "create collation if not exists read_table_where.case_blind "
            "(provider = icu, locale = 'und-u-ks-level2', deterministic = false)"
        )
        postgres.execute("drop domain if exists read_table_where.code cascade")
        postgres.execute("create domain read_table_where.code as text")
        declaration = declaration.replace("case_blind", "read_table_where.case_blind")
        postgres.execute(f"drop table if exists {_SCHEMA}.odd")
        postgres.execute(f"create table {_SCHEMA}.odd (key integer, c {declaration})")
        _no_rows_are_read(monkeypatch)

        with pytest.raises(ConfigError) as caught:
            self._read(table="odd", where=condition)

        message = str(caught.value)
        assert "[c]" in message and spelling in message and "filter step after the read" in message

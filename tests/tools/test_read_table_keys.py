"""Tests for read_table's 'where_in': read only the rows whose key an earlier step holds.

'where_in' promises to pair keys as join does. So the measure is join itself: for each set of keys,
the rows the database sends must be exactly the table rows join pairs with those keys, on SQLite and
on Postgres. Each case must keep some rows and leave out others, so a clause that kept everything
or nothing cannot pass.

The rest:

- The step reads a `keys` port only when 'where_in' is set, and the loader holds the wiring to that.
- A key column of a kind keys cannot be, or of another kind than the table's column, is refused
  before a row is read.
- No keys at all, and many keys, are read the same way: one statement, the table's columns and types.
- Every row that arrives is checked against the keys again.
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
from dantron_etl.authoring import ConfigError, DataError, PortError, Ports, run_tool
from dantron_etl.contract import input_ports_for
from dantron_etl.errors import PipelineError
from dantron_etl.registry import get_tool
from dantron_etl.tools import read_table
from dantron_etl.tools.read_table import ReadTable

_VARIABLE = "ETL_TEST_KEYS_CONNECTION"

_ROWS = [
    # key, code, label, folded, flag
    (1, 10, "a", "a", 1),
    (2, 20, "A", "A", 0),
    (3, None, None, None, 1),
    (4, 10, "a ", "a ", 0),
    (5, 9007199254740992, "é", "é", 1),
    (6, 30, "b", "b", 1),
    (7, 9007199254740993, "", "", 0),
    (8, 40, None, None, None),
]


def _seed(database: Path) -> None:
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "create table things (key integer, code integer, label text, folded text collate nocase, flag integer)"
        )
        connection.executemany("insert into things values (?, ?, ?, ?, ?)", _ROWS)
        connection.execute("create table loose (key integer, d date, anything)")
        connection.execute("insert into loose values (1, '2026-01-01', 5)")
        connection.execute("create table wanted (code integer)")
        connection.executemany("insert into wanted values (?)", [(10,), (30,), (10,), (None,), (99,)])
        connection.commit()


@pytest.fixture
def connection(tmp_path: Path, seeded_sqlite: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    path = seeded_sqlite(tmp_path / "keys.db", _seed)
    monkeypatch.setenv(_VARIABLE, f"sqlite:///{path}")
    return _VARIABLE


def _read(connection_field: str, keys: pl.DataFrame, column: str, key: str = "k", **settings: Any) -> pl.DataFrame:
    config = {
        "connection": connection_field,
        "table": "things",
        "where_in": {"column": column, "key": key},
        **settings,
    }
    return run_tool(ReadTable(), Ports({"keys": keys}), config)["rows"]


def _keys(*values: Any, dtype: Any = None) -> pl.DataFrame:
    return pl.DataFrame({"k": pl.Series(list(values), dtype=dtype)})


def _no_rows_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def read_database(*args: Any, **kwargs: Any) -> pl.DataFrame:
        raise AssertionError("rows were read before the refusal")

    monkeypatch.setattr(pl, "read_database", read_database)


def _paired_by_join(everything: pl.DataFrame, column: str, keys: pl.DataFrame) -> list[int]:
    """The keys of the table rows join pairs with ``keys``: the measure 'where_in' is held to."""
    joined = run_tool(
        get_tool("join"),
        Ports({"left": everything, "right": keys.rename({"k": "the_key"})}),
        {"left_keys": [column], "right_keys": ["the_key"], "how": "inner"},
    )["joined"]
    return sorted(set(joined["key"].to_list()))


# ---------------------------------------------------------------------------
# The keys port
# ---------------------------------------------------------------------------


class TestTheKeysPort:
    def test_the_step_reads_keys_only_when_where_in_is_set(self) -> None:
        tool = ReadTable()

        assert input_ports_for(tool, {"connection": "X", "table": "t"}) == ()
        assert input_ports_for(tool, {"table": "t", "where_in": {"column": "c", "key": "k"}}) == ("keys",)
        assert tuple(tool.input_ports) == ()

    def test_keys_handed_to_a_step_without_where_in_are_refused(self, connection: str) -> None:
        with pytest.raises(PortError, match="keys"):
            run_tool(ReadTable(), Ports({"keys": _keys(1)}), {"connection": connection, "table": "things"})

    def _document(self, connection: str, tmp_path: Path, *, wired: bool, where_in: bool) -> dict[str, Any]:
        reader: dict[str, Any] = {
            "id": "read",
            "tool": "read_table",
            "config": {"connection": connection, "table": "things", "columns": ["key", "code"]},
        }
        if where_in:
            reader["config"]["where_in"] = {"column": "code", "key": "code"}
        if wired:
            reader["inputs"] = {"keys": "wanted.rows"}
        return {
            "name": "read_for_keys",
            "steps": [
                {"id": "wanted", "tool": "read_table", "config": {"connection": connection, "table": "wanted"}},
                reader,
                {
                    "id": "write",
                    "tool": "write_csv",
                    "inputs": {"rows": "read.rows"},
                    "config": {"path": str(tmp_path / "out.csv")},
                },
            ],
        }

    def test_a_flow_reads_the_rows_for_keys_an_earlier_step_found(self, connection: str, tmp_path: Path) -> None:
        run_pipeline(load_pipeline(self._document(connection, tmp_path, wired=True, where_in=True)))

        assert sorted(pl.read_csv(tmp_path / "out.csv")["key"].to_list()) == [1, 4, 6]

    @pytest.mark.parametrize(("wired", "where_in"), [(False, True), (True, False)], ids=["unwired", "unasked"])
    def test_the_loader_refuses_keys_wired_without_where_in_and_the_mirror(
        self, connection: str, tmp_path: Path, wired: bool, where_in: bool
    ) -> None:
        with pytest.raises(PipelineError, match="keys"):
            load_pipeline(self._document(connection, tmp_path, wired=wired, where_in=where_in))


# ---------------------------------------------------------------------------
# What arrives
# ---------------------------------------------------------------------------


class TestRowsForKeys:
    def test_each_row_arrives_once_however_often_its_key_is_asked_for(self, connection: str) -> None:
        frame = _read(connection, _keys(10, 10, 10), "code")

        assert sorted(frame["key"].to_list()) == [1, 4]

    def test_a_blank_key_matches_nothing_and_a_blank_in_the_table_is_matched_by_no_key(self, connection: str) -> None:
        assert sorted(_read(connection, _keys(None, 20), "code")["key"].to_list()) == [2]
        assert _read(connection, _keys(None, None, dtype=pl.Int64), "code").height == 0

    def test_no_keys_read_no_rows_with_the_columns_and_types_of_some(self, connection: str) -> None:
        """The mirror of a read that finds rows: zero keys, all-blank keys and an untyped empty branch."""
        some = _read(connection, _keys(20), "code", columns=["key", "code", "label"])
        assert some.height == 1
        for keys in (_keys(dtype=pl.Int64), _keys(None, dtype=pl.Int64), pl.DataFrame({"k": pl.Series([None])})):
            none = _read(connection, keys, "code", columns=["key", "code", "label"])
            assert none.height == 0
            assert none.schema == some.schema

    def test_a_column_blank_in_every_row_read_keeps_the_tables_type(self, connection: str) -> None:
        """Row 8 has no label. Read alone it would arrive as Null, and the week after as text."""
        frame = _read(connection, _keys(40), "code", columns=["key", "code", "label"])

        assert frame["label"].to_list() == [None]
        assert frame.schema["label"] == pl.String

    def test_where_and_where_in_must_both_hold(self, connection: str) -> None:
        frame = _read(connection, _keys(10, 30), "code", where="[flag] = 1")

        assert sorted(frame["key"].to_list()) == [1, 6]

    def test_text_keys_match_byte_for_byte_even_in_a_case_blind_column(self, connection: str) -> None:
        assert _read(connection, _keys("a"), "folded")["key"].to_list() == [1]
        assert _read(connection, _keys("A"), "folded")["key"].to_list() == [2]

    def test_whole_numbers_past_two_to_the_53_match_exactly(self, connection: str) -> None:
        assert _read(connection, _keys(9007199254740993), "code")["key"].to_list() == [7]

    def test_a_text_key_held_as_categories_matches_as_text(self, connection: str) -> None:
        assert _read(connection, _keys("b", dtype=pl.Categorical), "label")["key"].to_list() == [6]

    def test_a_hundred_thousand_keys_go_in_one_statement(self, connection: str) -> None:
        keys = pl.DataFrame({"k": pl.int_range(0, 100_000, eager=True)})

        assert sorted(_read(connection, keys, "code")["key"].to_list()) == [1, 2, 4, 6, 8]

    def test_keys_with_a_quote_or_a_bracket_are_values_not_sql(self, connection: str) -> None:
        assert _read(connection, _keys("a' or '1'='1", '"]', "b"), "label")["key"].to_list() == [6]


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


class TestRefusedBeforeARowIsRead:
    def test_a_key_column_the_port_lacks_is_refused_naming_what_is_there(
        self, connection: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _no_rows_are_read(monkeypatch)
        with pytest.raises(ConfigError) as caught:
            _read(connection, _keys(1), "code", key="K")

        assert "'where_in.key'" in str(caught.value) and "K" in str(caught.value)

    @pytest.mark.parametrize(
        ("dtype", "words"),
        [(pl.Float64, "A float cannot be matched exactly"), (pl.Boolean, "Convert it first"), (pl.Datetime, "Convert")],
    )
    def test_a_key_column_of_a_kind_keys_cannot_be_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, dtype: Any, words: str
    ) -> None:
        monkeypatch.delenv(_VARIABLE, raising=False)
        with pytest.raises(ConfigError) as caught:
            _read(_VARIABLE, pl.DataFrame({"k": pl.Series([], dtype=dtype)}), "code")

        assert words in str(caught.value) and "cast_columns" in str(caught.value)

    @pytest.mark.parametrize(
        ("keys", "column", "words"),
        [
            (_keys("10"), "code", "holds whole numbers"),
            (_keys(10), "label", "holds text"),
            (_keys(Decimal("10.00"), dtype=pl.Decimal(38, 2)), "code", "SQLite holds no exact decimals"),
        ],
        ids=["text-keys", "number-keys", "decimal-keys"],
    )
    def test_keys_of_another_kind_than_the_column_are_refused(
        self, connection: str, monkeypatch: pytest.MonkeyPatch, keys: pl.DataFrame, column: str, words: str
    ) -> None:
        _no_rows_are_read(monkeypatch)
        with pytest.raises(ConfigError) as caught:
            _read(connection, keys, column)

        assert words in str(caught.value)

    @pytest.mark.parametrize(("column", "spelling"), [("d", "date"), ("anything", "no declared type")])
    def test_a_column_sqlite_holds_loosely_is_refused(
        self, connection: str, monkeypatch: pytest.MonkeyPatch, column: str, spelling: str
    ) -> None:
        _no_rows_are_read(monkeypatch)
        with pytest.raises(ConfigError) as caught:
            _read(connection, _keys(1), column, table="loose")

        assert f"[{column}]" in str(caught.value) and spelling in str(caught.value)

    def test_a_column_the_table_lacks_is_refused(self, connection: str, monkeypatch: pytest.MonkeyPatch) -> None:
        _no_rows_are_read(monkeypatch)
        with pytest.raises(ConfigError, match="does not have"):
            _read(connection, _keys(1), "Code")

    def test_where_in_column_must_be_read_by_columns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(_VARIABLE, raising=False)
        with pytest.raises(ConfigError, match="Add it to 'columns'"):
            _read(_VARIABLE, _keys(1), "code", columns=["key"])

    @pytest.mark.parametrize(
        "keys",
        [_keys(5, 2**64 - 1, dtype=pl.UInt64), _keys(5, -(2**64), dtype=pl.Int128)],
        ids=["too-large", "too-small"],
    )
    def test_a_whole_number_no_database_column_holds_stops_the_step_naming_it(
        self, connection: str, keys: pl.DataFrame
    ) -> None:
        with pytest.raises(DataError) as caught:
            _read(connection, keys, "code")

        assert "too large or too small" in str(caught.value)
        assert caught.value.offending_rows == 1

    def test_a_row_matching_no_key_stops_the_step(self, connection: str, monkeypatch: pytest.MonkeyPatch) -> None:
        """The net under the read: here the database is made to send every row, and the step stops."""
        real = read_table._keys_clause

        def every_row(*args: Any) -> tuple[str, Any]:
            clause, values = real(*args)
            return "(? is not null)", values

        monkeypatch.setattr(read_table, "_keys_clause", every_row)
        with pytest.raises(DataError) as caught:
            _read(connection, _keys(10), "code")

        assert "6 of 8 rows" in str(caught.value)


class TestTheRecheck:
    """The check after the read, on its own: the database is made to send rows it should not."""

    def test_a_decimal_key_with_more_places_than_the_column_matches_no_rounded_value(self) -> None:
        """Rounded to the column's two places, 1.505 would pass a 1.51 or a 1.50 the database wrongly sent."""
        frame = pl.DataFrame({"n": pl.Series([Decimal("1.51"), Decimal("1.50")], dtype=pl.Decimal(38, 2))})
        keys = pl.Series([Decimal("1.505")], dtype=pl.Decimal(38, 3))

        with pytest.raises(DataError, match="2 of 2 rows"):
            read_table._refuse_rows_matching_no_key(frame, "n", keys, "t")

    def test_a_whole_number_key_matches_the_same_value_held_as_a_decimal(self) -> None:
        frame = pl.DataFrame({"n": pl.Series([Decimal("5.00"), Decimal("-0.00")], dtype=pl.Decimal(38, 2))})

        read_table._refuse_rows_matching_no_key(frame, "n", pl.Series([5, 0]), "t")

    @pytest.mark.parametrize(
        ("column", "keys"),
        [
            (pl.Series([Decimal(5)], dtype=pl.Decimal(38, 20)), pl.Series([5, 2**63 - 1])),
            (pl.Series([Decimal(5)], dtype=pl.Decimal(38, 4)), pl.Series([Decimal(5), Decimal(10**35)], dtype=pl.Decimal(38, 0))),
        ],
        ids=["wide-key-many-places", "wide-decimal-key"],
    )
    def test_values_too_wide_to_share_places_are_still_compared(self, column: pl.Series, keys: pl.Series) -> None:
        """Brought to the column's places, a wide key would no longer fit in 38 digits. Compared by its digits, it fits."""
        read_table._refuse_rows_matching_no_key(pl.DataFrame({"n": column}), "n", keys, "t")


# ---------------------------------------------------------------------------
# Agreement with join
# ---------------------------------------------------------------------------

_SQLITE_CASES = [
    ("code", _keys(10, 30, 99)),
    ("code", _keys(20, None)),
    ("code", _keys(9007199254740993)),
    ("code", _keys(9007199254740992, 9007199254740993)),
    ("label", _keys("a", "", "z")),
    ("label", _keys("a ", "é")),
    ("folded", _keys("a", "b")),
    ("folded", _keys("A", None)),
]


@pytest.mark.parametrize(("column", "keys"), _SQLITE_CASES)
def test_sqlite_sends_exactly_the_rows_join_pairs(connection: str, column: str, keys: pl.DataFrame) -> None:
    everything = run_tool(ReadTable(), Ports({}), {"connection": connection, "table": "things"})["rows"]
    expected = _paired_by_join(everything, column, keys)

    assert sorted(_read(connection, keys, column)["key"].to_list()) == expected
    assert 0 < len(expected) < everything.height


_SCHEMA = "read_table_keys"

_POSTGRES_TABLE = (
    f"create table {_SCHEMA}.things (key integer, small integer, big bigint, n numeric(12,2), loose numeric, "
    f"t text, v varchar(10), d date, \"odd %s name\" bigint)"
)

_POSTGRES_ROWS = [
    (1, 1, 1, "1.00", "1", "a", "Alpha", date(2026, 1, 1), 1),
    (2, 2, 9007199254740993, "2.50", "2.5", "A", "alpha", date(2026, 1, 31), 2),
    (3, None, None, None, None, None, None, None, None),
    (4, 2147483647, 9223372036854775807, "-0.01", "0.010", "a ", " a", date(2025, 12, 31), 4),
    (5, -3, -3, "1.50", "1.50", "é", "é", date(2026, 2, 1), 5),
    (6, 0, 0, "0.00", "0", "", "", date(2026, 1, 15), 6),
]

_POSTGRES_CASES = [
    ("small", _keys(1, 2147483647, 5)),
    ("small", _keys(2, None)),
    ("big", _keys(9007199254740993, 9223372036854775807)),
    ("big", _keys(9007199254740992)),  # matches nothing: a float would have matched row 2
    ("n", _keys(Decimal("1.5"), Decimal("2.5000"), dtype=pl.Decimal(38, 4))),
    ("n", _keys(1, 0)),  # whole numbers pair with an exact decimal, as in join
    ("n", _keys(Decimal("-0.010"), dtype=pl.Decimal(38, 3))),
    ("loose", _keys(Decimal("0.01"), Decimal("2.5"), dtype=pl.Decimal(38, 2))),
    ("small", _keys(Decimal("1.00"), Decimal("2.50"), dtype=pl.Decimal(38, 2))),
    ("t", _keys("a", "", "zz")),
    ("t", _keys("a ", "A")),
    ("t", _keys("é")),
    ("v", _keys("é", "alpha")),
    ("d", _keys(date(2026, 1, 1), date(2026, 2, 1), date(2030, 1, 1))),
    ("odd %s name", _keys(4, 5)),
]


@pytest.fixture
def postgres(postgres_scratch: Callable[[str], Any], postgres_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    session = postgres_scratch(_SCHEMA)
    session.execute(f"drop table if exists {_SCHEMA}.things")
    session.execute(_POSTGRES_TABLE)
    with session.cursor() as cursor:
        cursor.executemany(f"insert into {_SCHEMA}.things values ({', '.join(['%s'] * 9)})", _POSTGRES_ROWS)
    monkeypatch.setenv(_VARIABLE, postgres_dsn)
    return session


def _read_postgres(keys: pl.DataFrame, column: str, **settings: Any) -> pl.DataFrame:
    config: Mapping[str, Any] = {
        "connection": _VARIABLE,
        "schema": _SCHEMA,
        "table": "things",
        "where_in": {"column": column, "key": "k"},
        **settings,
    }
    return run_tool(ReadTable(), Ports({"keys": keys}), config)["rows"]


@pytest.mark.parametrize(("column", "keys"), _POSTGRES_CASES)
def test_postgres_sends_exactly_the_rows_join_pairs(postgres: Any, column: str, keys: pl.DataFrame) -> None:
    everything = run_tool(
        ReadTable(), Ports({}), {"connection": _VARIABLE, "schema": _SCHEMA, "table": "things"}
    )["rows"]
    expected = _paired_by_join(everything, column, keys)

    assert sorted(_read_postgres(keys, column)["key"].to_list()) == expected
    if column != "big" or keys.height > 1:
        assert 0 < len(expected) < everything.height


class TestOnPostgres:
    def test_no_keys_read_no_rows_with_the_types_of_some(self, postgres: Any) -> None:
        some = _read_postgres(_keys(1), "small", columns=["key", "small", "n", "d"])
        none = _read_postgres(_keys(dtype=pl.Int64), "small", columns=["key", "small", "n", "d"])

        assert some.height == 1 and none.height == 0
        assert none.schema == some.schema == {"key": pl.Int64, "small": pl.Int64, "n": pl.Decimal(38, 2), "d": pl.Date}

    @pytest.mark.parametrize(
        ("declaration", "keys"),
        [
            ("numeric(38,20)", _keys(5, 2**63 - 1)),
            ("numeric", _keys(5, 10**18)),
            ("numeric(38,4)", _keys(Decimal(5), Decimal(10**35), dtype=pl.Decimal(38, 0))),
        ],
    )
    def test_a_key_too_wide_for_the_columns_places_matches_nothing_and_stops_nothing(
        self, postgres: Any, declaration: str, keys: pl.DataFrame
    ) -> None:
        postgres.execute(f"drop table if exists {_SCHEMA}.wide")
        postgres.execute(f"create table {_SCHEMA}.wide (key integer, d {declaration})")
        postgres.execute(f"insert into {_SCHEMA}.wide values (1, 5.00000000000000000000), (2, 7.5)")
        everything = run_tool(
            ReadTable(), Ports({}), {"connection": _VARIABLE, "schema": _SCHEMA, "table": "wide"}
        )["rows"]

        assert sorted(_read_postgres(keys, "d", table="wide")["key"].to_list()) == [1]
        assert _paired_by_join(everything, "d", keys) == [1]

    def test_three_hundred_thousand_keys_go_in_one_statement(self, postgres: Any) -> None:
        keys = pl.DataFrame({"k": pl.int_range(-150_000, 150_000, eager=True)})

        assert sorted(_read_postgres(keys, "small", where="[key] < 6")["key"].to_list()) == [1, 2, 5]

    def test_keys_meet_where_on_the_same_read(self, postgres: Any) -> None:
        frame = _read_postgres(_keys("a", "A", "a "), "t", where="[d] < date'2026-01-15'")

        assert sorted(frame["key"].to_list()) == [1, 4], "row 2 holds 'A' but its date is the 31st"

    @pytest.mark.parametrize(
        ("declaration", "keys", "spelling"),
        [
            ("character(4)", _keys("ab"), "character(4)"),
            ("real", _keys(1), "real"),
            ("double precision", _keys(1), "double precision"),
            ("timestamp", _keys(date(2026, 1, 1)), "timestamp"),
            ("boolean", _keys(1), "boolean"),
        ],
    )
    def test_a_column_keys_are_not_matched_in_is_refused_before_a_row_is_read(
        self, postgres: Any, monkeypatch: pytest.MonkeyPatch, declaration: str, keys: pl.DataFrame, spelling: str
    ) -> None:
        postgres.execute(f"drop table if exists {_SCHEMA}.odd")
        postgres.execute(f"create table {_SCHEMA}.odd (key integer, c {declaration})")
        _no_rows_are_read(monkeypatch)

        with pytest.raises(ConfigError) as caught:
            _read_postgres(keys, "c", table="odd")

        message = str(caught.value)
        assert "[c]" in message and spelling in message and "join to the keys after the read" in message

    def test_dates_and_text_do_not_pair(self, postgres: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        _no_rows_are_read(monkeypatch)
        with pytest.raises(ConfigError, match="would never be equal"):
            _read_postgres(_keys("2026-01-01"), "d")

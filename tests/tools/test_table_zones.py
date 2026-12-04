"""Timestamps into Postgres timestamp columns: the zone must match, and the stored moment never depends on the login.

The tool's own connection is opened with the session TimeZone set to America/Toronto, through the
address's options, so every write below meets a login whose zone is not UTC. A control test proves
that session really reads a time with no zone as Toronto's.

The rules pinned here, each with its mirror:

- write_table and publish_tables refuse a timestamp with no zone bound for a ``timestamp with time
  zone`` column, naming the table, the column and with_zone([col], 'UTC'). Mirror: a zoned timestamp
  bound for a ``timestamp without time zone`` column is refused, naming local_time([col], ...).
  Both are refused with zero rows and with rows, at any declared precision, and before anything is
  written: the table keeps its rows, and in a publish so does every other table.
- A zoned timestamp into a zoned column and a plain one into a plain column are written, and the
  stored moment is the one meant, not shifted by the login's zone. For publish_tables in each mode.
- A column of nothing but nulls is not refused for either kind of column.
- publish_tables' stamp: into a zoned stamp column it is the moment of the publish, whatever the
  login's zone; into a plain one it is the UTC clock time, as before. The receipt shows the UTC
  clock time with no zone either way.
- SQLite has no zone types: a zoned or plain timestamp into a column declared either way is written,
  and the stamp is stored as the UTC clock time with no offset, as before, whatever the column says.

They run where DANTRON_TEST_POSTGRES names a server, except the SQLite ones.
"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import DataError, Ports, run_tool
from dantron_etl.tools.publish_tables import PublishTables
from dantron_etl.tools.write_table import WriteTable

_VARIABLE = "TABLE_ZONES_DSN"
_SCHEMA = "table_zones"
_TORONTO = "options=-c%20TimeZone%3DAmerica/Toronto"

#: 23:59:59 UTC on 3 December: 18:59:59 in Toronto, and 04:59:59 the next day if read as Toronto's.
_MOMENT = datetime(2026, 12, 3, 23, 59, 59, tzinfo=UTC)
_WALL = datetime(2026, 12, 3, 23, 59, 59)
_EARLIER = datetime(2026, 1, 1, 0, 0, 0)

_TABLES = {
    "zoned": "id integer, at timestamptz",
    "zoned_ms": "id integer, at timestamp(3) with time zone",
    "plain": "id integer, at timestamp",
    "plain_ms": "id integer, at timestamp(3) without time zone",
    "zoned_keyed": "id integer primary key, at timestamptz",
    "bystander": "id integer, at timestamp",
    "stamped_zoned": "id integer primary key, published_at timestamptz",
    "stamped_plain": "id integer primary key, published_at timestamp",
}


def _toronto(dsn: str) -> str:
    return f"{dsn}{'&' if '?' in dsn else '?'}{_TORONTO}"


@pytest.fixture
def session(postgres_scratch: Any, postgres_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The scratch schema's tables, each holding one earlier row; the tools connect in Toronto's zone."""
    connection = postgres_scratch(_SCHEMA)
    for table, columns in _TABLES.items():
        connection.execute(f"drop table if exists {_SCHEMA}.{table}")
        connection.execute(f"create table {_SCHEMA}.{table} ({columns})")
        zoned = "zoned" in table
        connection.execute(
            f"insert into {_SCHEMA}.{table} values (0, %s)", (_EARLIER.replace(tzinfo=UTC) if zoned else _EARLIER,)
        )
    monkeypatch.setenv(_VARIABLE, _toronto(postgres_dsn))
    return connection


def _stored(connection: Any, table: str, column: str = "at") -> list[Any]:
    return [row[0] for row in connection.execute(f"select {column} from {_SCHEMA}.{table} order by id").fetchall()]


def _frame(value: datetime | None, *, zoned: bool, rows: int = 1) -> pl.DataFrame:
    dtype = pl.Datetime("us", "UTC") if zoned else pl.Datetime("us")
    naive = value.replace(tzinfo=None) if value is not None else None
    series = pl.Series("at", [naive] * rows, dtype=pl.Datetime("us"))
    if zoned:
        series = series.dt.replace_time_zone("UTC")
    return pl.DataFrame({"id": pl.Series(list(range(1, rows + 1)), dtype=pl.Int32), "at": series.cast(dtype)})


def _write(table: str, frame: pl.DataFrame, mode: str = "append") -> None:
    config = {"connection": _VARIABLE, "schema": _SCHEMA, "table": table, "mode": mode, "allow_empty": True}
    run_tool(WriteTable(), Ports({"rows": frame}), config)


def _publish(table: str, frame: pl.DataFrame, mode: str = "append", **extra: Any) -> pl.DataFrame:
    """Publish ``frame`` to ``table`` and return the receipt.

    Without a stamp, a second table, 'bystander', is replaced in the same unit, so a refusal can be
    seen to leave it alone too.
    """
    entry: dict[str, Any] = {"port": "rows", "table": table, "mode": mode, "allow_empty": True}
    if mode == "merge":
        entry.update(keys=["id"], when_incoming_is_null="overwrite")
    entries, ports = [entry], {"rows": frame}
    if "stamp_column" not in extra:
        entries.append({"port": "other", "table": "bystander", "mode": "replace"})
        ports["other"] = _frame(_WALL, zoned=False, rows=1)
    config = {"connection": _VARIABLE, "schema": _SCHEMA, "tables": entries, **extra}
    return run_tool(PublishTables(), Ports(ports), config)["receipt"]


_WRITERS = {"write_table": _write, "publish_tables": _publish}


class TestTheSessionReallyIsToronto:
    def test_a_time_with_no_zone_is_read_as_torontos_on_the_tools_address(self, session: Any, postgres_dsn: str) -> None:
        import psycopg

        with psycopg.connect(_toronto(postgres_dsn)) as connection:
            assert connection.execute("show timezone").fetchone()[0] == "America/Toronto"
            read = connection.execute("select %s::text::timestamptz", (_WALL.isoformat(),)).fetchone()[0]
        assert read == datetime(2026, 12, 4, 4, 59, 59, tzinfo=UTC)


class TestAZoneThatDoesNotMatchIsRefused:
    @pytest.mark.parametrize("rows", [0, 2])
    @pytest.mark.parametrize("table", ["zoned", "zoned_ms"])
    @pytest.mark.parametrize("tool", sorted(_WRITERS))
    def test_a_timestamp_with_no_zone_into_a_zoned_column(self, session: Any, tool: str, table: str, rows: int) -> None:
        before = {name: _stored(session, name) for name in ("zoned", "zoned_ms", "bystander")}
        with pytest.raises(DataError) as raised:
            _WRITERS[tool](table, _frame(_WALL, zoned=False, rows=rows))
        said = str(raised.value)
        assert f"'{_SCHEMA}.{table}'" in said and "column 'at'" in said, said
        assert "timestamp with time zone" in said and "with_zone([at], 'UTC')" in said, said
        assert "nothing is written" in said
        assert {name: _stored(session, name) for name in before} == before

    @pytest.mark.parametrize("rows", [0, 2])
    @pytest.mark.parametrize("table", ["plain", "plain_ms"])
    @pytest.mark.parametrize("tool", sorted(_WRITERS))
    def test_a_zoned_timestamp_into_a_plain_column(self, session: Any, tool: str, table: str, rows: int) -> None:
        before = {name: _stored(session, name) for name in ("plain", "plain_ms", "bystander")}
        with pytest.raises(DataError) as raised:
            _WRITERS[tool](table, _frame(_MOMENT, zoned=True, rows=rows))
        said = str(raised.value)
        assert f"'{_SCHEMA}.{table}'" in said and "column 'at'" in said, said
        assert "time zone 'UTC'" in said and "timestamp without time zone" in said, said
        assert "local_time([at], " in said and "nothing is written" in said, said
        assert {name: _stored(session, name) for name in before} == before


class TestAMatchingZoneIsWrittenAsTheMomentMeant:
    @pytest.mark.parametrize("table", ["zoned", "zoned_ms"])
    @pytest.mark.parametrize("tool", sorted(_WRITERS))
    def test_a_zoned_timestamp_into_a_zoned_column(self, session: Any, tool: str, table: str) -> None:
        _WRITERS[tool](table, _frame(_MOMENT, zoned=True))
        assert _stored(session, table) == [_EARLIER.replace(tzinfo=UTC), _MOMENT]

    @pytest.mark.parametrize("table", ["plain", "plain_ms"])
    @pytest.mark.parametrize("tool", sorted(_WRITERS))
    def test_a_plain_timestamp_into_a_plain_column(self, session: Any, tool: str, table: str) -> None:
        _WRITERS[tool](table, _frame(_WALL, zoned=False))
        assert _stored(session, table) == [_EARLIER, _WALL]

    @pytest.mark.parametrize("mode", ["replace", "append", "merge"])
    def test_every_publish_mode_stores_the_moment(self, session: Any, mode: str) -> None:
        _publish("zoned_keyed", _frame(_MOMENT, zoned=True), mode=mode)
        assert _stored(session, "zoned_keyed")[-1] == _MOMENT

    @pytest.mark.parametrize("table", ["zoned", "plain"])
    @pytest.mark.parametrize("tool", sorted(_WRITERS))
    def test_a_column_of_nothing_but_nulls_is_not_refused(self, session: Any, tool: str, table: str) -> None:
        frame = pl.DataFrame({"id": pl.Series([1], dtype=pl.Int32), "at": pl.Series([None], dtype=pl.Null)})
        _WRITERS[tool](table, frame)
        assert _stored(session, table)[-1] is None


class TestTheStamp:
    def _stamp(self, table: str) -> tuple[datetime, datetime, datetime, pl.DataFrame]:
        before = datetime.now(UTC).replace(microsecond=0)
        receipt = _publish(table, _frame(None, zoned=False).drop("at"), mode="replace", stamp_column="published_at")
        after = datetime.now(UTC)
        return before, after, receipt["published_at"][0], receipt

    def test_into_a_zoned_column_it_is_the_moment_of_the_publish(self, session: Any) -> None:
        before, after, shown, receipt = self._stamp("stamped_zoned")
        (stored,) = _stored(session, "stamped_zoned", "published_at")
        assert stored.utcoffset() is not None and before <= stored <= after, (before, stored, after)
        assert receipt.schema["published_at"] == pl.Datetime("us") and shown == stored.astimezone(UTC).replace(tzinfo=None)

    def test_into_a_plain_column_it_is_the_utc_clock_time(self, session: Any) -> None:
        before, after, shown, receipt = self._stamp("stamped_plain")
        (stored,) = _stored(session, "stamped_plain", "published_at")
        assert stored.tzinfo is None and before.replace(tzinfo=None) <= stored <= after.replace(tzinfo=None)
        assert receipt.schema["published_at"] == pl.Datetime("us") and shown == stored


class TestSqliteHasNoZoneTypes:
    @pytest.mark.parametrize("declared", ["timestamp with time zone", "timestamp without time zone", "timestamp"])
    @pytest.mark.parametrize("zoned", [True, False])
    def test_either_timestamp_into_either_column_is_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declared: str, zoned: bool
    ) -> None:
        database = tmp_path / "zones.db"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute(f"create table moments (id integer, at {declared})")
            connection.commit()
        monkeypatch.setenv(_VARIABLE, f"sqlite:///{database}")
        config = {"connection": _VARIABLE, "table": "moments", "mode": "append"}
        run_tool(WriteTable(), Ports({"rows": _frame(_MOMENT, zoned=zoned)}), config)
        with closing(sqlite3.connect(database)) as connection:
            assert connection.execute("select count(*) from moments").fetchone() == (1,)

    @pytest.mark.parametrize("declared", ["timestamp with time zone", "timestamp"])
    def test_the_stamp_is_the_utc_clock_time_as_before(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declared: str
    ) -> None:
        database = tmp_path / "stamped.db"
        with closing(sqlite3.connect(database)) as connection:
            connection.execute(f"create table stamped (id integer, published_at {declared})")
            connection.commit()
        monkeypatch.setenv(_VARIABLE, f"sqlite:///{database}")
        config = {
            "connection": _VARIABLE,
            "stamp_column": "published_at",
            "tables": [{"port": "rows", "table": "stamped", "mode": "append"}],
        }
        frame = pl.DataFrame({"id": [1]})
        receipt = run_tool(PublishTables(), Ports({"rows": frame}), config)["receipt"]
        with closing(sqlite3.connect(database)) as connection:
            (stored,) = connection.execute("select published_at from stamped").fetchone()
        assert stored == receipt["published_at"][0].isoformat(sep=" "), stored

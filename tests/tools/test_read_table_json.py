"""read_table reads a Postgres json or jsonb column as its JSON text.

The rules pinned here, each with its mirror case:

- A json and a jsonb column arrive as String holding each value's JSON text, whatever shape each row's
  value has. Without this, rows of different shapes stopped the read with an engine error. The digits
  of a number inside are kept as written in the database. Mirror: the table's other columns arrive as
  before (a whole number as Int64, text as String).
- An empty table, and a read narrowed by 'where' or 'columns', give the JSON column as String too.
  Mirror: a column of another type that is null everywhere in a narrow read is typed as before.
- A column left out by 'columns' is not read at all.
- SQLite keeps JSON as text already, so its read is unchanged.
- The text read from a jsonb column goes straight into json_to_rows.

They run where DANTRON_TEST_POSTGRES names a server, except the SQLite one.
"""

import json
from decimal import Decimal
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import Ports, run_tool
from dantron_etl.tools.read_table import ReadTable

_VARIABLE = "READ_TABLE_JSON_DSN"
_SCHEMA = "read_table_json"


def _read(**config: Any) -> pl.DataFrame:
    settings = {"connection": _VARIABLE, "schema": _SCHEMA, **config}
    return run_tool(ReadTable(), Ports({}), settings)["rows"]


@pytest.fixture
def documents(postgres_scratch: Any, postgres_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    session = postgres_scratch(_SCHEMA)
    for table in ("orders", "no_orders"):
        session.execute(f"drop table if exists {_SCHEMA}.{table}")
        session.execute(f"create table {_SCHEMA}.{table} (id integer, info jsonb, extra json, note text)")
    session.execute(
        f"insert into {_SCHEMA}.orders values "
        """(7, '{"items": {"0": {"sku": "P1", "amount": 10.50}}}', '[1, 2]', 'a'), """
        """(8, '{"items": []}', '{"b": {"c": true}}', null), """
        """(9, null, null, 'c')"""
    )
    monkeypatch.setenv(_VARIABLE, postgres_dsn)
    return session


class TestJsonColumnsOnPostgres:
    def test_each_value_arrives_as_its_json_text_whatever_its_shape(self, documents: Any) -> None:
        frame = _read(table="orders").sort("id")
        assert frame.schema == {"id": pl.Int64, "info": pl.String, "extra": pl.String, "note": pl.String}
        info, extra = frame["info"].to_list(), frame["extra"].to_list()
        assert json.loads(info[0]) == {"items": {"0": {"sku": "P1", "amount": 10.5}}}
        assert '"amount": 10.50' in info[0]
        assert json.loads(info[1]) == {"items": []}
        assert info[2] is None
        assert extra[:2] == ["[1, 2]", '{"b": {"c": true}}']
        assert frame["note"].to_list() == ["a", None, "c"]

    def test_an_empty_table_gives_the_json_columns_as_text(self, documents: Any) -> None:
        frame = _read(table="no_orders")
        assert frame.schema == {"id": pl.Int64, "info": pl.String, "extra": pl.String, "note": pl.String}

    def test_a_narrow_read_gives_them_as_text_too(self, documents: Any) -> None:
        frame = _read(table="orders", where="[id] = 9")
        assert frame.schema == {"id": pl.Int64, "info": pl.String, "extra": pl.String, "note": pl.String}
        assert frame.rows() == [(9, None, None, "c")]

    def test_columns_picks_them_like_any_other(self, documents: Any) -> None:
        frame = _read(table="orders", columns=["id", "info"]).sort("id")
        assert frame.columns == ["id", "info"]
        assert frame["info"].dtype == pl.String
        assert _read(table="orders", columns=["id", "note"]).columns == ["id", "note"]


def test_sqlite_json_is_read_as_before(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "documents.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("create table orders (id integer, info json)")
        connection.execute("""insert into orders values (7, '{"items": [1]}'), (8, '{"other": 1}')""")
        connection.commit()
    monkeypatch.setenv(_VARIABLE, f"sqlite:///{path}")
    frame = run_tool(ReadTable(), Ports({}), {"connection": _VARIABLE, "table": "orders"})["rows"]
    assert frame.schema == {"id": pl.Int64, "info": pl.String}
    assert frame["info"].to_list() == ['{"items": [1]}', '{"other": 1}']


def test_a_jsonb_list_read_from_postgres_becomes_rows(documents: Any) -> None:
    """The read's text goes straight into json_to_rows: an object keyed "0" is read by key_column."""
    from dantron_etl.tools.json_to_rows import JsonToRows

    frame = _read(table="orders", columns=["id", "info"]).sort("id")
    config = {"column": "info", "keep": ["id"], "records_at": "items", "key_column": "item_key"}
    out = run_tool(JsonToRows(), Ports({"rows": frame}), config)
    assert out["rows"].rows() == [(7, "0", "P1", Decimal("10.50"))]
    assert out["no_items"]["id"].to_list() == [8, 9]

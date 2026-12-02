"""read_table with require_read_only: the step stops unless the connection cannot write. It checks only.

The rules pinned here, each with its mirror:

- Off (the default), nothing is asked and any connection reads as before. On, the check runs right
  after connecting, before the table is looked at: a table that is not there is still refused as
  read-only first, and zero rows and rows are refused alike.
- Postgres: SHOW transaction_read_only is the only statement sent before the refusal; 'on' passes,
  'off' or anything else is refused, naming the database (never the login) and what to do. A login
  whose default is read-only passes on the test server; the server's own read-write login is refused.
- SQLite: a file: address with mode=ro or immutable=1 passes; sqlite:///, mode=rw, no mode, and
  mode=memory with immutable=1 (which SQLite opens for writing) are refused, saying to write
  file:<path>?mode=ro.
- A preview runs the check too, and saves the refusal in the run's record.
"""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse

import pytest

from dantron_etl import db
from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools import read_table
from dantron_etl.tools.read_table import ReadTable
from dantron_etl.viewer.project import load_project
from dantron_etl.viewer.runs import execute

VARIABLE = "READ_ONLY_TEST_CONNECTION"
PASSWORD = "Zq9ro-pw@/Qx"


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "store.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("create table entries (region text, amount real)")
        connection.execute("insert into entries values ('North', 1234.56), ('South', 10.0)")
        connection.execute("create table blank (region text, amount real)")
        connection.commit()
    return path


def read(monkeypatch: pytest.MonkeyPatch, address: str, table: str = "entries", **config: Any) -> Any:
    monkeypatch.setenv(VARIABLE, address)
    return run_tool(ReadTable(), Ports({}), {"connection": VARIABLE, "table": table, **config})["rows"]


def refused(monkeypatch: pytest.MonkeyPatch, address: str, table: str = "entries") -> str:
    with pytest.raises(ConfigError) as caught:
        read(monkeypatch, address, table, require_read_only=True)
    return str(caught.value)


class TestSqlite:
    @pytest.mark.parametrize("table", ["entries", "blank"])
    def test_a_file_opened_read_only_reads_rows_or_none(self, store: Path, monkeypatch: pytest.MonkeyPatch, table: str) -> None:
        for address in (f"file:{store.as_posix()}?mode=ro", f"file:{store.as_posix()}?immutable=1"):
            rows = read(monkeypatch, address, table, require_read_only=True)
            assert rows.height == (2 if table == "entries" else 0)

    @pytest.mark.parametrize("table", ["entries", "blank", "not_there"])
    @pytest.mark.parametrize("how", ["sqlite:///{path}", "file:{path}", "file:{path}?mode=rw"])
    def test_a_file_opened_for_writing_is_refused_whatever_the_table_holds(
        self, store: Path, monkeypatch: pytest.MonkeyPatch, how: str, table: str
    ) -> None:
        message = refused(monkeypatch, how.format(path=store), table)
        assert "require_read_only" in message and "file:<path>?mode=ro" in message
        assert "not found" not in message

    @pytest.mark.parametrize("table", ["entries", "not_there"])
    def test_off_any_address_reads_as_before(self, store: Path, monkeypatch: pytest.MonkeyPatch, table: str) -> None:
        if table == "entries":
            assert read(monkeypatch, f"sqlite:///{store}").height == 2
            assert read(monkeypatch, f"sqlite:///{store}", require_read_only=False).height == 2
        else:
            with pytest.raises(ConfigError, match="not found"):
                read(monkeypatch, f"sqlite:///{store}", table)

    def test_read_only_and_a_table_not_there_is_refused_as_not_there(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        with pytest.raises(ConfigError, match="not found"):
            read(monkeypatch, f"file:{store.as_posix()}?mode=ro", "not_there", require_read_only=True)

    @pytest.mark.parametrize(
        ("address", "read_only"),
        [
            ("file:x.db?mode=ro", True),
            ("FILE:x.db?mode=ro", True),
            ("file:x.db?immutable=1", True),
            ("file:x.db?mode=ro&cache=shared", True),
            ("file:x.db?mode=rw&mode=ro", False),
            ("file:x.db?mode=memory&immutable=1", False),
            ("file:x.db?immutable=0&immutable=1", False),
            ("file:x.db?immutable=true", False),
            ("file:x.db?MODE=ro", False),
            ("file:x.db?mode=RO", False),
            ("file:x.db", False),
            ("sqlite:///x.db?mode=ro", False),
        ],
    )
    def test_which_addresses_open_read_only(self, address: str, read_only: bool) -> None:
        assert db.sqlite_opened_read_only(address) is read_only


class _Cursor:
    def __init__(self, said: Any, sent: list[str]) -> None:
        self.said, self.sent = said, sent

    def execute(self, statement: str, *_: Any) -> None:
        self.sent.append(statement)
        if statement != "SHOW transaction_read_only":
            raise RuntimeError("only the check may be sent")

    def fetchone(self) -> Any:
        return None if self.said is None else (self.said,)

    def close(self) -> None:
        return None


class _Connection:
    def __init__(self, said: Any) -> None:
        self.said, self.sent = said, []

    def cursor(self) -> _Cursor:
        return _Cursor(self.said, self.sent)


class TestThePostgresDecision:
    """The decision, against a stand-in connection: no server needed."""

    @pytest.mark.parametrize(("said", "passes"), [("on", True), ("ON", True), ("off", False), ("", False), (None, False), ("maybe", False)])
    def test_only_on_passes_and_only_the_check_is_sent(self, said: Any, passes: bool) -> None:
        connection = _Connection(said)
        address = "postgresql://reader@db.example.internal/sales"
        if passes:
            db.require_read_only_session(connection, address, "database 'sales'", "read_table")
        else:
            with pytest.raises(ConfigError) as caught:
                db.require_read_only_session(connection, address, "database 'sales'", "read_table")
            message = str(caught.value)
            assert "can write" in message and "database 'sales'" in message
            assert "default_transaction_read_only = on" in message and "replica" in message
            assert ("transaction_read_only is off" in message) is (said == "off")
        assert connection.sent == ["SHOW transaction_read_only"]

    @contextmanager
    def _opened(self, connection: _Connection) -> Iterator[_Connection]:
        yield connection

    @pytest.mark.parametrize("setting", ["string", "parts"])
    def test_read_table_asks_before_anything_else_and_names_no_login(
        self, monkeypatch: pytest.MonkeyPatch, setting: str
    ) -> None:
        connection = _Connection("off")
        monkeypatch.setattr(read_table, "open_connection", lambda _uri: self._opened(connection))
        monkeypatch.setenv("RO_HOST", "db.example.internal")
        monkeypatch.setenv("RO_USER", "Zq9userQx")
        monkeypatch.setenv("RO_PASS", PASSWORD)
        monkeypatch.setenv(VARIABLE, f"postgresql://Zq9userQx:{PASSWORD.replace('@', '%40').replace('/', '%2F')}@db.example.internal/sales")
        parts = {"host_from": "RO_HOST", "database": "sales", "user_from": "RO_USER", "password_from": "RO_PASS"}
        config = {"connection": VARIABLE if setting == "string" else parts, "table": "entries", "require_read_only": True}
        with pytest.raises(ConfigError) as caught:
            run_tool(ReadTable(), Ports({}), config)
        message = str(caught.value)
        assert connection.sent == ["SHOW transaction_read_only"]
        assert "db.example.internal" in message and "'sales'" in message
        assert "Zq9userQx" not in message and "Zq9ro" not in message

    def test_off_the_question_is_never_asked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        connection = _Connection("off")
        monkeypatch.setattr(read_table, "open_connection", lambda _uri: self._opened(connection))
        monkeypatch.setenv(VARIABLE, "postgresql://reader@db.example.internal/sales")
        with pytest.raises(ConfigError):
            run_tool(ReadTable(), Ports({}), {"connection": VARIABLE, "table": "entries"})
        assert "SHOW transaction_read_only" not in connection.sent


class TestInAPreview:
    def _project(self, root: Path) -> Any:
        (root / "pipelines").mkdir(parents=True)
        (root / "pipelines" / "reads.yaml").write_text(
            "name: Reads\n"
            "steps:\n"
            "  - id: read\n"
            "    tool: read_table\n"
            f"    config: {{connection: {VARIABLE}, table: entries, require_read_only: true}}\n"
            "  - id: save\n"
            "    tool: write_csv\n"
            "    inputs: {rows: read.rows}\n"
            "    config: {path: out.csv, overwrite: true}\n",
            encoding="utf8",
        )
        project = load_project(root)
        return execute(project, project.pipelines["reads"], "preview")

    def test_a_preview_runs_the_check_and_records_the_refusal(self, tmp_path: Path, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(VARIABLE, f"sqlite:///{store}")
        record = self._project(tmp_path / "project")
        assert record.outcome == "failed" and "require_read_only" in (record.message or "")

    def test_a_preview_on_a_read_only_file_finishes(self, tmp_path: Path, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(VARIABLE, f"file:{store.as_posix()}?mode=ro")
        record = self._project(tmp_path / "project")
        assert record.outcome == "finished", record.message


READ_ONLY_ROLE = "etl_read_only_reader"


class TestOnPostgres:
    """Against the test server. Runs where DANTRON_TEST_POSTGRES names one."""

    @pytest.fixture
    def server(self, postgres_dsn: str, postgres_scratch: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
        session = postgres_scratch("read_table_read_only")
        session.execute("drop table if exists read_table_read_only.entries, read_table_read_only.blank")
        session.execute("create table read_table_read_only.entries (region text, amount numeric(12,2))")
        session.execute("insert into read_table_read_only.entries values ('North', 1234.56)")
        session.execute("create table read_table_read_only.blank (region text, amount numeric(12,2))")
        _drop_role(session)
        session.execute(f"create role {READ_ONLY_ROLE} login password '{PASSWORD}'")
        session.execute(f"alter role {READ_ONLY_ROLE} set default_transaction_read_only = on")
        session.execute(f"grant usage on schema read_table_read_only to {READ_ONLY_ROLE}")
        session.execute(f"grant select on all tables in schema read_table_read_only to {READ_ONLY_ROLE}")
        address = urlparse(postgres_dsn)
        monkeypatch.setenv("RO_PG_HOST", address.hostname or "localhost")
        monkeypatch.setenv("RO_PG_USER", READ_ONLY_ROLE)
        monkeypatch.setenv("RO_PG_PASS", PASSWORD)
        monkeypatch.setenv(VARIABLE, postgres_dsn)
        parts: dict[str, Any] = {
            "host_from": "RO_PG_HOST",
            "database": address.path.lstrip("/"),
            "user_from": "RO_PG_USER",
            "password_from": "RO_PG_PASS",
        }
        if address.port:
            parts["port"] = address.port
        yield parts
        _drop_role(session)

    def _read(self, connection: Any, table: str, **config: Any) -> Any:
        settings = {"connection": connection, "schema": "read_table_read_only", "table": table, **config}
        return run_tool(ReadTable(), Ports({}), settings)["rows"]

    @pytest.mark.parametrize(("table", "height"), [("entries", 1), ("blank", 0)])
    def test_a_login_whose_default_is_read_only_reads(self, server: dict[str, Any], table: str, height: int) -> None:
        assert self._read(server, table, require_read_only=True).height == height

    @pytest.mark.parametrize("table", ["entries", "blank", "not_there"])
    def test_a_login_that_can_write_is_refused_whatever_the_table_holds(self, server: dict[str, Any], table: str) -> None:
        with pytest.raises(ConfigError) as caught:
            self._read(VARIABLE, table, require_read_only=True)
        message = str(caught.value)
        assert "transaction_read_only is off" in message and "ALTER ROLE" in message
        assert "not found" not in message
        assert ":etl_test@" not in message

    def test_off_a_login_that_can_write_reads_as_before(self, server: dict[str, Any]) -> None:
        assert self._read(VARIABLE, "entries").height == 1


def _drop_role(session: Any) -> None:
    if session.execute("select 1 from pg_roles where rolname = %s", (READ_ONLY_ROLE,)).fetchone():
        session.execute(f"drop owned by {READ_ONLY_ROLE}")
        session.execute(f"drop role {READ_ONLY_ROLE}")

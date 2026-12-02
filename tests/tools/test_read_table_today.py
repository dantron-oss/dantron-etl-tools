"""today() in read_table's 'where': the run's date, worked out here and sent to the database as a value.

The rules pinned here, each with its mirror case:

- A value worked out from today() alone, such as add_days(today(), -120), is worked out by this library
  with the run's date and sent as a bound value, like a date written out. The database's own clock
  (CURRENT_DATE) is never asked. today() alone and inside a function, on Postgres and on SQLite.
- The database keeps exactly the rows the same condition keeps in memory with the run's date, and a
  run on another date keeps other rows.
- The date is the run's: --as-of when given, otherwise today in the project's time zone.
- A flow whose read_table 'where' calls today() is a dated flow like any other: it is refused without
  a date, before any step runs, and its read is fingerprinted with the date.
- A value worked out from today() that is a float, or no value, is refused naming it. A value that
  reads a column is still refused as a function, and so is run_started(), which is not the run's date.

SQLite runs everywhere. The Postgres tests run where DANTRON_TEST_POSTGRES names a server.
"""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import yaml

from dantron_etl import RunError, load_pipeline, run_pipeline
from dantron_etl.authoring import Ports, compile_predicate_for, run_tool
from dantron_etl.expr import ExpressionError, run_date, sql_condition
from dantron_etl.tools.read_table import ReadTable
from dantron_etl.viewer.project import load_project
from dantron_etl.viewer.runs import RUN_FILE, execute

_VARIABLE = "ETL_TEST_TODAY_CONNECTION"
DAY = date(2026, 12, 2)

# key, loaded_year, loaded_on (text, as written by a source system)
_ROWS = [(1, 2024, "2026-11-30"), (2, 2025, "2026-12-01"), (3, 2026, "2026-12-02"), (4, None, None)]


def _seed(database: Path) -> None:
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("create table loads (key integer, loaded_year integer, loaded_on text)")
        connection.executemany("insert into loads values (?, ?, ?)", _ROWS)
        connection.commit()


@pytest.fixture
def connection(tmp_path: Path, seeded_sqlite: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    path = seeded_sqlite(tmp_path / "loads.db", _seed)
    monkeypatch.setenv(_VARIABLE, f"sqlite:///{path}")
    return _VARIABLE


def _flow(where: str) -> dict[str, Any]:
    return {
        "name": "recent",
        "steps": [
            {"id": "read", "tool": "read_table", "config": {"connection": _VARIABLE, "table": "loads", "where": where}},
            {"id": "check", "tool": "assert_rows", "config": {"predicate": "[key] > 0"}, "inputs": {"rows": "read.rows"}},
        ],
    }


def _kept(where: str, day: date) -> list[int]:
    trace = run_pipeline(load_pipeline(_flow(where), as_of=day))
    return sorted(trace.frame("read.rows")["key"].to_list())


def _kept_in_memory(where: str, day: date) -> list[int]:
    everything = run_tool(ReadTable(), Ports({}), {"connection": _VARIABLE, "table": "loads"})["rows"]
    with run_date(day):
        return sorted(everything.filter(compile_predicate_for(everything, where, "where"))["key"].to_list())


class TestTheValueSent:
    @pytest.mark.parametrize("dialect", ["postgres", "sqlite"])
    @pytest.mark.parametrize(
        ("where", "sent"),
        [
            ("[on] >= today()", DAY),
            ("[on] >= add_days(today(), -120)", date(2026, 8, 4)),
            ("[on] > month_start(add_months(today(), -1))", date(2026, 11, 1)),
            ("[year] >= year(today()) - 1", 2025),
            ("[label] = format_date(today(), '%Y-%m')", "2026-12"),
        ],
    )
    def test_a_value_from_the_run_date_is_bound_and_the_database_clock_never_asked(
        self, dialect: str, where: str, sent: Any
    ) -> None:
        schema = {"on": pl.Date(), "year": pl.Int64(), "label": pl.String()}
        with run_date(DAY):
            condition = sql_condition(where, dialect, schema)

        assert condition.parameters == (sent,)
        assert "current" not in condition.sql.lower() and "now" not in condition.sql.lower()
        assert condition.sql.count("%s" if dialect == "postgres" else "?") == 1

    def test_another_date_sends_another_value(self) -> None:
        with run_date(date(2026, 1, 15)):
            condition = sql_condition("[on] >= add_days(today(), -120)", "postgres", {"on": pl.Date()})

        assert condition.parameters == (date(2025, 9, 17),)

    @pytest.mark.parametrize(
        ("where", "said"),
        [
            ("[f] > year(today()) / 2", "a float"),
            ("[on] >= add_days([on], -1)", "uses the function add_days()"),
            ("[on] >= add_days(run_started(), -1)", "uses the function add_days()"),
            ("[on] >= run_started()", "uses the function run_started()"),
            ("[label] = concat(format_date(today(), '%Y'), format_date(run_started(), '%H'))", "uses the function concat()"),
            ("[label] = nullif(format_date(today(), '%Y'), '2026')", "gives no value"),
            ("[label] < format_date(today(), '%Y')", "puts text in order"),
        ],
    )
    def test_what_cannot_be_sent_is_refused_naming_it(self, where: str, said: str) -> None:
        schema = {"on": pl.Date(), "f": pl.Float64(), "label": pl.String()}
        with run_date(DAY), pytest.raises(ExpressionError) as raised:
            sql_condition(where, "postgres", schema)

        assert said in str(raised.value) and "filter step after the read" in str(raised.value)


class TestOnSQLite:
    @pytest.mark.parametrize(
        "where",
        [
            "[loaded_year] >= year(today()) - 1",
            "[loaded_year] = year(today())",
            "[loaded_on] = format_date(add_days(today(), -1), '%Y-%m-%d')",
            "[loaded_on] in ('2026-11-30') or [loaded_year] = year(today())",
        ],
    )
    def test_the_database_keeps_exactly_the_rows_kept_in_memory(self, connection: str, where: str) -> None:
        kept = _kept(where, DAY)

        assert kept == _kept_in_memory(where, DAY)
        assert 0 < len(kept) < len(_ROWS), f"`{where}` must keep some rows and leave out others to measure anything"

    def test_another_date_keeps_other_rows(self, connection: str) -> None:
        where = "[loaded_on] = format_date(add_days(today(), -1), '%Y-%m-%d')"

        assert _kept(where, DAY) == [2]
        assert _kept(where, date(2026, 12, 1)) == [1]

    def test_a_read_calling_today_is_refused_without_a_date_before_any_step(self, connection: str) -> None:
        with pytest.raises(RunError) as raised:
            run_pipeline(load_pipeline(_flow("[loaded_year] = year(today())")))

        assert "step 'read' calls today()" in str(raised.value)

    def test_the_mirror_a_read_with_a_date_runs(self, connection: str) -> None:
        assert _kept("[loaded_year] = year(today())", DAY) == [3]

    def test_the_read_is_fingerprinted_with_the_date(self) -> None:
        one = load_pipeline(_flow("[loaded_year] = year(today())"), as_of=DAY)
        other = load_pipeline(_flow("[loaded_year] = year(today())"), as_of=date(2027, 1, 1))
        plain = load_pipeline(_flow("[loaded_year] = 2026"), as_of=DAY)

        assert one.today_steps() == ("read",) and plain.today_steps() == ()
        assert one.fingerprint("read") != other.fingerprint("read")
        assert plain.fingerprint("read") == load_pipeline(_flow("[loaded_year] = 2026"), as_of=date(2027, 1, 1)).fingerprint("read")


def _project(root: Path, settings: str) -> Path:
    (root / "pipelines").mkdir(parents=True, exist_ok=True)
    (root / "etl-project.yaml").write_text(settings, encoding="utf8")
    document = _flow("[loaded_on] = format_date(add_days(today(), -1), '%Y-%m-%d')")
    (root / "pipelines" / "recent.yaml").write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf8")
    return root


class TestTheRunsDate:
    def test_as_of_gives_the_date(self, tmp_path: Path, connection: str) -> None:
        project = load_project(_project(tmp_path / "p", "time_zone: UTC\n"))

        record = execute(project, project.pipelines["recent"], "preview", as_of=date(2026, 12, 1))

        assert record.outcome == "finished", record.message
        saved = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        assert saved["as_of"] == {"date": "2026-12-01", "time_zone": None, "given": True}
        assert record.steps_ran == 2

    def test_the_mirror_without_it_today_in_the_project_zone(self, tmp_path: Path, connection: str) -> None:
        project = load_project(_project(tmp_path / "p", "time_zone: UTC\n"))

        record = execute(project, project.pipelines["recent"], "preview")

        saved = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        assert saved["as_of"]["date"] == datetime.now(timezone.utc).date().isoformat()
        assert saved["as_of"]["time_zone"] == "UTC"

    def test_with_neither_it_is_refused_naming_the_read(self, tmp_path: Path, connection: str) -> None:
        project = load_project(_project(tmp_path / "p", ""))

        record = execute(project, project.pipelines["recent"], "preview")

        assert record.outcome == "refused"
        assert "step 'read' calls today()" in (record.message or "") and "--as-of" in (record.message or "")


# ---------------------------------------------------------------------------
# Postgres
# ---------------------------------------------------------------------------

_SCHEMA = "read_table_today"


@pytest.fixture
def postgres(postgres_scratch: Callable[[str], Any], postgres_dsn: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    session = postgres_scratch(_SCHEMA)
    session.execute(f"drop table if exists {_SCHEMA}.loads")
    session.execute(f"create table {_SCHEMA}.loads (key integer, loaded_at date, stamped timestamp)")
    rows = [
        (1, DAY - timedelta(days=200), datetime(2026, 5, 1, 9)),
        (2, DAY - timedelta(days=120), datetime(2026, 8, 4, 0)),
        (3, DAY - timedelta(days=119), datetime(2026, 8, 4, 12)),
        (4, DAY, datetime(2026, 12, 2, 8)),
        (5, None, None),
    ]
    with session.cursor() as cursor:
        cursor.executemany(f"insert into {_SCHEMA}.loads values (%s, %s, %s)", rows)
    monkeypatch.setenv(_VARIABLE, postgres_dsn)
    return session


def _postgres_flow(where: str) -> dict[str, Any]:
    document = _flow(where)
    document["steps"][0]["config"]["schema"] = _SCHEMA
    return document


@pytest.mark.parametrize(
    "where",
    [
        "[loaded_at] >= today()",
        "[loaded_at] >= add_days(today(), -120)",
        "[loaded_at] < add_days(today(), -120)",
        "[stamped] >= add_days(today(), -120)",
        "[loaded_at] in (date'2026-05-16') or [loaded_at] = today()",
    ],
)
def test_postgres_keeps_exactly_the_rows_kept_in_memory(postgres: Any, where: str) -> None:
    trace = run_pipeline(load_pipeline(_postgres_flow(where), as_of=DAY))
    kept = sorted(trace.frame("read.rows")["key"].to_list())
    everything = run_tool(ReadTable(), Ports({}), {"connection": _VARIABLE, "schema": _SCHEMA, "table": "loads"})["rows"]
    with run_date(DAY):
        expected = sorted(everything.filter(compile_predicate_for(everything, where, "where"))["key"].to_list())

    assert kept == expected
    assert 0 < len(kept) < everything.height, f"`{where}` must keep some rows and leave out others to measure anything"


def test_postgres_on_another_date_keeps_other_rows(postgres: Any) -> None:
    where = "[loaded_at] >= add_days(today(), -120)"

    def kept(day: date) -> list[int]:
        return sorted(run_pipeline(load_pipeline(_postgres_flow(where), as_of=day)).frame("read.rows")["key"].to_list())

    assert kept(DAY) == [2, 3, 4]
    assert kept(DAY + timedelta(days=1)) == [3, 4]

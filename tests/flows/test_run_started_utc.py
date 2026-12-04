"""run_started_utc(): the moment the run started as an instant in UTC, whatever zone the computer is in.

The rules pinned here, each with its mirror case:

- It gives a Datetime in UTC, to the whole second, the same on every row. It takes no argument. It is
  the run's moment converted with the offset the clock had when it was read: -07:00, +05:30 and UTC
  each give the right instant. run_started() still gives the same moment's local wall time.
- The clock is read as an instant and only then shown in local time. In the hour a local clock repeats
  in autumn, two readings with one wall time give two instants an hour apart, and a run keeps the right
  one. Two such moments fingerprint differently; the same moment twice fingerprints the same.
- On a computer at UTC-7, a freshness check of from_epoch() instants against run_started_utc() keeps
  exactly the rows a computer on UTC keeps.
- Two steps of one run see one instant; two runs see two. --as-of does not move it. The trace holds it
  next to run_started, also after pickling and in a failed run.
- While a file is only checked it gives a stand-in instant; a step run on its own reads the clock.
- A moment with no UTC offset cannot give it: loading such a moment into a flow that calls it is
  refused naming the step, a run of such a pipeline is refused before any step writes, and an
  expression compiled under it is refused by name. The mirror: run_started() alone is still given a
  moment with no offset.
- calls_run_started() covers both clock functions; calls_run_started_utc() only this one.
- read_table's where refuses it, as it does run_started(), also mixed with today().
- A chain's pipelines and derived values share the one instant; the chain's run and each pipeline's run
  record it; a derived value from it is set when the run starts, so the digest does not move with it.
  run_member refuses a moment with no offset for a pipeline calling it.
- The saved run records it, reads it back and the page shows it when a step calls it (not otherwise).
  A run, a chain's run and a trace saved before it was recorded still load, with no instant.
"""

import dataclasses
import json
import os
import pickle
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import yaml

from dantron_etl import PipelineError, RunError, load_pipeline, run_pipeline
from dantron_etl import runner
from dantron_etl.authoring import Ports, run_tool
from dantron_etl.chains import ChainError, chain_runs, load_chain, plan, run_chain, run_member, running
from dantron_etl.expr import ExpressionError, calls_run_started, calls_run_started_utc, compile_expr, moment_now, run_moment
from dantron_etl.expr import sql_condition, today as clock
from dantron_etl.preview import PAGE_NAME
from dantron_etl.tools.formula import Formula
from dantron_etl.trace import _rebuilt_trace
from dantron_etl.viewer.project import load_project
from dantron_etl.viewer.runs import RUN_FILE, execute, last_runs, save_run

UTC = timezone.utc
WEST = timezone(timedelta(hours=-7))
EAST = timezone(timedelta(hours=5, minutes=30))
#: 13:36:46 on a computer at UTC-7: 20:36:46 in UTC.
MOMENT = datetime(2026, 12, 2, 13, 36, 46, tzinfo=WEST)
INSTANT = datetime(2026, 12, 2, 20, 36, 46, tzinfo=UTC)
LATER = datetime(2026, 12, 2, 13, 37, 2, tzinfo=WEST)
NAIVE = datetime(2026, 12, 2, 13, 36, 46)
#: The first Sunday of November 2026 in a zone with US rules: 01:30 happens at 08:30 and at 09:30 UTC.
REPEATED_ZONE = "PST8PDT,M3.2.0,M11.1.0"
FIRST_PASS = datetime(2026, 11, 1, 8, 30, tzinfo=UTC)
SECOND_PASS = datetime(2026, 11, 1, 9, 30, tzinfo=UTC)
STAMP = "format_date(run_started_utc(), '%Y%m%d_%H%M%S')"


def _document(source: Path | str) -> dict[str, Any]:
    """Read two rows, mark the instant in one step and again in the next, and check the two agree."""
    return {
        "name": "stamped",
        "steps": [
            {"id": "read", "tool": "read_csv", "config": {"path": str(source)}},
            {"id": "first", "tool": "formula", "config": {"columns": [{"name": "first", "value": "run_started_utc()"}]}, "inputs": {"rows": "read.rows"}},
            {
                "id": "second",
                "tool": "formula",
                "config": {
                    "columns": [
                        {"name": "second", "value": "run_started_utc()"},
                        {"name": "local", "value": "run_started()"},
                        {"name": "stamp", "value": STAMP},
                    ]
                },
                "inputs": {"rows": "first.rows"},
            },
            {"id": "check", "tool": "assert_rows", "config": {"predicate": "[first] = [second]"}, "inputs": {"rows": "second.rows"}},
        ],
    }


def _local_only(source: Path | str) -> dict[str, Any]:
    """The same read, marked with run_started() alone."""
    return {
        "name": "local",
        "steps": [
            {"id": "read", "tool": "read_csv", "config": {"path": str(source)}},
            {"id": "mark", "tool": "formula", "config": {"columns": [{"name": "at", "value": "run_started()"}]}, "inputs": {"rows": "read.rows"}},
            {"id": "check", "tool": "assert_rows", "config": {"predicate": "[id] > 0"}, "inputs": {"rows": "mark.rows"}},
        ],
    }


def _plain(source: Path | str) -> dict[str, Any]:
    """The same read with a check that calls no clock."""
    return {
        "name": "plain",
        "steps": [
            {"id": "read", "tool": "read_csv", "config": {"path": str(source)}},
            {"id": "check", "tool": "assert_rows", "config": {"predicate": "[id] > 0"}, "inputs": {"rows": "read.rows"}},
        ],
    }


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "rows.csv"
    path.write_bytes(b"id\n1\n2\n")
    return path


def _clock(monkeypatch: pytest.MonkeyPatch, *moments: datetime) -> None:
    """Make the runner's clock give these moments, one per run, the last again and again."""
    waiting = list(moments)

    def read() -> datetime:
        return waiting.pop(0) if len(waiting) > 1 else waiting[0]

    monkeypatch.setattr(runner, "moment_now", read)


def _reading(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    """Make the one place the clock is read give ``instant``; the computer's zone does the rest."""
    monkeypatch.setattr(clock, "_read_clock", lambda: instant)


@pytest.fixture
def in_zone() -> Iterator[Callable[[str], None]]:
    """Set the process's time zone, as the computer's own, and put it back afterwards."""
    if not hasattr(time, "tzset"):
        pytest.skip("only a POSIX system can change the process's time zone while it runs")
    before = os.environ.get("TZ")

    def set_zone(zone: str) -> None:
        os.environ["TZ"] = zone
        time.tzset()

    yield set_zone
    if before is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = before
    time.tzset()


class TestTheFunction:
    def test_it_gives_the_moment_in_utc_on_every_row(self) -> None:
        frame = pl.DataFrame({"x": [1, 2, 3]})
        with run_moment(MOMENT):
            value = frame.select(
                compile_expr("run_started_utc()").alias("utc"), compile_expr("run_started()").alias("local"), pl.col("x")
            )

        assert value.schema["utc"] == pl.Datetime("us", "UTC")
        assert value["utc"].to_list() == [INSTANT] * 3
        assert value["local"].to_list() == [NAIVE] * 3

    @pytest.mark.parametrize(
        ("moment", "instant"),
        [
            (datetime(2026, 12, 2, 13, 36, 46, tzinfo=WEST), datetime(2026, 12, 2, 20, 36, 46, tzinfo=UTC)),
            (datetime(2026, 12, 2, 13, 36, 46, tzinfo=EAST), datetime(2026, 12, 2, 8, 6, 46, tzinfo=UTC)),
            (datetime(2026, 12, 2, 13, 36, 46, tzinfo=UTC), datetime(2026, 12, 2, 13, 36, 46, tzinfo=UTC)),
        ],
    )
    def test_it_is_the_moment_converted_with_its_own_offset(self, moment: datetime, instant: datetime) -> None:
        with run_moment(moment):
            given = pl.select(compile_expr("run_started_utc()").alias("u"), compile_expr("run_started()").alias("l"))

        assert given["u"].item() == instant
        assert given["l"].item() == NAIVE

    def test_it_takes_no_argument(self) -> None:
        with pytest.raises(ExpressionError) as raised:
            compile_expr("run_started_utc(1)")

        assert "run_started_utc() takes exactly 0 arguments" in str(raised.value)

    def test_format_date_writes_it_in_utc(self) -> None:
        with run_moment(MOMENT):
            written = pl.select(compile_expr(STAMP).alias("s"))["s"].item()

        assert written == "20261202_203646"

    @pytest.mark.parametrize(
        ("text", "either", "utc"),
        [
            ("run_started_utc()", True, True),
            (STAMP, True, True),
            ("run_started()", True, False),
            ("'run_started_utc()' = [x]", False, False),
            ("[run_started_utc] = 1", False, False),
        ],
    )
    def test_a_call_is_told_from_the_word(self, text: str, either: bool, utc: bool) -> None:
        assert calls_run_started(text) is either
        assert calls_run_started_utc(text) is utc

    def test_while_a_file_is_only_checked_it_gives_a_stand_in_of_the_right_type(self) -> None:
        given = pl.select(compile_expr("run_started_utc()").alias("u"))

        assert given.schema["u"] == pl.Datetime("us", "UTC")
        assert given["u"].item() == datetime(2000, 1, 1, tzinfo=UTC)

    def test_a_run_moment_with_no_offset_is_refused_by_name(self) -> None:
        with run_moment(NAIVE), pytest.raises(ExpressionError) as raised:
            compile_expr("run_started_utc()")

        said = str(raised.value)
        assert "run_started_utc()" in said and "2026-12-02T13:36:46 with no UTC offset" in said
        assert "datetime.now().astimezone()" in said

    def test_the_mirror_run_started_takes_a_moment_with_no_offset(self) -> None:
        with run_moment(NAIVE):
            assert pl.select(compile_expr("run_started()").alias("l"))["l"].item() == NAIVE


class TestOutsideARun:
    def test_a_step_run_on_its_own_reads_the_clock_and_never_the_stand_in(self) -> None:
        before = datetime.now(UTC).replace(microsecond=0)
        result = run_tool(Formula(), Ports({"rows": pl.DataFrame({"x": [1, 2]})}), {"columns": [{"name": "at", "value": "run_started_utc()"}]})
        after = datetime.now(UTC)

        moments = set(result["rows"]["at"].to_list())
        assert len(moments) == 1
        assert before <= moments.pop() <= after

    def test_the_mirror_inside_a_run_it_gives_the_run_instant(self) -> None:
        with run_moment(MOMENT):
            result = run_tool(Formula(), Ports({"rows": pl.DataFrame({"x": [1]})}), {"columns": [{"name": "at", "value": "run_started_utc()"}]})

        assert result["rows"]["at"].to_list() == [INSTANT]


class TestTheClock:
    def test_the_clock_is_read_with_the_computers_offset_to_the_whole_second(
        self, in_zone: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        in_zone("MST7")
        _reading(monkeypatch, datetime(2026, 12, 3, 12, 0, 0, 600000, tzinfo=UTC))

        moment = moment_now()

        assert moment == datetime(2026, 12, 3, 5, 0, 0, tzinfo=timezone(timedelta(hours=-7)))
        assert moment.utcoffset() == timedelta(hours=-7) and moment.microsecond == 0
        assert moment.replace(tzinfo=None) == datetime(2026, 12, 3, 5, 0, 0)

    def test_in_the_repeated_autumn_hour_one_wall_time_gives_two_instants(
        self, in_zone: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        in_zone(REPEATED_ZONE)
        _reading(monkeypatch, FIRST_PASS)
        first = moment_now()
        _reading(monkeypatch, SECOND_PASS)
        second = moment_now()

        assert first.replace(tzinfo=None) == second.replace(tzinfo=None) == datetime(2026, 11, 1, 1, 30)
        assert (first.astimezone(UTC), second.astimezone(UTC)) == (FIRST_PASS, SECOND_PASS)

    def test_a_run_in_the_second_pass_of_the_hour_keeps_its_own_instant(
        self, in_zone: Callable[[str], None], monkeypatch: pytest.MonkeyPatch, source: Path
    ) -> None:
        in_zone(REPEATED_ZONE)
        _reading(monkeypatch, SECOND_PASS)

        trace = run_pipeline(load_pipeline(_document(source)))

        assert trace.run_started == datetime(2026, 11, 1, 1, 30)
        assert trace.run_started_utc == SECOND_PASS
        assert set(trace.frame("second.rows")["second"].to_list()) == {SECOND_PASS}
        assert set(trace.frame("second.rows")["local"].to_list()) == {datetime(2026, 11, 1, 1, 30)}

    def test_two_moments_with_one_wall_time_fingerprint_differently(
        self, in_zone: Callable[[str], None], monkeypatch: pytest.MonkeyPatch, source: Path
    ) -> None:
        in_zone(REPEATED_ZONE)
        _reading(monkeypatch, FIRST_PASS)
        one = load_pipeline(_document(source), run_started=moment_now())
        _reading(monkeypatch, SECOND_PASS)
        two = load_pipeline(_document(source), run_started=moment_now())
        again = load_pipeline(_document(source), run_started=moment_now())

        assert one.fingerprint("first") != two.fingerprint("first")
        assert two.fingerprint("first") == again.fingerprint("first")
        assert one.fingerprint("read") == two.fingerprint("read")


class TestFreshness:
    """The newest saved file must be at most three days old: from_epoch() instants against the run's."""

    # 2 days 23 hours old, 3 days 1 hour old, and 3 days 6 hours old at 2026-12-03 12:00 UTC. A cut-off
    # worked out from the local wall time of a computer at UTC-7 would keep the last one too.
    SAVED = [
        int(datetime(2026, 11, 30, 13, 0, tzinfo=UTC).timestamp()),
        int(datetime(2026, 11, 30, 11, 0, tzinfo=UTC).timestamp()),
        int(datetime(2026, 11, 30, 6, 0, tzinfo=UTC).timestamp()),
    ]

    def _kept(self, tmp_path: Path) -> list[int]:
        path = tmp_path / "saved.csv"
        path.write_bytes(b"saved_at\n" + b"".join(f"{one}\n".encode() for one in self.SAVED))
        document = {
            "name": "fresh",
            "steps": [
                {"id": "read", "tool": "read_csv", "config": {"path": str(path)}},
                {
                    "id": "recent",
                    "tool": "filter",
                    "config": {"predicate": "from_epoch([saved_at], 's') >= add_days(run_started_utc(), -3)"},
                    "inputs": {"rows": "read.rows"},
                },
                {"id": "check", "tool": "assert_rows", "config": {"predicate": "[saved_at] > 0"}, "inputs": {"rows": "recent.true"}},
            ],
        }
        return run_pipeline(load_pipeline(document)).frame("recent.true")["saved_at"].to_list()

    @pytest.mark.parametrize("zone", ["MST7", "UTC0"])
    def test_the_rows_kept_do_not_depend_on_the_computers_zone(
        self, zone: str, in_zone: Callable[[str], None], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        in_zone(zone)
        _reading(monkeypatch, datetime(2026, 12, 3, 12, 0, tzinfo=UTC))

        assert self._kept(tmp_path) == self.SAVED[:1]


class TestARun:
    def test_two_steps_see_one_instant_and_the_trace_holds_it(self, source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT)

        trace = run_pipeline(load_pipeline(_document(source)))

        assert trace.run_started == NAIVE
        assert trace.run_started_utc == INSTANT
        assert set(trace.frame("second.rows")["first"].to_list()) == {INSTANT}
        assert set(trace.frame("second.rows")["second"].to_list()) == {INSTANT}
        assert set(trace.frame("second.rows")["stamp"].to_list()) == {"20261202_203646"}

    def test_the_mirror_two_runs_see_two_instants(self, source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT, LATER)
        spec = load_pipeline(_document(source))

        one, two = run_pipeline(spec), run_pipeline(spec)

        assert (one.run_started_utc, two.run_started_utc) == (INSTANT, datetime(2026, 12, 2, 20, 37, 2, tzinfo=UTC))

    def test_the_real_clock_gives_the_local_moment_converted_with_the_real_offset(self, source: Path) -> None:
        trace = run_pipeline(load_pipeline(_document(source)))

        assert trace.run_started_utc is not None and trace.run_started is not None
        assert trace.run_started_utc.utcoffset() == timedelta(0)
        # Converting an instant to local time is never ambiguous, so this holds in every hour.
        assert trace.run_started_utc.astimezone().replace(tzinfo=None) == trace.run_started
        assert abs(datetime.now(UTC) - trace.run_started_utc) < timedelta(minutes=1)

    def test_a_moment_given_when_loading_is_the_one_every_step_gives(self, source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, LATER)

        trace = run_pipeline(load_pipeline(_document(source), run_started=MOMENT))

        assert trace.run_started_utc == INSTANT
        assert set(trace.frame("first.rows")["first"].to_list()) == {INSTANT}

    def test_as_of_does_not_move_it(self, source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT)
        document = _document(source)
        document["steps"][1]["config"]["columns"].append({"name": "today", "value": "today()"})

        trace = run_pipeline(load_pipeline(document, as_of=date(2020, 1, 31)))

        assert set(trace.frame("first.rows")["first"].to_list()) == {INSTANT}
        assert trace.run_started_utc == INSTANT

    def test_a_moment_with_no_offset_is_refused_when_loading_a_flow_calling_it(self, source: Path) -> None:
        with pytest.raises(PipelineError) as raised:
            load_pipeline(_document(source), run_started=NAIVE)

        said = str(raised.value)
        assert "step 'first' calls run_started_utc()" in said and "2026-12-02T13:36:46 with no UTC offset" in said

    def test_the_mirror_a_flow_calling_only_run_started_takes_it(self, source: Path) -> None:
        trace = run_pipeline(load_pipeline(_local_only(source), run_started=NAIVE))

        assert trace.run_started == NAIVE and trace.run_started_utc is None
        assert set(trace.frame("mark.rows")["at"].to_list()) == {NAIVE}

    def test_a_run_given_a_moment_with_no_offset_is_refused_before_any_step_writes(self, tmp_path: Path, source: Path) -> None:
        out = tmp_path / "out.csv"
        document = _document(source)
        document["steps"][3] = {"id": "write", "tool": "write_csv", "config": {"path": str(out)}, "inputs": {"rows": "second.rows"}}
        spec = dataclasses.replace(load_pipeline(document), run_started=NAIVE)

        with pytest.raises(RunError) as raised:
            run_pipeline(spec)

        assert "step 'first' calls run_started_utc()" in str(raised.value)
        assert not out.exists()
        assert run_pipeline(dataclasses.replace(spec, run_started=MOMENT)) and out.is_file()

    def test_the_trace_keeps_the_instant_when_pickled(self, source: Path) -> None:
        trace = run_pipeline(load_pipeline(_document(source), run_started=MOMENT))

        back = pickle.loads(pickle.dumps(trace))
        assert (back.run_started, back.run_started_utc) == (NAIVE, INSTANT)

    def test_a_trace_pickled_before_it_was_recorded_loads_with_no_instant(self, source: Path) -> None:
        trace = run_pipeline(load_pipeline(_document(source), run_started=MOMENT))
        rebuild, parts = trace.__reduce__()
        assert rebuild is _rebuilt_trace

        older = rebuild(*parts[:-1])

        assert older.run_started == NAIVE and older.run_started_utc is None

    def test_a_failed_run_carries_the_instant_too(self, source: Path) -> None:
        document = _document(source)
        document["steps"][3]["config"]["predicate"] = "[first] != [second]"

        with pytest.raises(RunError) as raised:
            run_pipeline(load_pipeline(document, run_started=MOMENT))

        assert raised.value.trace.run_started_utc == INSTANT  # type: ignore[attr-defined]


class TestTheFingerprint:
    def test_a_step_calling_it_and_what_follows_change_with_the_moment(self, source: Path) -> None:
        one = load_pipeline(_document(source), run_started=MOMENT)
        other = load_pipeline(_document(source), run_started=LATER)

        assert one.run_started_steps() == ("first", "second")
        assert one.run_started_utc_steps() == ("first", "second")
        assert one.fingerprint("read") == other.fingerprint("read")
        assert one.fingerprint("first") != other.fingerprint("first")

    def test_the_mirror_run_started_alone_is_not_a_utc_step(self, source: Path) -> None:
        spec = load_pipeline(_local_only(source))

        assert spec.run_started_steps() == ("mark",) and spec.run_started_utc_steps() == ()


class TestReadTableWhere:
    @pytest.mark.parametrize(
        ("where", "said"),
        [
            ("[at] >= run_started_utc()", "uses the function run_started_utc()"),
            ("[label] = concat(format_date(today(), '%Y'), format_date(run_started_utc(), '%H'))", "uses the function concat()"),
        ],
    )
    def test_it_is_never_sent_to_a_database(self, where: str, said: str) -> None:
        schema = {"at": pl.Datetime("us", "UTC"), "label": pl.String()}
        with run_moment(MOMENT), clock.run_date(date(2026, 12, 2)), pytest.raises(ExpressionError) as raised:
            sql_condition(where, "postgres", schema)

        assert said in str(raised.value)


def _project(root: Path, document: dict[str, Any]) -> Path:
    (root / "pipelines").mkdir(parents=True, exist_ok=True)
    (root / "etl-project.yaml").write_bytes(b"")
    (root / "rows.csv").write_bytes(b"id\n1\n2\n")
    (root / "pipelines" / f"{document['name']}.yaml").write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf8")
    return root


class TestTheSavedRun:
    def test_the_instant_is_saved_read_back_and_shown(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT)
        project = load_project(_project(tmp_path, _document("rows.csv")))

        record = execute(project, project.pipelines["stamped"], "preview")

        saved = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        assert record.outcome == "finished", record.message
        assert (saved["run_started"], saved["run_started_utc"]) == ("2026-12-02T13:36:46", "2026-12-02T20:36:46+00:00")
        assert record.run_started_utc == "2026-12-02T20:36:46+00:00"
        assert last_runs(project.runs_folder, "stamped")[0].run_started_utc == "2026-12-02T20:36:46+00:00"
        page = (record.directory / PAGE_NAME).read_text(encoding="utf8")
        assert "run_started_utc() is</span><b>2026-12-02 20:36:46 UTC" in page
        assert "run_started() is</span><b>2026-12-02 13:36:46" in page

    def test_the_mirror_a_run_not_calling_it_records_it_and_does_not_show_it(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT)
        project = load_project(_project(tmp_path, _plain("rows.csv")))

        record = execute(project, project.pipelines["plain"], "preview")

        assert json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))["run_started_utc"] == "2026-12-02T20:36:46+00:00"
        assert "run_started_utc() is" not in (record.directory / PAGE_NAME).read_text(encoding="utf8")

    def test_a_run_saved_before_it_was_recorded_reads_back_with_no_instant(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT)
        project = load_project(_project(tmp_path, _document("rows.csv")))
        record = execute(project, project.pipelines["stamped"], "preview")
        saved = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        del saved["run_started_utc"]
        (record.directory / RUN_FILE).write_bytes(json.dumps(saved).encode("utf8"))

        older = last_runs(project.runs_folder, "stamped")[0]

        assert older.outcome == "finished"
        assert older.run_started == "2026-12-02T13:36:46" and older.run_started_utc is None

    def test_a_run_a_script_saves_records_it_too(self, tmp_path: Path) -> None:
        from dantron_etl import read_pipeline

        root = _project(tmp_path, _document("rows.csv"))
        spec = read_pipeline(root / "pipelines" / "stamped.yaml", run_started=MOMENT)
        trace = run_pipeline(spec, base_dir=root)

        record = save_run(load_project(root), "stamped", spec, trace)

        assert json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))["run_started_utc"] == "2026-12-02T20:36:46+00:00"


def threads(size: int) -> Executor:
    return ThreadPoolExecutor(size)


def _member(name: str, writes: str) -> str:
    steps = [
        {"id": "read", "tool": "read_csv", "config": {"path": "inbox/ledger.csv"}},
        {"id": "mark", "tool": "formula", "config": {"columns": [{"name": "stamp", "value": STAMP}]}, "inputs": {"rows": "read.rows"}},
        {
            "id": "write",
            "tool": "write_csv",
            "config": {"path": writes, "overwrite": True, "make_folders": True},
            "inputs": {"rows": "mark.rows"},
        },
    ]
    return yaml.safe_dump({"name": name, "steps": steps}, sort_keys=False)


def _chain(chain_project: Any) -> Path:
    """A chain whose derived value reads run_started_utc(), and two pipelines that write into a folder named by it."""
    chain_project.source("inbox/ledger.csv")
    chain_project.pipeline("first", _member("first", "out/${rules.folder}/first.csv"))
    chain_project.pipeline("second", _member("second", "out/${rules.folder}/second.csv"))
    chain_project.chain("c", f"derived:\n  folder: \"{STAMP}\"\npipelines:\n  - name: first\n  - name: second\n    after: [first]\n")
    return chain_project.root


def _saved_run(root: Path, pipeline: str) -> dict[str, Any]:
    return json.loads((root / "output_files" / "runs" / pipeline / RUN_FILE).read_text(encoding="utf8"))


class TestInAChain:
    def test_every_pipeline_and_every_derived_value_see_the_chains_one_instant(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = _chain(chain_project)
        monkeypatch.setattr(plan, "moment_now", lambda: datetime(2026, 12, 2, 13, 30, tzinfo=WEST))
        monkeypatch.setattr(running, "moment_now", lambda: MOMENT)
        # A pipeline that read its own clock would see 2001.
        monkeypatch.setattr(runner, "moment_now", lambda: datetime(2001, 1, 1, tzinfo=UTC))
        shown = load_chain(root, "c")

        run = run_chain(root, "c", confirm_digest=shown.digest, executor=threads, echo_steps=False)

        assert run.outcome == "finished", run.members
        assert run.derived == {"folder": "20261202_203646"}
        assert (run.run_started, run.run_started_utc) == ("2026-12-02T13:36:46", "2026-12-02T20:36:46+00:00")
        for member in ("first", "second"):
            written = pl.read_csv(root / "out" / "20261202_203646" / f"{member}.csv", infer_schema=False)
            assert set(written["stamp"].to_list()) == {"20261202_203646"}, member
            assert _saved_run(root, member)["run_started_utc"] == "2026-12-02T20:36:46+00:00"
        assert chain_runs(chain_project.project(), "c")[0].run_started_utc == "2026-12-02T20:36:46+00:00"

    def test_a_value_from_it_is_set_when_the_run_starts_so_the_digest_holds(self, chain_project: Any) -> None:
        root = _chain(chain_project)

        one = load_chain(root, "c", run_started=MOMENT)
        two = load_chain(root, "c", run_started=LATER)

        assert one.derived["folder"] != two.derived["folder"]
        assert one.set_when_run_starts("folder")
        assert one.digest == two.digest

    def test_run_member_refuses_a_moment_with_no_offset_by_name(self, chain_project: Any) -> None:
        root = _chain(chain_project)

        with pytest.raises(ChainError) as raised:
            run_member(root, "c", "first", run_started=NAIVE)

        assert "run_started_utc()" in str(raised.value) and "no UTC offset" in str(raised.value)
        assert not (root / "out").exists()

    def test_the_mirror_run_member_takes_a_moment_with_its_offset(self, chain_project: Any) -> None:
        root = _chain(chain_project)

        record = run_member(root, "c", "first", run_started=MOMENT)

        assert record.outcome == "finished", record.message
        assert record.run_started_utc == "2026-12-02T20:36:46+00:00"
        assert (root / "out" / "20261202_203646" / "first.csv").is_file()

    def test_a_chain_run_saved_before_it_was_recorded_still_loads(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        root = _chain(chain_project)
        monkeypatch.setattr(running, "moment_now", lambda: MOMENT)
        run = run_chain(root, "c", confirm_digest=load_chain(root, "c").digest, executor=threads, echo_steps=False)
        saved = json.loads(run.saved.read_text(encoding="utf8"))
        del saved["run_started_utc"]
        run.saved.write_bytes(json.dumps(saved).encode("utf8"))

        older = chain_runs(chain_project.project(), "c")[0]

        assert older.run_started == "2026-12-02T13:36:46" and older.run_started_utc is None

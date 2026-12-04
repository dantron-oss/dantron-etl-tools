"""run_started(): the moment the run started, by the real clock, the same in every row and every step.

The rules pinned here, each with its mirror case:

- It gives a date and time, to the whole second, with no time zone, the same on every row. It takes no
  argument.
- Two steps of one run see the same moment; two runs see different moments.
- --as-of moves today() and never run_started(); the moment is never asked for: a run with no date and
  no time zone still has one.
- A pipeline loaded with a moment gives that moment. A moment with part of a second, that is only a
  date, or whose zone gives no UTC offset is refused. A moment with its UTC offset is taken, and
  run_started() gives its wall time (run_started_utc() and its offset: test_run_started_utc.py).
- A step run on its own, outside a run, reads the clock once: it never gives the stand-in a file is
  checked with.
- A step calling it is fingerprinted with the moment, so a frame from another run is refused on
  resume; a flow that does not call it keeps its fingerprint.
- The trace holds the moment, and so does the saved run, its record and a run a script saves. The
  page names it when a step calls it, and not when none does. A preview is a run: it gets its own.
- format_date() writes it as 20261202_133646, and make_date() of its year, month and day gives its date.
"""

import json
import pickle
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import yaml

from dantron_etl import CachedFrame, PipelineError, RunError, load_pipeline, run_pipeline
from dantron_etl import runner
from dantron_etl.authoring import Ports, run_tool
from dantron_etl.expr import ExpressionError, calls_run_started, compile_expr, run_moment
from dantron_etl.preview import PAGE_NAME
from dantron_etl.tools.formula import Formula
from dantron_etl.viewer.project import load_project
from dantron_etl.viewer.runs import RUN_FILE, execute, last_runs, save_run

MOMENT = datetime(2026, 12, 2, 13, 36, 46)
LATER = datetime(2026, 12, 2, 13, 37, 2)
STAMP = "format_date(run_started(), '%Y%m%d_%H%M%S')"


class _NoOffset(tzinfo):
    """A time zone that cannot say how far it is from UTC."""

    def utcoffset(self, dt: datetime | None) -> None:
        return None


def _document(source: Path | str) -> dict[str, Any]:
    """Read two rows, stamp them in one step, stamp them again in the next, and mark today() too."""
    return {
        "name": "stamped",
        "steps": [
            {"id": "read", "tool": "read_csv", "config": {"path": str(source)}},
            {"id": "first", "tool": "formula", "config": {"columns": [{"name": "first", "value": "run_started()"}]}, "inputs": {"rows": "read.rows"}},
            {
                "id": "second",
                "tool": "formula",
                "config": {"columns": [{"name": "second", "value": "run_started()"}, {"name": "stamp", "value": STAMP}]},
                "inputs": {"rows": "first.rows"},
            },
            {"id": "check", "tool": "assert_rows", "config": {"predicate": "[first] = [second]"}, "inputs": {"rows": "second.rows"}},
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


class TestTheFunction:
    def test_it_gives_the_moment_on_every_row_as_a_date_and_time(self) -> None:
        frame = pl.DataFrame({"x": [1, 2, 3]})
        with run_moment(MOMENT):
            value = frame.select(compile_expr("run_started()", frame.schema).alias("at"), pl.col("x"))

        assert value.schema["at"] == pl.Datetime("us")
        assert value["at"].to_list() == [MOMENT] * 3

    def test_it_takes_no_argument(self) -> None:
        with pytest.raises(ExpressionError) as raised:
            compile_expr("run_started(1)")

        assert "run_started() takes exactly 0 arguments" in str(raised.value)

    def test_format_date_writes_it_to_the_second(self) -> None:
        with run_moment(MOMENT):
            written = pl.select(compile_expr(STAMP).alias("s"))["s"].item()

        assert written == "20261202_133646"

    def test_make_date_of_its_parts_gives_its_date_to_compare_with_a_date(self) -> None:
        frame = pl.DataFrame({"target": [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)]})
        today = "make_date(year(run_started()), month(run_started()), day(run_started()))"
        with run_moment(MOMENT):
            kept = frame.filter(compile_expr(f"[target] <= {today}", frame.schema))

        assert kept["target"].to_list() == [date(2026, 12, 1), date(2026, 12, 2)]

    @pytest.mark.parametrize(
        ("text", "calls"),
        [("run_started()", True), (STAMP, True), ("'run_started()' = [x]", False), ("[run_started] = 1", False)],
    )
    def test_a_call_is_told_from_the_word(self, text: str, calls: bool) -> None:
        assert calls_run_started(text) is calls

    @pytest.mark.parametrize(
        "moment", [datetime(2026, 12, 2, 13, 36, 46, 500), datetime(2026, 12, 2, 13, 36, 46, tzinfo=_NoOffset()), date(2026, 12, 2)]
    )
    def test_a_moment_that_is_not_whole_seconds_with_a_known_offset_is_refused(self, moment: Any) -> None:
        with pytest.raises((TypeError, ValueError)):
            with run_moment(moment):
                pass


class TestOutsideARun:
    def test_a_step_run_on_its_own_reads_the_clock_and_never_the_stand_in(self) -> None:
        before = datetime.now().replace(microsecond=0)
        result = run_tool(Formula(), Ports({"rows": pl.DataFrame({"x": [1, 2]})}), {"columns": [{"name": "at", "value": "run_started()"}]})
        after = datetime.now()

        moments = set(result["rows"]["at"].to_list())
        assert len(moments) == 1
        assert before <= moments.pop() <= after

    def test_the_mirror_inside_a_run_it_gives_the_run_moment(self) -> None:
        with run_moment(MOMENT):
            result = run_tool(Formula(), Ports({"rows": pl.DataFrame({"x": [1]})}), {"columns": [{"name": "at", "value": "run_started()"}]})

        assert result["rows"]["at"].to_list() == [MOMENT]


class TestARun:
    def test_two_steps_see_one_moment_and_the_trace_holds_it(self, source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT)

        trace = run_pipeline(load_pipeline(_document(source)))

        assert trace.run_started == MOMENT
        assert set(trace.frame("second.rows")["first"].to_list()) == {MOMENT}
        assert set(trace.frame("second.rows")["second"].to_list()) == {MOMENT}
        assert set(trace.frame("second.rows")["stamp"].to_list()) == {"20261202_133646"}

    def test_the_mirror_two_runs_see_two_moments(self, source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT, LATER)
        spec = load_pipeline(_document(source))

        one, two = run_pipeline(spec), run_pipeline(spec)

        assert (one.run_started, two.run_started) == (MOMENT, LATER)
        assert one.frame("second.rows")["stamp"][0] == "20261202_133646"
        assert two.frame("second.rows")["stamp"][0] == "20261202_133702"

    def test_the_clock_is_read_to_the_whole_second_with_no_zone(self, source: Path) -> None:
        trace = run_pipeline(load_pipeline(_document(source)))

        assert trace.run_started is not None
        assert trace.run_started.microsecond == 0 and trace.run_started.tzinfo is None
        assert abs(datetime.now() - trace.run_started) < timedelta(minutes=1)

    def test_a_moment_given_when_loading_is_the_one_every_step_gives(self, source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, LATER)

        trace = run_pipeline(load_pipeline(_document(source), run_started=MOMENT))

        assert trace.run_started == MOMENT
        assert set(trace.frame("first.rows")["first"].to_list()) == {MOMENT}

    @pytest.mark.parametrize(
        "moment", [datetime(2026, 12, 2, 13, 36, 46, 1), datetime(2026, 12, 2, 13, 36, 46, tzinfo=_NoOffset()), date(2026, 12, 2)]
    )
    def test_a_moment_that_is_not_whole_seconds_with_a_known_offset_is_refused_when_loading(self, source: Path, moment: Any) -> None:
        with pytest.raises(PipelineError) as raised:
            load_pipeline(_document(source), run_started=moment)

        assert "run_started" in str(raised.value)

    def test_as_of_moves_today_and_never_run_started(self, source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT)
        document = _document(source)
        document["steps"][1]["config"]["columns"].append({"name": "today", "value": "today()"})

        trace = run_pipeline(load_pipeline(document, as_of=date(2020, 1, 31)))

        frame = trace.frame("second.rows")
        assert set(frame["today"].to_list()) == {date(2020, 1, 31)}
        assert set(frame["first"].to_list()) == {MOMENT}
        assert trace.as_of == date(2020, 1, 31) and trace.run_started == MOMENT

    def test_a_run_needs_no_date_for_it(self, source: Path) -> None:
        trace = run_pipeline(load_pipeline(_document(source)))

        assert trace.as_of is None and trace.run_started is not None

    def test_the_trace_keeps_the_moment_when_pickled(self, source: Path) -> None:
        trace = run_pipeline(load_pipeline(_document(source), run_started=MOMENT))

        assert pickle.loads(pickle.dumps(trace)).run_started == MOMENT

    def test_a_failed_run_carries_the_moment_too(self, source: Path) -> None:
        document = _document(source)
        document["steps"][3]["config"]["predicate"] = "[first] != [second]"

        with pytest.raises(RunError) as raised:
            run_pipeline(load_pipeline(document, run_started=MOMENT))

        assert raised.value.trace.run_started == MOMENT  # type: ignore[attr-defined]


class TestTheFingerprint:
    def test_a_step_calling_it_and_what_follows_change_with_the_moment(self, source: Path) -> None:
        one = load_pipeline(_document(source), run_started=MOMENT)
        other = load_pipeline(_document(source), run_started=LATER)

        assert one.run_started_steps() == ("first", "second")
        assert one.fingerprint("read") == other.fingerprint("read")
        assert one.fingerprint("first") != other.fingerprint("first")
        assert one.fingerprint("check") != other.fingerprint("check")

    def test_the_mirror_a_flow_not_calling_it_keeps_its_fingerprint(self, source: Path) -> None:
        assert load_pipeline(_plain(source)).fingerprint("check") == load_pipeline(_plain(source), run_started=MOMENT).fingerprint("check")

    def test_a_frame_from_another_run_is_refused_on_resume(self, source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        made = load_pipeline(_document(source), run_started=MOMENT)
        trace = run_pipeline(made)
        cached = {"first.rows": CachedFrame(trace.frame("first.rows"), made.fingerprint("first"))}
        _clock(monkeypatch, LATER)

        with pytest.raises(RunError) as raised:
            run_pipeline(load_pipeline(_document(source)), cached=cached)
        assert "fingerprint" in str(raised.value)

        again = run_pipeline(load_pipeline(_document(source), run_started=MOMENT), cached=cached)
        assert again.cached


def _project(root: Path, settings: str, document: dict[str, Any]) -> Path:
    (root / "pipelines").mkdir(parents=True, exist_ok=True)
    (root / "etl-project.yaml").write_text(settings, encoding="utf8")
    (root / "rows.csv").write_bytes(b"id\n1\n2\n")
    (root / "pipelines" / f"{document['name']}.yaml").write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf8")
    return root


class TestTheSavedRun:
    def test_the_moment_is_saved_read_back_and_shown(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT)
        project = load_project(_project(tmp_path, "", _document("rows.csv")))

        record = execute(project, project.pipelines["stamped"], "preview")

        saved = json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))
        assert record.outcome == "finished"
        assert saved["run_started"] == "2026-12-02T13:36:46"
        assert record.run_started == "2026-12-02T13:36:46"
        assert last_runs(project.runs_folder, "stamped")[0].run_started == "2026-12-02T13:36:46"
        assert "run_started() is</span><b>2026-12-02 13:36:46" in (record.directory / PAGE_NAME).read_text(encoding="utf8")

    def test_the_mirror_a_run_not_calling_it_records_it_and_does_not_show_it(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT)
        project = load_project(_project(tmp_path, "", _plain("rows.csv")))

        record = execute(project, project.pipelines["plain"], "preview")

        assert json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))["run_started"] == "2026-12-02T13:36:46"
        assert "run_started() is" not in (record.directory / PAGE_NAME).read_text(encoding="utf8")

    def test_each_preview_is_a_run_with_its_own_moment(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT, LATER)
        project = load_project(_project(tmp_path, "", _document("rows.csv")))

        first = execute(project, project.pipelines["stamped"], "preview").run_started
        second = execute(project, project.pipelines["stamped"], "preview").run_started

        assert (first, second) == ("2026-12-02T13:36:46", "2026-12-02T13:37:02")

    def test_a_moment_handed_to_the_run_is_the_one_saved(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, LATER)
        project = load_project(_project(tmp_path, "", _document("rows.csv")))

        record = execute(project, project.pipelines["stamped"], "preview", run_started=MOMENT)

        assert record.run_started == "2026-12-02T13:36:46"

    def test_as_of_given_does_not_move_the_saved_moment(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _clock(monkeypatch, MOMENT)
        project = load_project(_project(tmp_path, "", _document("rows.csv")))

        record = execute(project, project.pipelines["stamped"], "preview", as_of=date(2020, 1, 31))

        assert record.run_started == "2026-12-02T13:36:46"

    def test_a_run_a_script_saves_records_it_too(self, tmp_path: Path) -> None:
        from dantron_etl import read_pipeline

        root = _project(tmp_path, "", _document("rows.csv"))
        spec = read_pipeline(root / "pipelines" / "stamped.yaml", run_started=MOMENT)
        trace = run_pipeline(spec, base_dir=root)

        record = save_run(load_project(root), "stamped", spec, trace)

        assert json.loads((record.directory / RUN_FILE).read_text(encoding="utf8"))["run_started"] == "2026-12-02T13:36:46"

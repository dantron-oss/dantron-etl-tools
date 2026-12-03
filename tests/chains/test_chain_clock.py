"""A chain's clock: today() and run_started() in its derived values, and the one date and moment a run has.

The rules pinned here, each with its mirror case:

- today() in a derived value gives the chain's date: the date given with --as-of, or today in the
  project's time zone, read once. With neither, the chain is refused naming the derived value and how
  to give a date. Every pipeline's today() gets that same date.
- A derived value calling today() makes the chain dated, as a pipeline calling it does: the chain's
  date is printed and shown, and an as_of parameter naming another date is refused. A chain with no
  today() anywhere has no date.
- The chain page checks the date shown before the digest, so a run confirmed on one date and started
  on the next is refused naming the date.
- run_started() in a derived value and in every pipeline of one chain's run gives one moment: the
  chain's start, read once and handed to each pipeline. Two chain runs give two moments. The chain's
  run and each pipeline's run record it.
- The chain's digest covers a value from run_started() by its expression, not its value, so a plan
  shown and then run a moment later still matches. Changing the expression changes the digest, and a
  value not from run_started() is still covered by its value.
- run_member gives the moment it is handed to the derived values and to the pipeline.
"""

import json
from concurrent.futures import Executor, ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import yaml

from dantron_etl import runner
from dantron_etl.chains import ChainError, chain_runs, load_chain, plan, run_chain, run_member, running
from dantron_etl.chains.running import chain_date
from dantron_etl.cli import main
from dantron_etl.viewer.chain_web import ChainRefused, chain_plan, start_chain
from dantron_etl.viewer.runs import RUN_FILE

DAY = date(2026, 12, 2)
SHOWN = datetime(2026, 12, 2, 13, 30, 0)
MOMENT = datetime(2026, 12, 2, 13, 36, 46)
LATER = datetime(2026, 12, 2, 13, 37, 2)
OWN_CLOCK = datetime(2001, 1, 1, 0, 0, 0)
FOLDER = "format_date(run_started(), '%Y%m%d_%H%M%S')"


def threads(size: int) -> Executor:
    return ThreadPoolExecutor(size)


def _member(name: str, writes: str, columns: list[dict[str, str]]) -> str:
    steps = [
        {"id": "read", "tool": "read_csv", "config": {"path": "inbox/ledger.csv"}},
        {"id": "mark", "tool": "formula", "config": {"columns": columns}, "inputs": {"rows": "read.rows"}},
        {
            "id": "write",
            "tool": "write_csv",
            "config": {"path": writes, "overwrite": True, "make_folders": True},
            "inputs": {"rows": "mark.rows"},
        },
    ]
    return yaml.safe_dump({"name": name, "steps": steps}, sort_keys=False)


def dated(chain_project: Any, head: str = "", member_today: bool = True) -> Any:
    """A chain whose derived value calls today(), and a pipeline that writes it in its path and may call today()."""
    chain_project.source("inbox/ledger.csv")
    columns = [{"name": "on", "value": "today()" if member_today else "date'2026-01-01'"}]
    chain_project.pipeline("cut", _member("cut", "out/cut_${rules.cutoff}.csv", columns))
    chain_project.chain("c", head + "derived:\n  cutoff: add_days(today(), -1)\npipelines:\n  - name: cut\n")
    return chain_project


def clocked(chain_project: Any, expression: str = FOLDER) -> Any:
    """A chain whose derived value reads run_started(), and two pipelines that write into a folder named by it."""
    chain_project.source("inbox/ledger.csv")
    stamp = [{"name": "stamp", "value": FOLDER}]
    chain_project.pipeline("first", _member("first", "out/${rules.folder}/first.csv", stamp))
    chain_project.pipeline("second", _member("second", "out/${rules.folder}/second.csv", stamp))
    chain_project.chain(
        "c", f"derived:\n  folder: \"{expression}\"\npipelines:\n  - name: first\n  - name: second\n    after: [first]\n"
    )
    return chain_project


def _clocks(monkeypatch: pytest.MonkeyPatch, shown: datetime, run: datetime) -> None:
    """The plan shown reads ``shown``, the chain's run reads ``run``, and a pipeline reading its own clock would get 2001."""
    monkeypatch.setattr(plan, "moment_now", lambda: shown)
    monkeypatch.setattr(running, "moment_now", lambda: run)
    monkeypatch.setattr(runner, "moment_now", lambda: OWN_CLOCK)


def _saved_run(root: Path, pipeline: str) -> dict[str, Any]:
    return json.loads((root / "output_files" / "runs" / pipeline / RUN_FILE).read_text(encoding="utf8"))


class TestTodayInADerivedValue:
    def test_it_gives_the_date_given(self, chain_project: Any) -> None:
        loaded = load_chain(dated(chain_project).root, "c", as_of=DAY)

        assert loaded.derived["cutoff"] == date(2026, 12, 1)
        assert (loaded.as_of, loaded.as_of_zone) == (DAY, None)
        assert {touch.target.shown for touch in loaded.members["cut"].writes} == {"out/cut_2026-12-01.csv"}

    def test_the_mirror_without_a_date_given_today_in_the_project_zone(self, chain_project: Any) -> None:
        dated(chain_project).settings("time_zone: UTC\n")
        today = datetime.now(timezone.utc).date()

        loaded = load_chain(chain_project.root, "c")

        assert (loaded.as_of, loaded.as_of_zone) == (today, "UTC")
        assert loaded.derived["cutoff"] == date.fromordinal(today.toordinal() - 1)

    def test_with_neither_it_is_refused_naming_the_value_and_how_to_give_a_date(self, chain_project: Any) -> None:
        with pytest.raises(ChainError) as raised:
            load_chain(dated(chain_project).root, "c")

        message = str(raised.value)
        assert "The derived value cutoff" in message and "add_days(today(), -1)" in message
        assert "time_zone" in message and "--as-of" in message

    def test_every_pipeline_gets_the_derived_values_date(self, chain_project: Any) -> None:
        root = dated(chain_project).root
        shown = load_chain(root, "c", as_of=DAY)

        run = run_chain(root, "c", confirm_digest=shown.digest, executor=threads, echo_steps=False, as_of=DAY)

        assert run.outcome == "finished", run.members
        assert run.as_of == {"date": "2026-12-02", "time_zone": None, "given": True}
        assert run.derived == {"cutoff": "2026-12-01"}
        written = pl.read_csv(root / "out" / "cut_2026-12-01.csv")
        assert set(written["on"].to_list()) == {"2026-12-02"}
        assert _saved_run(root, "cut")["as_of"]["date"] == "2026-12-02"

    def test_it_makes_the_chain_dated_when_no_pipeline_calls_today(self, chain_project: Any) -> None:
        root = dated(chain_project, member_today=False).root
        loaded = load_chain(root, "c", as_of=DAY)

        assert loaded.members["cut"].dated == ()
        assert chain_date(loaded.project, loaded, loaded.order, DAY) == (DAY, None)

    def test_the_mirror_a_chain_with_no_today_anywhere_has_no_date(self, chain_project: Any) -> None:
        chain_project.source("inbox/ledger.csv")
        chain_project.pipeline("cut", _member("cut", "out/cut_${rules.cutoff}.csv", [{"name": "on", "value": "date'2026-01-01'"}]))
        chain_project.chain("c", "parameters:\n  start: 2026-12-02\nderived:\n  cutoff: add_days([start], -1)\npipelines:\n  - name: cut\n")
        loaded = load_chain(chain_project.root, "c")

        assert loaded.as_of is None
        assert chain_date(loaded.project, loaded, loaded.order, None) == (None, None)

    @pytest.mark.parametrize(("named", "refused"), [("2026-11-30", True), ("2026-12-02", False)])
    def test_an_as_of_parameter_must_name_the_same_date(self, chain_project: Any, named: str, refused: bool) -> None:
        chain_project.source("inbox/ledger.csv")
        columns = [{"name": "on", "value": "date'2026-01-01'"}]
        chain_project.pipeline("cut", _member("cut", "out/cut_${rules.cutoff}_${rules.as_of}.csv", columns))
        chain_project.chain("c", f"parameters:\n  as_of: {named}\nderived:\n  cutoff: add_days(today(), -1)\npipelines:\n  - name: cut\n")
        loaded = load_chain(chain_project.root, "c", as_of=DAY)

        if refused:
            with pytest.raises(ChainError) as raised:
                chain_date(loaded.project, loaded, loaded.order, DAY)
            assert "The derived value cutoff" in str(raised.value) and "as_of is 2026-11-30" in str(raised.value)
        else:
            assert chain_date(loaded.project, loaded, loaded.order, DAY) == (DAY, None)

    def test_the_command_prints_the_chains_date(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(dated(chain_project, member_today=False).root)

        assert main(["run", "c", "--as-of", "2026-12-02"]) == 0

        printed = capsys.readouterr().out
        assert "today() gives 2026-12-02 in every pipeline (given with --as-of)" in printed
        assert "cutoff: 2026-12-01 = add_days(today(), -1)" in printed


class TestTheChainPage:
    def test_the_page_shows_the_chains_date(self, chain_project: Any) -> None:
        dated(chain_project, member_today=False).settings("time_zone: UTC\n")

        shown = chain_plan(chain_project.project(), "c", {})

        assert shown["problem"] is None
        assert shown["today"] == {"date": datetime.now(timezone.utc).date().isoformat(), "time_zone": "UTC"}

    def test_a_run_confirmed_on_one_date_and_started_on_the_next_is_refused_naming_the_date(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dated(chain_project, member_today=False).settings("time_zone: UTC\n")
        project = chain_project.project()
        days = iter([date(2026, 12, 1), date(2026, 12, 2)])
        monkeypatch.setattr(plan, "today_in", lambda _project: (next(days), "UTC"))
        shown = chain_plan(project, "c", {})
        body = {"chain": "c", "parameters": {}, "confirm": "c", "digest": shown["digest"], "today": shown["today"]["date"]}

        with pytest.raises(ChainRefused) as raised:
            start_chain(None, project, body)

        assert raised.value.status == 409
        assert "The date today() gives is now 2026-12-02, not the date that was shown" in str(raised.value)


class TestRunStartedInAChain:
    def test_every_pipeline_and_every_derived_value_see_the_chains_one_moment(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = clocked(chain_project).root
        _clocks(monkeypatch, SHOWN, MOMENT)
        shown = load_chain(root, "c")

        run = run_chain(root, "c", confirm_digest=shown.digest, executor=threads, echo_steps=False)

        assert run.outcome == "finished", run.members
        assert run.derived == {"folder": "20261202_133646"}
        assert run.run_started == "2026-12-02T13:36:46"
        for member in ("first", "second"):
            written = pl.read_csv(root / "out" / "20261202_133646" / f"{member}.csv", infer_schema=False)
            assert set(written["stamp"].to_list()) == {"20261202_133646"}, member
            assert _saved_run(root, member)["run_started"] == "2026-12-02T13:36:46"
        assert chain_runs(chain_project.project(), "c")[0].run_started == "2026-12-02T13:36:46"

    def test_the_mirror_two_chain_runs_see_two_moments(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        root = clocked(chain_project).root
        _clocks(monkeypatch, SHOWN, MOMENT)
        digest = load_chain(root, "c").digest
        run_chain(root, "c", confirm_digest=digest, executor=threads, echo_steps=False)
        _clocks(monkeypatch, SHOWN, LATER)

        run_chain(root, "c", confirm_digest=digest, executor=threads, echo_steps=False)

        assert sorted(path.name for path in (root / "out").iterdir()) == ["20261202_133646", "20261202_133702"]
        assert [one.run_started for one in chain_runs(chain_project.project(), "c")] == ["2026-12-02T13:37:02", "2026-12-02T13:36:46"]

    def test_the_digest_covers_the_expression_and_not_the_value(self, chain_project: Any) -> None:
        root = clocked(chain_project).root

        one = load_chain(root, "c", run_started=MOMENT)
        two = load_chain(root, "c", run_started=LATER)

        assert one.derived["folder"] != two.derived["folder"]
        assert one.members["first"].write_list != two.members["first"].write_list
        assert one.digest == two.digest

    def test_the_mirror_changing_the_expression_changes_the_digest(self, chain_project: Any) -> None:
        root = clocked(chain_project).root
        before = load_chain(root, "c", run_started=MOMENT).digest
        clocked(chain_project, "format_date(run_started(), '%Y%m%d_%H%M')")

        assert load_chain(root, "c", run_started=MOMENT).digest != before

    @pytest.mark.parametrize("changed", ["format_date(run_started(), '%m')", "concat('Try ', format_date(run_started(), '%Y'))"])
    def test_the_mirror_changing_an_expression_no_path_shows_still_changes_the_digest(
        self, chain_project: Any, changed: str
    ) -> None:
        """The value only reaches a column, so what the pipeline writes is the same: only its expression tells."""
        chain_project.source("inbox/ledger.csv")
        chain_project.pipeline("first", _member("first", "out/first.csv", [{"name": "label", "value": "concat('', '${rules.label}')"}]))
        chain_project.chain("c", "derived:\n  label: format_date(run_started(), '%Y')\npipelines:\n  - name: first\n")
        before = load_chain(chain_project.root, "c", run_started=MOMENT)
        chain_project.chain("c", f"derived:\n  label: \"{changed}\"\npipelines:\n  - name: first\n")
        after = load_chain(chain_project.root, "c", run_started=MOMENT)

        assert before.members["first"].write_list == after.members["first"].write_list
        assert before.digest != after.digest

    def test_the_mirror_a_value_not_from_run_started_is_covered_by_its_value(self, chain_project: Any) -> None:
        dated(chain_project, member_today=False)

        assert load_chain(chain_project.root, "c", as_of=DAY).digest != load_chain(chain_project.root, "c", as_of=date(2026, 12, 3)).digest

    def test_a_plan_shown_and_run_a_moment_later_still_matches(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        root = clocked(chain_project).root
        _clocks(monkeypatch, SHOWN, MOMENT)
        shown = load_chain(root, "c")
        assert shown.derived["folder"] == "20261202_133000"

        run = run_chain(root, "c", confirm_digest=shown.digest, executor=threads, echo_steps=False)

        assert run.outcome == "finished"
        assert (root / "out" / "20261202_133646" / "second.csv").is_file()
        assert not (root / "out" / "20261202_133000").exists()

    def test_run_member_hands_the_moment_to_the_derived_values_and_the_pipeline(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = clocked(chain_project).root
        _clocks(monkeypatch, SHOWN, LATER)

        record = run_member(root, "c", "first", run_started=MOMENT)

        assert record.outcome == "finished", record.message
        assert record.run_started == "2026-12-02T13:36:46"
        written = pl.read_csv(root / "out" / "20261202_133646" / "first.csv", infer_schema=False)
        assert set(written["stamp"].to_list()) == {"20261202_133646"}

    def test_the_plan_text_says_the_value_is_set_when_the_run_starts(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(clocked(chain_project).root)
        _clocks(monkeypatch, SHOWN, MOMENT)

        assert main(["run", "c"]) == 0

        printed = capsys.readouterr().out
        assert f"folder: set when the run starts = {FOLDER}" in printed
        assert "out/<set when the run starts>/second.csv" in printed and "20261202" not in printed

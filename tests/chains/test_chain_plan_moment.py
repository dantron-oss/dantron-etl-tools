"""A chain's plan never shows a value from run_started() as if it were known.

The rules pinned here, each with its mirror case:

- The plan text (``dantron-etl run <chain>``), the chain page and the page's plan show a derived
  value that reads run_started() as "set when the run starts", with its expression, never as the
  moment the plan was made. The mirror: a derived value through another derived value is marked too,
  and a derived value that does not read run_started() still shows its value.
- A file a pipeline writes or reads whose name is worked out from such a value is shown with that
  part as ``<set when the run starts>``: in the list of writes, the hand-offs and the results. The
  mirror: a name not worked out from one is shown in full.
- The moment is not taken when the plan is shown: the run reads the clock when it starts, writes a
  file stamped with that moment, and its saved record holds the real value. The digest of the plan
  shown still matches the run.
- The mark replaces each part of a name that changes with the moment, and only those: a folder and
  a file named for it are marked apart; a name split differently by the moment is marked from its
  first change to its last. The two stand-in moments differ in every part a format can show.
"""

import json
import re
from concurrent.futures import Executor, ThreadPoolExecutor
from datetime import datetime
from typing import Any

import polars as pl
import pytest
import yaml

from dantron_etl import runner
from dantron_etl.chains import load_chain, plan, run_chain, running
from dantron_etl.cli import main
from dantron_etl.viewer.chain_page import chain_page
from dantron_etl.viewer.chain_web import chain_plan

SHOWN = datetime(2026, 12, 2, 13, 30, 0)
MOMENT = datetime(2026, 12, 2, 13, 36, 46)
STAMP = "format_date(run_started(), '%Y%m%d_%H%M%S')"
MARK = "<set when the run starts>"
#: Any stamp of a moment: a date of eight digits, or a time of six.
A_STAMP = re.compile(r"(?<!\d)(\d{8}|\d{6})(?!\d)")


def threads(size: int) -> Executor:
    return ThreadPoolExecutor(size)


def _copy(name: str, reads: str, writes: str) -> str:
    steps = [
        {"id": "read", "tool": "read_csv", "config": {"path": reads}},
        {
            "id": "write",
            "tool": "write_csv",
            "config": {"path": writes, "overwrite": True, "make_folders": True},
            "inputs": {"rows": "read.rows"},
        },
    ]
    return yaml.safe_dump({"name": name, "steps": steps}, sort_keys=False)


def stamped(chain_project: Any, derived: str = f'  stamp: "{STAMP}"\n', name: str = "stamp") -> Any:
    """``first`` writes out/run_<stamp>.csv, ``second`` reads it and writes out/second_<stamp>.csv."""
    chain_project.source("inbox/ledger.csv")
    chain_project.pipeline("first", _copy("first", "inbox/ledger.csv", f"out/run_${{rules.{name}}}.csv"))
    chain_project.pipeline(
        "second", _copy("second", f"out/run_${{rules.{name}}}.csv", f"out/second_${{rules.{name}}}.csv")
    )
    chain_project.chain(
        "c", f"derived:\n{derived}pipelines:\n  - name: first\n  - name: second\n    after: [first]\n"
    )
    return chain_project


def _clocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """The plan shown reads SHOWN; the chain's run reads MOMENT."""
    monkeypatch.setattr(plan, "moment_now", lambda: SHOWN)
    monkeypatch.setattr(running, "moment_now", lambda: MOMENT)
    monkeypatch.setattr(runner, "moment_now", lambda: datetime(2001, 1, 1))


def _no_moment(text: str, page: bool = False) -> None:
    """No stamp of the moment the plan was shown. A page also holds styles and scripts, so only that moment is sought."""
    for piece in ("20261202", "133000", "2026-12-02", "13:30"):
        assert piece not in text, piece
    if not page:
        assert A_STAMP.search(text) is None, A_STAMP.search(text)


class TestThePlanText:
    def test_the_value_and_every_file_named_for_it_say_set_when_the_run_starts(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(stamped(chain_project).root)
        _clocks(monkeypatch)

        assert main(["run", "c"]) == 0

        text = capsys.readouterr().out
        _no_moment(text)
        assert f"stamp: set when the run starts = {STAMP}" in text
        assert f"first -> second: out/run_{MARK}.csv" in text
        assert f"out/second_{MARK}.csv (second)" in text

    def test_the_list_of_writes_before_a_real_run_marks_the_part_too(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(stamped(chain_project).root)
        _clocks(monkeypatch)
        monkeypatch.setattr("builtins.input", lambda prompt: "")

        assert main(["run", "c", "--write"]) == 1  # the name was not typed: nothing runs

        text = capsys.readouterr().out
        written = text[text.index("Running it will write:") :]
        _no_moment(written)
        assert f"run_{MARK}.csv" in written and f"second_{MARK}.csv" in written

    def test_the_mirror_a_value_through_another_derived_value_is_marked_too(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        through = f"  stamp: \"{STAMP}\"\n  label: \"concat('try_', [stamp])\"\n"
        monkeypatch.chdir(stamped(chain_project, through, "label").root)
        _clocks(monkeypatch)

        assert main(["run", "c"]) == 0

        text = capsys.readouterr().out
        _no_moment(text)
        assert "label: set when the run starts = concat('try_', [stamp])" in text
        assert f"first -> second: out/run_try_{MARK}.csv" in text

    def test_the_mirror_a_value_not_from_run_started_shows_its_value(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        derived = "  stamp: \"format_date(add_days([start], -1), '%Y%m%d')\"\n"
        stamped(chain_project, derived)
        text = (chain_project.root / "chains" / "c.yaml").read_text(encoding="utf8")
        chain_project.chain("c", "parameters:\n  start: 2026-12-02\n" + text)
        monkeypatch.chdir(chain_project.root)

        assert main(["run", "c"]) == 0

        text = capsys.readouterr().out
        assert "stamp: 20261201 = format_date" in text
        assert "first -> second: out/run_20261201.csv" in text
        assert MARK not in text and "set when the run starts" not in text


class TestThePage:
    def test_the_chain_page_shows_no_moment_and_marks_the_value_and_the_files(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stamped(chain_project)
        _clocks(monkeypatch)

        page = chain_page(chain_project.project(), "c")

        _no_moment(page, page=True)
        assert "set when the run starts" in page
        assert "out/run_&lt;set when the run starts&gt;.csv" in page

    def test_the_pages_plan_shows_no_moment_and_marks_the_value_and_the_files(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stamped(chain_project)
        _clocks(monkeypatch)

        shown = chain_plan(chain_project.project(), "c", {})

        assert shown["problem"] is None
        _no_moment(json.dumps({key: value for key, value in shown.items() if key != "digest"}))
        assert shown["derived"] == [{"name": "stamp", "value": None, "set_when_run_starts": True, "expression": STAMP,
                                    "used_by": ["first", "second"], "read_by": []}]
        targets = {w["target"] for member in shown["members"] for w in member["writes"]}
        assert targets == {f"out/run_{MARK}.csv", f"out/second_{MARK}.csv"}

    def test_the_mirror_a_value_not_from_run_started_shows_its_value_on_the_page(self, chain_project: Any) -> None:
        stamped(chain_project, "  stamp: \"concat('try_', 'one')\"\n")

        shown = chain_plan(chain_project.project(), "c", {})

        assert shown["derived"] == [
            {"name": "stamp", "value": "try_one", "set_when_run_starts": False, "expression": "concat('try_', 'one')",
             "used_by": ["first", "second"], "read_by": []}
        ]
        targets = {w["target"] for member in shown["members"] for w in member["writes"]}
        assert targets == {"out/run_try_one.csv", "out/second_try_one.csv"}


class TestTheRun:
    def test_the_run_reads_its_own_moment_and_the_digest_shown_still_matches(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = stamped(chain_project).root
        _clocks(monkeypatch)
        shown = load_chain(root, "c")

        run = run_chain(root, "c", confirm_digest=shown.digest, executor=threads, echo_steps=False)

        assert run.outcome == "finished", run.members
        assert run.derived == {"stamp": "20261202_133646"}
        assert (root / "out" / "second_20261202_133646.csv").is_file()
        assert pl.read_csv(root / "out" / "run_20261202_133646.csv").height == 2
        assert not (root / "out" / "run_20261202_133000.csv").exists()


class TestTheMark:
    @pytest.mark.parametrize(
        ("texts", "shown"),
        [
            (("out/20261202_133000/first.csv", "out/20000101_000000/first.csv", "out/20110615_235959/first.csv"),
             f"out/{MARK}/first.csv"),
            (("out/20261202/run_20261202.csv", "out/20000101/run_20000101.csv", "out/20110615/run_20110615.csv"),
             f"out/{MARK}/run_{MARK}.csv"),
            (("out/20261202/133000.csv", "out/20000101/000000.csv", "out/20110615/235959.csv"),
             f"out/{MARK}/{MARK}.csv"),
            (("out/Wednesday.csv", "out/Saturday.csv", "out/Wednesday-x.csv"), f"out/{MARK}.csv"),
            (("out/run2026-x.csv", "out/run2000.csv", "out/run2011.csv"), f"out/{MARK}.csv"),
            (("out/fixed.csv", "out/fixed.csv", "out/fixed.csv"), "out/fixed.csv"),
        ],
    )
    def test_each_changing_part_is_marked_and_nothing_else(self, texts: tuple[str, ...], shown: str) -> None:
        assert plan._mark(texts) == shown

    @pytest.mark.parametrize("code", ["%Y", "%y", "%m", "%d", "%H", "%I", "%M", "%S", "%p", "%a", "%b", "%j", "%U", "%W", "%V", "%G", "%u"])
    def test_the_two_stand_in_moments_differ_in_every_part(self, code: str) -> None:
        assert plan._STEADY_MOMENT.strftime(code) != plan._OTHER_MOMENT.strftime(code)

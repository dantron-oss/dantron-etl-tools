"""Values taken from a pipeline's one-row result: checked with an example, taken once it has run.

The rules pinned here, each with its mirror case:

- Before anything runs, the chain is loaded and checked with the example. In a real run, once the
  pipeline has finished, the value is read from its file, derived values reading it are worked out
  again, the pipelines still to run are loaded again with it, and the whole check runs again.
- The file must be one the named pipeline writes. Every pipeline using the value, directly or through
  a derived value, must run after it ("Add X to Y's 'after'"); backwards is "Reverse the order". The
  named pipeline may not use the value. A value no pipeline uses is refused.
- The file must have exactly one row: zero rows and two rows are both refused, naming the file, the
  pipeline and the count; so are a missing column (listing those present) and a blank value. Each such
  refusal stops the chain before the next pipeline starts, and the pipelines already finished stay.
  The mirror: a refusal at load, before anything runs, leaves nothing written at all.
- A value given for the run is refused when the named pipeline runs in it. When it does not run
  (--from, or run_member) and a pipeline using the value does, the value must be given; a file an
  earlier run left behind is never read.
- CSV text, and JSON text, is read as the example's kind; a Parquet value must already be that kind.
- The plan text, the chain page and the saved chain run say where the value comes from, and what it was.
"""

import html
import json
from concurrent.futures import Executor, ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import yaml

from dantron_etl.chains import ChainError, chain_runs, load_chain, run_chain, run_member, take_value
from dantron_etl.chains.chain_file import FromPipeline
from dantron_etl.cli import main
from dantron_etl.viewer.chain_page import chain_page
from dantron_etl.viewer.chain_web import chain_plan, fields

RULE = (
    "from_pipelines:\n"
    "  as_at:\n"
    "    pipeline: find_as_at\n"
    "    file: out/as_at.csv\n"
    "    column: as_at\n"
    "    example: 2026-03-14\n"
)
MEMBERS = "pipelines:\n  - name: find_as_at\n  - name: report\n    after: [find_as_at]\n"


def threads(size: int) -> Executor:
    return ThreadPoolExecutor(size)


def write(chain_project: Any, path: str, text: str) -> None:
    target = chain_project.root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf8"))


def taking(chain_project: Any, dates: str = "as_at\n2026-03-20\n", head: str = RULE, members: str = MEMBERS) -> Any:
    """find_as_at copies inbox/dates.csv to out/as_at.csv; report writes a file named with ${rules.as_at}."""
    write(chain_project, "inbox/dates.csv", dates)
    steps = [
        {"id": "read_0", "tool": "read_csv", "config": {"path": "inbox/dates.csv"}},
        {"id": "write", "tool": "write_csv", "config": {"path": "out/as_at.csv", "overwrite": True, "allow_empty": True, "make_folders": True},
         "inputs": {"rows": "read_0.rows"}},
    ]
    chain_project.pipeline("find_as_at", yaml.safe_dump({"name": "find_as_at", "steps": steps}, sort_keys=False))
    chain_project.source("inbox/ledger.csv")
    chain_project.copy("report", ["inbox/ledger.csv"], "reports/report_${rules.as_at}.csv")
    chain_project.chain("c", head + members)
    return chain_project


def run(chain_project: Any, lines: list[str] | None = None, **options: Any) -> Any:
    plan = load_chain(chain_project.root, "c", options.get("parameters"))
    return run_chain(chain_project.root, "c", confirm_digest=plan.digest, executor=threads, echo_steps=False,
                     report=(lines.append if lines is not None else None), **options)


def refused(root: Path, parameters: dict[str, Any] | None = None) -> str:
    with pytest.raises(ChainError) as caught:
        load_chain(root, "c", parameters)
    return str(caught.value)


def outcomes(result: Any) -> dict[str, str]:
    return {member.pipeline: member.outcome for member in result.members}


class TestCheckedWithTheExample:
    def test_the_chain_is_loaded_with_the_example_before_anything_runs(self, chain_project: Any) -> None:
        plan = load_chain(taking(chain_project).root, "c")
        assert dict(plan.taken) == {"as_at": date(2026, 3, 14)}
        assert {t.target.shown for t in plan.members["report"].writes} == {"reports/report_2026-03-14.csv"}
        assert not (chain_project.root / "out").exists() or not list((chain_project.root / "out").iterdir())

    def test_the_plan_text_says_where_the_value_comes_from(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        taking(chain_project)
        monkeypatch.chdir(chain_project.root)
        assert main(["run", "c"]) == 0
        text = capsys.readouterr().out
        assert "  as_at: taken from out/as_at.csv, column as_at, after find_as_at; checked with 2026-03-14, used by report" in text

    def test_the_chain_page_shows_it_and_has_no_field_for_it(self, chain_project: Any) -> None:
        taking(chain_project)
        project = chain_project.project()
        html = chain_page(project, "c")
        assert '<tr class="taken" data-value="as_at"><td><code>as_at</code></td><td>taken from out/as_at.csv, column as_at, ' \
            "after find_as_at; checked with 2026-03-14</td><td>report</td></tr>" in html
        assert fields(project, "c") == ()
        shown = chain_plan(project, "c", {})
        assert shown["problem"] is None
        assert shown["taken"] == [
            {"name": "as_at", "example": "2026-03-14", "from": "taken from out/as_at.csv, column as_at, after find_as_at"}
        ]


class TestTakenInARealRun:
    def test_the_value_is_taken_and_the_pipelines_after_it_use_it(self, chain_project: Any) -> None:
        lines: list[str] = []
        result = run(taking(chain_project), lines)
        assert result.outcome == "finished"
        assert (chain_project.root / "reports" / "report_2026-03-20.csv").exists()
        assert not (chain_project.root / "reports" / "report_2026-03-14.csv").exists()
        assert "Took as_at = 2026-03-20 from out/as_at.csv, column as_at." in lines
        assert lines.index("Took as_at = 2026-03-20 from out/as_at.csv, column as_at.") < lines.index("Starting report.")
        expected = {"value": "2026-03-20", "how": "taken", "pipeline": "find_as_at", "file": "out/as_at.csv", "column": "as_at"}
        assert result.taken == {"as_at": expected}
        assert chain_runs(chain_project.project(), "c")[0].taken == {"as_at": expected}
        assert "with as_at = 2026-03-20 (taken, from out/as_at.csv)" in chain_page(chain_project.project(), "c")

    def test_a_derived_value_reading_it_is_worked_out_again(self, chain_project: Any) -> None:
        head = RULE + "derived:\n  next_day: add_days([as_at], 1)\n"
        members = MEMBERS + "  - name: summary\n    after: [find_as_at]\n"
        taking(chain_project, head=head, members=members)
        chain_project.copy("summary", ["inbox/ledger.csv"], "reports/summary_${rules.next_day}.csv")
        assert load_chain(chain_project.root, "c").derived["next_day"] == date(2026, 3, 15)
        result = run(chain_project)
        assert result.outcome == "finished"
        assert (chain_project.root / "reports" / "summary_2026-03-21.csv").exists()
        assert result.derived == {"next_day": "2026-03-21"}

    @pytest.mark.parametrize(("dates", "count"), [("as_at\n", 0), ("as_at\n2026-03-20\n2026-03-21\n", 2)])
    def test_zero_rows_and_two_rows_stop_the_chain_before_the_next_pipeline_starts(
        self, chain_project: Any, dates: str, count: int
    ) -> None:
        lines: list[str] = []
        result = run(taking(chain_project, dates), lines)
        assert result.outcome == "refused"
        assert outcomes(result) == {"find_as_at": "finished", "report": "not started"}
        assert f"out/as_at.csv has {count} rows" in (result.message or "") and "Change find_as_at" in (result.message or "")
        assert "Starting report." not in lines
        assert not (chain_project.root / "reports").exists() or not list((chain_project.root / "reports").iterdir())
        assert (chain_project.root / "out" / "as_at.csv").exists()  # what finished stays
        saved = chain_runs(chain_project.project(), "c")[0]
        assert saved.outcome == "refused" and saved.message == result.message
        assert f'<pre class="message">{html.escape(result.message or "")}</pre>' in chain_page(chain_project.project(), "c")

    def test_a_missing_column_is_refused_listing_the_columns_there(self, chain_project: Any) -> None:
        result = run(taking(chain_project, head=RULE.replace("column: as_at", "column: when")))
        assert result.outcome == "refused"
        assert "out/as_at.csv has no column when. Its columns: as_at." in (result.message or "")

    def test_a_plan_the_value_makes_wrong_is_refused_between_pipelines(self, chain_project: Any) -> None:
        """With the example, nothing clashes; with the value taken, two pipelines write one file."""
        taking(chain_project)
        chain_project.copy("other", ["inbox/ledger.csv"], "reports/report_2026-03-20.csv")
        chain_project.chain("c", RULE + MEMBERS + "  - name: other\n")
        lines: list[str] = []
        result = run(chain_project, lines)
        assert result.outcome == "refused"
        assert "both write reports/report_2026-03-20.csv" in (result.message or "")
        assert result.member("report").outcome == "not started"
        assert result.member("find_as_at").outcome == "finished"
        assert "Starting report." not in lines

    def test_mirror_a_refusal_at_load_runs_nothing_at_all(self, chain_project: Any) -> None:
        taking(chain_project, members="pipelines:\n  - name: find_as_at\n  - name: report\n")
        message = refused(chain_project.root)
        assert "report uses as_at, which is taken from out/as_at.csv" in message
        assert "Add find_as_at to report's 'after'." in message
        assert not (chain_project.root / "out").exists() or not list((chain_project.root / "out").iterdir())


class TestTheOrder:
    def test_a_pipeline_using_it_through_a_derived_value_must_run_after_it_too(self, chain_project: Any) -> None:
        head = RULE + "derived:\n  next_day: add_days([as_at], 1)\n"
        taking(chain_project, head=head, members=MEMBERS + "  - name: summary\n")
        chain_project.copy("summary", ["inbox/ledger.csv"], "reports/summary_${rules.next_day}.csv")
        message = refused(chain_project.root)
        assert "summary uses as_at through ${rules.next_day}" in message
        assert "Add find_as_at to summary's 'after'." in message

    def test_a_pipeline_using_it_before_the_pipeline_it_comes_from_is_told_to_reverse(self, chain_project: Any) -> None:
        taking(chain_project, members="pipelines:\n  - name: report\n  - name: find_as_at\n    after: [report]\n")
        message = refused(chain_project.root)
        assert "find_as_at runs after report. Reverse the order: report must run after find_as_at." in message

    def test_the_pipeline_it_comes_from_may_not_use_it(self, chain_project: Any) -> None:
        taking(chain_project)
        chain_project.copy("find_as_at", ["inbox/dates.csv"], "out/as_at.csv",
                           more_steps=[{"id": "w2", "tool": "write_csv", "config": {"path": "out/x_${rules.as_at}.csv"},
                                        "inputs": {"rows": "read_0.rows"}}])
        message = refused(chain_project.root)
        assert "find_as_at uses as_at, which is taken from out/as_at.csv" in message
        assert "a value find_as_at has not written yet" in message

    def test_a_file_the_pipeline_does_not_write_is_refused_listing_what_it_writes(self, chain_project: Any) -> None:
        taking(chain_project, head=RULE.replace("file: out/as_at.csv", "file: out/latest.csv"))
        message = refused(chain_project.root)
        assert "as_at is taken from out/latest.csv, but find_as_at does not write out/latest.csv. It writes: out/as_at.csv." in message

    def test_a_value_no_pipeline_uses_is_refused(self, chain_project: Any) -> None:
        taking(chain_project)
        chain_project.copy("report", ["inbox/ledger.csv"], "reports/report.csv")
        assert "uses the value as_at" in refused(chain_project.root)


class TestGivenForTheRun:
    def test_refused_when_the_pipeline_it_comes_from_runs(self, chain_project: Any) -> None:
        taking(chain_project)
        with pytest.raises(ChainError, match="A value was given for as_at, but this run runs find_as_at"):
            run(chain_project, parameters={"as_at": "2026-03-25"})
        assert not (chain_project.root / "out" / "as_at.csv").exists()

    def test_the_command_refuses_it_before_printing_a_plan(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        taking(chain_project)
        monkeypatch.chdir(chain_project.root)
        assert main(["run", "c", "--set", "as_at=2026-03-25"]) != 0
        assert "but this run runs find_as_at" in capsys.readouterr().err

    def test_needed_when_the_pipeline_it_comes_from_does_not_run(self, chain_project: Any) -> None:
        taking(chain_project)
        write(chain_project, "out/as_at.csv", "as_at\n2026-03-20\n")  # left by an earlier run
        with pytest.raises(ChainError) as caught:
            run(chain_project, start_from="report")
        assert "This run runs report, which uses ${rules.as_at}, but not find_as_at" in str(caught.value)
        assert "--set as_at=<value>" in str(caught.value)
        assert not (chain_project.root / "reports").exists() or not list((chain_project.root / "reports").iterdir())

    def test_given_when_the_pipeline_it_comes_from_does_not_run_and_the_old_file_is_not_read(self, chain_project: Any) -> None:
        taking(chain_project)
        write(chain_project, "out/as_at.csv", "as_at\n2026-03-20\n")  # left by an earlier run
        result = run(chain_project, start_from="report", parameters={"as_at": "2026-03-25"})
        assert result.outcome == "finished"
        assert (chain_project.root / "reports" / "report_2026-03-25.csv").exists()
        assert not (chain_project.root / "reports" / "report_2026-03-20.csv").exists()
        assert result.taken["as_at"]["how"] == "given" and result.taken["as_at"]["value"] == "2026-03-25"

    def test_run_member_needs_it_for_a_pipeline_using_it_and_refuses_it_for_the_one_it_comes_from(
        self, chain_project: Any
    ) -> None:
        taking(chain_project)
        with pytest.raises(ChainError, match="give as_at with the parameters"):
            run_member(chain_project.root, "c", "report")
        assert not (chain_project.root / "reports").exists() or not list((chain_project.root / "reports").iterdir())
        with pytest.raises(ChainError, match="Leave as_at out when running find_as_at"):
            run_member(chain_project.root, "c", "find_as_at", {"as_at": "2026-03-25"})
        assert run_member(chain_project.root, "c", "find_as_at").outcome == "finished"
        assert run_member(chain_project.root, "c", "report", {"as_at": "2026-03-25"}).outcome == "finished"
        assert (chain_project.root / "reports" / "report_2026-03-25.csv").exists()

    def test_the_chain_page_refuses_it(self, chain_project: Any) -> None:
        taking(chain_project)
        assert "but this run runs find_as_at" in chain_plan(chain_project.project(), "c", {"as_at": "2026-03-25"})["problem"]


class TestReadingTheFile:
    def rule(self, file: str, example: Any = date(2026, 3, 14)) -> FromPipeline:
        return FromPipeline("as_at", "find_as_at", file, "as_at", example)

    def test_csv_text_is_read_as_the_examples_kind(self, tmp_path: Path) -> None:
        (tmp_path / "a.csv").write_bytes(b"as_at\n2026-03-20\n")
        assert take_value(tmp_path, self.rule("a.csv")) == date(2026, 3, 20)
        (tmp_path / "n.csv").write_bytes(b"as_at\n0100\n")
        assert take_value(tmp_path, self.rule("n.csv", 5)) == 100

    def test_csv_text_of_another_kind_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "a.csv").write_bytes(b"as_at\nMarch\n")
        with pytest.raises(ChainError, match="holds 'March', which is not a date"):
            take_value(tmp_path, self.rule("a.csv"))

    @pytest.mark.parametrize("cell", [b"", b"  ", b'"  "'], ids=["empty", "spaces", "quoted spaces"])
    def test_a_blank_value_is_refused(self, tmp_path: Path, cell: bytes) -> None:
        (tmp_path / "a.csv").write_bytes(b"as_at,id\n" + cell + b",1\n")
        with pytest.raises(ChainError, match="as_at in a.csv is blank"):
            take_value(tmp_path, self.rule("a.csv"))
        (tmp_path / "a.json").write_bytes(json.dumps([{"as_at": cell.decode().strip('"') or None}]).encode("utf8"))
        with pytest.raises(ChainError, match="as_at in a.json is blank"):
            take_value(tmp_path, self.rule("a.json"))

    def test_a_missing_file_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ChainError, match="find_as_at finished without writing a.csv"):
            take_value(tmp_path, self.rule("a.csv"))

    def test_a_parquet_value_must_already_be_the_examples_kind(self, tmp_path: Path) -> None:
        pl.DataFrame({"as_at": [date(2026, 3, 20)]}).write_parquet(tmp_path / "d.parquet")
        assert take_value(tmp_path, self.rule("d.parquet")) == date(2026, 3, 20)
        pl.DataFrame({"as_at": ["2026-03-20"]}).write_parquet(tmp_path / "t.parquet")
        with pytest.raises(ChainError, match="holds '2026-03-20', which is not a date"):
            take_value(tmp_path, self.rule("t.parquet"))

    def test_json_records_are_read_and_their_text_read_as_the_examples_kind(self, tmp_path: Path) -> None:
        (tmp_path / "a.json").write_bytes(json.dumps([{"as_at": "2026-03-20"}]).encode("utf8"))
        assert take_value(tmp_path, self.rule("a.json")) == date(2026, 3, 20)
        (tmp_path / "n.json").write_bytes(json.dumps([{"as_at": 7}]).encode("utf8"))
        assert take_value(tmp_path, self.rule("n.json", 1.5)) == 7.0
        (tmp_path / "two.json").write_bytes(json.dumps([{"as_at": 7}, {"as_at": 8}]).encode("utf8"))
        with pytest.raises(ChainError, match="two.json has 2 rows"):
            take_value(tmp_path, self.rule("two.json", 1))
        (tmp_path / "o.json").write_bytes(json.dumps({"as_at": 7}).encode("utf8"))
        with pytest.raises(ChainError, match="is not a list of records"):
            take_value(tmp_path, self.rule("o.json", 1))


class TestRefusedInTheFile:
    @pytest.mark.parametrize(
        ("change", "expected"),
        [
            (("pipeline: find_as_at", "pipeline: nowhere"), "'pipeline' for the value as_at under 'from_pipelines'"),
            (("file: out/as_at.csv", "file: out/*.csv"), "not a pattern"),
            (("file: out/as_at.csv", "file: s3://bucket/as_at.csv"), "not an address in storage"),
            (("file: out/as_at.csv", "file: out/as_at.txt"), "ending in .csv, .parquet, .json"),
            (("    column: as_at\n", ""), "has no 'column'"),
            (("    column: as_at\n", "    column: as_at\n    sheet: one\n"), "'sheet'"),
            (("example: 2026-03-14", "example: [2026-03-14]"), "'example' for the value as_at"),
        ],
    )
    def test_each_is_refused_by_name(self, chain_project: Any, change: tuple[str, str], expected: str) -> None:
        taking(chain_project, head=RULE.replace(*change))
        assert expected in refused(chain_project.root)

    def test_a_name_that_is_also_a_parameter_or_a_derived_value_is_refused(self, chain_project: Any) -> None:
        taking(chain_project, head="parameters:\n  as_at: 2026-03-01\n" + RULE)
        assert "as_at is both a parameter and a value under 'from_pipelines'" in refused(chain_project.root)
        taking(chain_project, head=RULE + "derived:\n  as_at: month_end([as_at])\n")
        assert "as_at is both a value under 'from_pipelines' and a derived value" in refused(chain_project.root)


@pytest.mark.slow
def test_the_value_is_taken_between_pipelines_that_each_run_in_a_process_of_their_own(chain_project: Any) -> None:
    taking(chain_project)
    plan = load_chain(chain_project.root, "c")
    result = run_chain(chain_project.root, "c", confirm_digest=plan.digest, echo_steps=False)
    assert result.outcome == "finished", result.members
    assert (chain_project.root / "reports" / "report_2026-03-20.csv").is_file()

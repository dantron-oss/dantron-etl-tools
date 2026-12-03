"""Checks: a chain's tests of its own values, each refusing the run with the author's message when false.

The rules pinned here, each with its mirror case:

- A check that gives true lets the chain load and run; one that gives false refuses it before anything
  runs, naming the check, the chain, the author's message, the values it read and its expression, and
  saying nothing was run. A check that gives no value is refused naming what it read; one that gives
  something other than true or false is refused naming the type.
- A check may read a parameter, a value taken from a pipeline and any derived value, wherever the
  check is written in the file. It is refused at load when it reads a name the chain does not have,
  a list parameter, or another check.
- A check over a taken value passes with the example, and runs again once the value is taken: false
  then stops the chain between pipelines, and says that no other pipeline starts (not that nothing ran).
- today() in a check takes the chain's one date, and is refused without one, as in a derived value.
- A check reading run_started() is shown as checked again when the run starts; the plan never shows a
  moment, and the stand-in moments the digest uses are never checked.
- The file is refused by name: unknown keys, a missing or blank check or message, a name that is also
  a parameter, a taken value or a derived value.
- A value only a check reads is not used: it is still refused, and the refusal says why.
- A check changes nothing about what runs: the order and the hand-offs are the same with it. Its text
  is in the digest, so a changed check needs a new confirmation.
- The plan text, the chain page and the page's plan show every check.
"""

from concurrent.futures import Executor, ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.chains import ChainError, load_chain, plan, run_chain, run_member, running
from dantron_etl.cli import main
from dantron_etl.viewer.chain_page import chain_page
from dantron_etl.viewer.chain_web import chain_plan

HEAD = (
    "parameters:\n"
    "  period: 2026-03-01\n"
    "derived:\n"
    "  period_end: month_end([period])\n"
    "checks:\n"
    "  quarter_end:\n"
    "    check: mod(month([period_end]), 3) = 0\n"
    "    message: The period must be the last month of a quarter.\n"
)
FROM = (
    "from_pipelines:\n"
    "  as_at:\n"
    "    pipeline: find_as_at\n"
    "    file: out/as_at.csv\n"
    "    column: as_at\n"
    "    example: 2026-03-14\n"
)


def threads(size: int) -> Executor:
    return ThreadPoolExecutor(size)


def worked(chain_project: Any, head: str = HEAD, writes: str = "out/r_${rules.period_end}.csv") -> Any:
    chain_project.source("inbox/ledger.csv")
    chain_project.copy("report", ["inbox/ledger.csv"], writes)
    chain_project.chain("c", head + "pipelines:\n  - name: report\n")
    return chain_project


def refused(root: Path, parameters: dict[str, Any] | None = None, **options: Any) -> str:
    with pytest.raises(ChainError) as caught:
        load_chain(root, "c", parameters, **options)
    return str(caught.value)


def written(root: Path) -> list[str]:
    folder = root / "out"
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


class TestTrueAndFalse:
    def test_a_true_check_lets_the_chain_load_and_run(self, chain_project: Any) -> None:
        plan_ = load_chain(worked(chain_project).root, "c")
        result = run_chain(chain_project.root, "c", confirm_digest=plan_.digest, executor=threads, echo_steps=False)
        assert result.outcome == "finished"
        assert written(chain_project.root) == ["r_2026-03-31.csv"]

    def test_a_false_check_is_refused_with_the_message_the_values_and_the_expression(self, chain_project: Any) -> None:
        message = refused(worked(chain_project).root, {"period": "2026-02-01"})
        assert message == (
            "The check quarter_end in chain 'c' failed: The period must be the last month of a quarter.\n"
            "mod(month([period_end]), 3) = 0 is false for period_end = 2026-02-28. Nothing was run."
        )

    def test_a_false_check_runs_nothing_from_the_command_or_run_chain_or_run_member(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        worked(chain_project)
        monkeypatch.chdir(chain_project.root)
        assert main(["run", "c", "--set", "period=2026-02-01", "--write", "--yes"]) != 0
        assert "The period must be the last month of a quarter." in capsys.readouterr().err
        good = load_chain(chain_project.root, "c").digest
        with pytest.raises(ChainError, match="failed: The period must be"):
            run_chain(chain_project.root, "c", confirm_digest=good, parameters={"period": "2026-02-01"},
                      executor=threads, echo_steps=False)
        with pytest.raises(ChainError, match="failed: The period must be"):
            run_member(chain_project.root, "c", "report", {"period": "2026-02-01"})
        assert written(chain_project.root) == []
        assert not (chain_project.root / "runs").exists() or not any((chain_project.root / "runs").rglob("*.json"))

    def test_no_value_is_refused_naming_what_it_read(self, chain_project: Any) -> None:
        head = (
            "parameters:\n  period: 2026-03-01\n  label: March\n"
            "checks:\n  labelled:\n    check: \"nullif([label], 'March') = 'March'\"\n    message: Label the period.\n"
        )
        worked(chain_project, head, "out/r_${rules.period}_${rules.label}.csv")
        message = refused(chain_project.root)
        assert "The check labelled in chain 'c', nullif([label], 'March') = 'March', gives no value from label = 'March'" in message
        assert "cannot say true or false" in message and message.endswith("Nothing was run.")
        assert "Label the period." not in message  # no value is not false: the author's message is for false
        with pytest.raises(ChainError, match="failed: Label the period."):
            load_chain(chain_project.root, "c", {"label": "April"})

    def test_a_result_that_is_not_true_or_false_is_refused_naming_its_type(self, chain_project: Any) -> None:
        head = HEAD.replace("mod(month([period_end]), 3) = 0", "month([period_end])")
        message = refused(worked(chain_project, head).root)
        assert "The check quarter_end in chain 'c', month([period_end])," in message
        assert "gives 3, of the type Int" in message and "A check gives true or false" in message
        assert "from period_end = 2026-03-31" in message


class TestWhatACheckReads:
    def test_a_check_reads_a_parameter_a_derived_value_and_is_written_anywhere_in_the_file(self, chain_project: Any) -> None:
        head = (
            "checks:\n"
            "  in_order:\n"
            "    check: '[period_end] > [period] and [read_days] > 0'\n"
            "    message: The period must end after it starts.\n"
            "parameters:\n  period: 2026-03-01\n  read_days: 5\n"
            "derived:\n  period_end: month_end([period])\n"
        )
        worked(chain_project, head, "out/r_${rules.period_end}_${rules.read_days}.csv")
        assert load_chain(chain_project.root, "c").chain.checks["in_order"].reads == ("period_end", "period", "read_days")
        assert "is false for period_end = 2026-03-31, period = 2026-03-01, read_days = 0." in refused(
            chain_project.root, {"read_days": "0"}
        )

    @pytest.mark.parametrize(
        ("expression", "expected"),
        [
            ("'[perod] > 0'", "[perod], which is not a parameter or a value of the chain. It may read: period, period_end."),
            ("'len([codes]) > 0'", "[codes], which is a list. A check reads single values."),
            ("'[other]'", "[other], which is not a parameter or a value of the chain"),
            ("'[period] >'", "is not an expression the library can read"),
        ],
    )
    def test_a_name_it_cannot_read_is_refused_when_the_file_is_read(
        self, chain_project: Any, expression: str, expected: str
    ) -> None:
        head = (
            "parameters:\n  period: 2026-03-01\n  codes: [A, B]\n"
            "derived:\n  period_end: month_end([period])\n"
            f"checks:\n  bad:\n    check: {expression}\n    message: Not used.\n"
            "  other:\n    check: '[period_end] > [period]'\n    message: Not used.\n"
        )
        message = refused(worked(chain_project, head, "out/${rules.period_end}_${rules.codes}.csv").root)
        assert f"The check bad in the chain file c.yaml, {expression.strip(chr(39))}," in message
        assert expected in message


class TestATakenValue:
    def taking(self, chain_project: Any, dates: str) -> Any:
        target = chain_project.root / "inbox" / "dates.csv"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(dates.encode("utf8"))
        steps = [
            {"id": "read_0", "tool": "read_csv", "config": {"path": "inbox/dates.csv"}},
            {"id": "write", "tool": "write_csv", "config": {"path": "out/as_at.csv", "overwrite": True, "make_folders": True},
             "inputs": {"rows": "read_0.rows"}},
        ]
        chain_project.pipeline("find_as_at", yaml.safe_dump({"name": "find_as_at", "steps": steps}, sort_keys=False))
        chain_project.source("inbox/ledger.csv")
        chain_project.copy("report", ["inbox/ledger.csv"], "reports/report_${rules.as_at}.csv")
        chain_project.chain(
            "c",
            FROM
            + "parameters:\n  period: 2026-03-01\n"
            + "checks:\n  in_period:\n    check: month_start([as_at]) = [period]\n"
            + "    message: The as-at date must fall in the period.\n"
            + "pipelines:\n  - name: find_as_at\n  - name: report\n    after: [find_as_at]\n",
        )
        chain_project.copy("other", ["inbox/ledger.csv"], "reports/other_${rules.period}.csv")
        text = (chain_project.root / "chains" / "c.yaml").read_text(encoding="utf8")
        (chain_project.root / "chains" / "c.yaml").write_bytes((text + "  - name: other\n").encode("utf8"))
        return chain_project

    def run(self, chain_project: Any, lines: list[str]) -> Any:
        digest = load_chain(chain_project.root, "c").digest
        return run_chain(chain_project.root, "c", confirm_digest=digest, executor=threads, echo_steps=False,
                         report=lines.append, parameters=None)

    def test_the_example_passes_and_the_value_taken_passes_too(self, chain_project: Any) -> None:
        self.taking(chain_project, "as_at\n2026-03-20\n")
        result = self.run(chain_project, [])
        assert result.outcome == "finished"
        assert (chain_project.root / "reports" / "report_2026-03-20.csv").exists()

    def test_a_value_taken_that_fails_stops_the_chain_and_says_no_other_pipeline_starts(self, chain_project: Any) -> None:
        self.taking(chain_project, "as_at\n2026-04-02\n")
        lines: list[str] = []
        result = self.run(chain_project, lines)
        assert result.outcome == "refused"
        assert result.member("find_as_at").outcome == "finished"
        assert result.member("report").outcome == "not started"
        message = result.message or ""
        assert "The check in_period in chain 'c' failed: The as-at date must fall in the period." in message
        assert "is false for as_at = 2026-04-02, period = 2026-03-01. No other pipeline starts." in message
        assert "Nothing was run." not in message
        assert "Starting report." not in lines
        assert not (chain_project.root / "reports" / "report_2026-04-02.csv").exists()

    def test_the_plan_says_it_passed_with_the_example(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        self.taking(chain_project, "as_at\n2026-03-20\n")
        monkeypatch.chdir(chain_project.root)
        assert main(["run", "c"]) == 0
        text = capsys.readouterr().out
        assert (
            "  in_period: month_start([as_at]) = [period], passes with the example of as_at; checked again once it "
            "is taken" in text
        )


class TestToday:
    HEAD = (
        "parameters:\n  period: 2026-03-01\n"
        "checks:\n  not_ahead:\n    check: '[period] <= today()'\n    message: The period has not started yet.\n"
    )

    def test_without_a_date_it_is_refused_as_a_derived_value_is(self, chain_project: Any) -> None:
        message = refused(worked(chain_project, self.HEAD, "out/${rules.period}.csv").root)
        assert "The check not_ahead in chain 'c', [period] <= today(), calls today(), and the project states no time zone" in message

    def test_it_takes_the_chains_one_date(self, chain_project: Any) -> None:
        worked(chain_project, self.HEAD, "out/${rules.period}.csv")
        loaded = load_chain(chain_project.root, "c", as_of=date(2026, 3, 1))
        assert loaded.as_of == date(2026, 3, 1)
        assert "failed: The period has not started yet." in refused(chain_project.root, as_of=date(2026, 2, 28))

    def test_the_project_time_zone_gives_the_date_and_the_page_shows_it(self, chain_project: Any) -> None:
        worked(chain_project, self.HEAD, "out/${rules.period}.csv")
        chain_project.settings("time_zone: UTC\n")
        loaded = load_chain(chain_project.root, "c")
        assert loaded.as_of is not None
        shown = chain_plan(chain_project.project(), "c", {})
        assert shown["today"] == {"date": loaded.as_of.isoformat(), "time_zone": "UTC"}


class TestRunStarted:
    STAMP = "format_date(run_started(), '%Y%m%d_%H%M%S')"

    def stamped(self, chain_project: Any) -> Any:
        head = (
            f'derived:\n  stamp: "{self.STAMP}"\n'
            "checks:\n  this_year:\n    check: starts_with([stamp], '2026')\n    message: The clock is wrong.\n"
        )
        return worked(chain_project, head, "out/run_${rules.stamp}.csv")

    def test_the_plan_says_it_is_checked_again_and_shows_no_moment(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        monkeypatch.chdir(self.stamped(chain_project).root)
        monkeypatch.setattr(plan, "moment_now", lambda: datetime(2026, 12, 2, 13, 30, 0))
        assert main(["run", "c"]) == 0
        text = capsys.readouterr().out
        assert "Checks:\n  this_year: starts_with([stamp], '2026'), passes; checked again when the run starts" in text
        assert "20261202" not in text and "133000" not in text
        shown = chain_plan(chain_project.project(), "c", {})
        assert shown["checks"] == [{
            "name": "this_year", "expression": "starts_with([stamp], '2026')", "message": "The clock is wrong.",
            "said": "passes; checked again when the run starts", "set_when_run_starts": True,
        }]

    def test_the_stand_in_moments_are_never_checked_and_the_run_checks_its_own(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The digest loads the pipeline at moments in 2000 and 2011, which this check would refuse."""
        self.stamped(chain_project)
        monkeypatch.setattr(plan, "moment_now", lambda: datetime(2026, 12, 2, 13, 30, 0))
        digest = load_chain(chain_project.root, "c").digest
        monkeypatch.setattr(running, "moment_now", lambda: datetime(2027, 1, 1, 0, 0, 1))
        with pytest.raises(ChainError, match=r"failed: The clock is wrong.\n.* stamp = '20270101_000001'. Nothing was run."):
            run_chain(chain_project.root, "c", confirm_digest=digest, executor=threads, echo_steps=False)
        assert written(chain_project.root) == []


class TestRefusedInTheFile:
    @pytest.mark.parametrize(
        ("checks", "expected"),
        [
            ("  q:\n    check: '[period] > 0'\n    message: M\n    level: warn\n",
             "the check q under 'checks' in the chain file c.yaml has 'level', which is not a setting. "
             "The settings allowed there are: check, message."),
            ("  q:\n    message: M\n", "'check' for the check q under 'checks' in the chain file c.yaml is None. Write an "
             "expression that gives true or false"),
            ("  q:\n    check: '  '\n    message: M\n", "'check' for the check q"),
            ("  q:\n    check: '[period] = [period]'\n", "'message' for the check q under 'checks' in the chain file "
             "c.yaml is None. Write the sentence to show when the check fails."),
            ("  q:\n    check: '[period] = [period]'\n    message: 3\n", "'message' for the check q"),
            ("  q:\n    check: [period]\n    message: M\n", "'check' for the check q under 'checks' in the chain file "
             "c.yaml was read as a list, because it starts with '['. Put it in quotes"),
            ("  q: '[period] = [period]'\n", "The check q in the chain file c.yaml is '[period] = [period]'. Write it as"),
            ("  period:\n    check: '[period] = [period]'\n    message: M\n",
             "period is both a parameter and a check in the chain file c.yaml. A name means one thing: rename the check."),
            ("  period_end:\n    check: '[period] = [period]'\n    message: M\n", "period_end is both a derived value and a check"),
            ("  as_at:\n    check: '[period] = [period]'\n    message: M\n",
             "as_at is both a value under 'from_pipelines' and a check"),
            ("  'a}b':\n    check: '[period] = [period]'\n    message: M\n", "is not a name a pipeline can use"),
        ],
    )
    def test_each_is_refused_by_name(self, chain_project: Any, checks: str, expected: str) -> None:
        head = (
            FROM + "parameters:\n  period: 2026-03-01\nderived:\n  period_end: month_end([period])\n"
            f"checks:\n{checks}"
        )
        chain_project.chain("c", head + "pipelines:\n  - name: find_as_at\n")
        assert expected in refused(chain_project.root)

    def test_checks_that_are_not_a_mapping_are_refused(self, chain_project: Any) -> None:
        chain_project.chain("c", "checks: [a, b]\npipelines:\n  - name: report\n")
        assert "'checks' in the chain file c.yaml is ['a', 'b']. Write one entry per check" in refused(chain_project.root)


class TestUsed:
    def test_a_parameter_only_a_check_reads_is_still_refused_and_told_why(self, chain_project: Any) -> None:
        head = (
            "parameters:\n  period: 2026-03-01\n  limit: 5\n"
            "checks:\n  small:\n    check: '[limit] < 10'\n    message: Too many.\n"
        )
        message = refused(worked(chain_project, head, "out/${rules.period}.csv").root)
        assert "No pipeline in chain 'c' uses the parameter limit." in message
        assert "A check reading limit does not make it used: a check tests values the pipelines use." in message

    def test_mirror_a_parameter_a_pipeline_uses_may_be_checked(self, chain_project: Any) -> None:
        head = (
            "parameters:\n  period: 2026-03-01\n  limit: 5\n"
            "checks:\n  small:\n    check: '[limit] < 10'\n    message: Too many.\n"
        )
        assert load_chain(worked(chain_project, head, "out/${rules.period}_${rules.limit}.csv").root, "c").values["limit"] == 5

    def test_a_derived_value_only_a_check_reads_is_refused(self, chain_project: Any) -> None:
        head = (
            "parameters:\n  period: 2026-03-01\n"
            "derived:\n  period_end: month_end([period])\n"
            "checks:\n  q:\n    check: mod(month([period_end]), 3) = 0\n    message: M\n"
        )
        message = refused(worked(chain_project, head, "out/${rules.period}.csv").root)
        assert "uses the derived value period_end" in message and "A check reading period_end does not make it used" in message


class TestNothingElseChanges:
    def test_the_order_hand_offs_and_writes_are_the_same_with_and_without_checks(self, chain_project: Any) -> None:
        worked(chain_project)
        with_checks = load_chain(chain_project.root, "c")
        chain_project.chain("c", HEAD.split("checks:")[0] + "pipelines:\n  - name: report\n")
        without = load_chain(chain_project.root, "c")
        assert with_checks.order == without.order and with_checks.handoffs == without.handoffs
        assert with_checks.members["report"].write_list == without.members["report"].write_list
        assert dict(with_checks.members["report"].given) == dict(without.members["report"].given)
        assert with_checks.digest != without.digest

    def test_a_changed_message_or_check_needs_a_new_confirmation(self, chain_project: Any) -> None:
        worked(chain_project)
        first = load_chain(chain_project.root, "c").digest
        assert load_chain(chain_project.root, "c").digest == first
        chain_project.chain("c", HEAD.replace("last month of a quarter", "quarter's last month") + "pipelines:\n  - name: report\n")
        assert load_chain(chain_project.root, "c").digest != first
        chain_project.chain("c", HEAD.replace("= 0", "< 1") + "pipelines:\n  - name: report\n")
        assert load_chain(chain_project.root, "c").digest != first
        with pytest.raises(ChainError, match="has changed since it was shown"):
            run_chain(chain_project.root, "c", confirm_digest=first, executor=threads, echo_steps=False)


class TestShown:
    def test_the_plan_text_lists_each_check(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
        monkeypatch.chdir(worked(chain_project).root)
        assert main(["run", "c"]) == 0
        text = capsys.readouterr().out
        assert "Checks:\n  quarter_end: mod(month([period_end]), 3) = 0, passes\n" in text

    def test_the_chain_page_and_its_plan_show_each_check(self, chain_project: Any) -> None:
        worked(chain_project)
        page = chain_page(chain_project.project(), "c")
        assert (
            '<tr class="check" data-check="quarter_end"><td><code>quarter_end</code></td><td><code>mod(month([period_end]), '
            '3) = 0</code><p class="note">When false: The period must be the last month of a quarter.</p></td>'
            "<td>passes</td></tr>"
        ) in page
        shown = chain_plan(chain_project.project(), "c", {})
        assert shown["checks"] == [{
            "name": "quarter_end", "expression": "mod(month([period_end]), 3) = 0",
            "message": "The period must be the last month of a quarter.", "said": "passes", "set_when_run_starts": False,
        }]
        assert chain_plan(chain_project.project(), "c", {"period": "2026-02-01"})["checks"] == []

    def test_a_chain_without_checks_has_no_checks_section(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        worked(chain_project, HEAD.split("checks:")[0])
        monkeypatch.chdir(chain_project.root)
        assert main(["run", "c"]) == 0
        assert "Checks:" not in capsys.readouterr().out
        assert "<h2>Checks</h2>" not in chain_page(chain_project.project(), "c")

"""Derived values: a chain's values worked out from its parameters by one expression each.

The rules pinned here, each with its mirror case:

- A derived value is worked out from the parameter's default, and from a value given for the run;
  given, the derived value and the digest change with it.
- A derived value reads a parameter, or a derived value above it; one further down is refused.
- A derived date reaches a pipeline exactly as a date parameter does: in a file name and in a
  read_table ``where`` it is written 2026-11-30, with no time.
- A parameter read only by derived values counts as used; a parameter read by nothing is still refused.
  A derived value no pipeline uses is refused like an unused parameter.
- Every refusal names the derived value and its expression: an unknown name (listing those it may
  read), a list parameter, a name that is also a parameter, a name ${rules.name} cannot hold, today(),
  text that is not an expression, an expression that does not compile on the values' types, a result
  that is null (showing the values read), and a result of a type a parameter cannot hold.
- A value given for a derived name is refused, on load, by run_member, from the command line and
  from the chain's page, naming the parameters to give instead.
- The plan text, the chain page and the saved chain run show the derived values.
"""

from concurrent.futures import Executor, ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest
import yaml

from dantron_etl.chains import ChainError, chain_runs, load_chain, run_chain, run_member
from dantron_etl.cli import main
from dantron_etl.viewer.chain_page import chain_page
from dantron_etl.viewer.chain_web import chain_plan, fields
from dantron_etl.viewer.project import combine_rules, own_rules, read_entry

WORKED = (
    "parameters:\n"
    "  period: 2026-03-01\n"
    "  debit_date: 2026-03-14\n"
    "  read_days: 5\n"
    "derived:\n"
    "  period_start: month_start([period])\n"
    "  period_end: month_end([period])\n"
    "  period_label: format_date(month_end([period]), '%B %Y')\n"
    "  next_period_start: add_months([period_start], 1)\n"
    "  read_from: add_days([debit_date], -[read_days])\n"
)
USES_ALL = "out/r_${rules.period_start}_${rules.period_end}_${rules.next_period_start}_${rules.read_from}_${rules.period_label}.csv"


def threads(size: int) -> Executor:
    return ThreadPoolExecutor(size)


def worked(chain_project: Any, head: str = WORKED, writes: str = USES_ALL) -> Any:
    chain_project.source("inbox/ledger.csv")
    chain_project.copy("report", ["inbox/ledger.csv"], writes)
    chain_project.chain("c", head + "pipelines:\n  - name: report\n")
    return chain_project


def refused(root: Path, parameters: dict[str, Any] | None = None) -> str:
    with pytest.raises(ChainError) as caught:
        load_chain(root, "c", parameters)
    return str(caught.value)


def loaded(plan: Any, name: str) -> Any:
    """The pipeline ``name`` loaded with the values the chain gives it, as a run loads it."""
    project = plan.project
    entry = project.pipelines[name]
    return read_entry(project, entry, combine_rules(entry, own_rules(project, entry), dict(plan.members[name].given)))


class TestWorkingThemOut:
    def test_the_worked_example_gives_each_value(self, chain_project: Any) -> None:
        plan = load_chain(worked(chain_project).root, "c")
        assert dict(plan.derived) == {
            "period_start": date(2026, 3, 1),
            "period_end": date(2026, 3, 31),
            "period_label": "March 2026",
            "next_period_start": date(2026, 4, 1),
            "read_from": date(2026, 3, 9),
        }
        assert dict(plan.values) == {"period": date(2026, 3, 1), "debit_date": date(2026, 3, 14), "read_days": 5}
        written = {touch.target.shown for touch in plan.members["report"].writes}
        assert written == {"out/r_2026-03-01_2026-03-31_2026-04-01_2026-03-09_March 2026.csv"}

    def test_a_value_given_for_the_run_changes_the_derived_values_and_the_digest(self, chain_project: Any) -> None:
        worked(chain_project)
        default = load_chain(chain_project.root, "c")
        given = load_chain(chain_project.root, "c", {"period": "2026-04-01"})
        assert given.derived["period_end"] == date(2026, 4, 30)
        assert given.derived["next_period_start"] == date(2026, 5, 1)
        assert given.derived["read_from"] == default.derived["read_from"]  # reads only debit_date and read_days
        assert given.digest != default.digest
        assert load_chain(chain_project.root, "c", {"period": "2026-03-01"}).digest == default.digest

    def test_a_derived_value_reads_a_parameter_or_a_derived_value_above_it(self, chain_project: Any) -> None:
        head = "parameters:\n  period: 2026-03-01\nderived:\n  start: month_start([period])\n  following: add_months([start], 1)\n"
        plan = load_chain(worked(chain_project, head, "out/${rules.following}.csv").root, "c")
        assert plan.derived["following"] == date(2026, 4, 1)
        assert dict(plan.members["report"].given) == {"following": date(2026, 4, 1)}

    def test_a_derived_value_further_down_is_refused_and_the_names_it_may_read_listed(self, chain_project: Any) -> None:
        head = "parameters:\n  period: 2026-03-01\nderived:\n  following: add_months([start], 1)\n  start: month_start([period])\n"
        message = refused(worked(chain_project, head, "out/${rules.following}.csv").root)
        assert "The derived value following" in message and "add_months([start], 1)" in message
        assert "[start], which is a derived value further down" in message
        assert "It may read: period." in message


class TestADateReachesAPipelineAsADateParameterDoes:
    """A text period becomes a date by parse_date, and then behaves exactly as a date written as a default."""

    DERIVED = (
        "parameters:\n"
        "  period: '2026-11'\n"
        "derived:\n"
        "  period_start: parse_date(concat([period], '-01'), '%Y-%m-%d')\n"
        "  period_end: month_end([period_start])\n"
        "  period_label: format_date([period_end], '%B %Y')\n"
        "  next_period_start: add_days([period_end], 1)\n"
    )

    def project(self, chain_project: Any) -> Any:
        steps = [
            {
                "id": "read",
                "tool": "read_table",
                "config": {"connection": "LEDGER_DB", "table": "ledger", "where": "[posted_on] <= ${rules.period_end}"},
            },
            {
                "id": "read_text",
                "tool": "read_table",
                "config": {"connection": "LEDGER_DB", "table": "ledger", "where": "[posted_on_text] = '${rules.period_end}'"},
            },
            {"id": "both", "tool": "union", "inputs": {"top": "read.rows", "bottom": "read_text.rows"}},
            {
                "id": "write",
                "tool": "write_csv",
                "config": {"path": "out/${rules.period_end}.csv", "overwrite": True},
                "inputs": {"rows": "both.rows"},
            },
        ]
        chain_project.pipeline("load", yaml.safe_dump({"name": "load", "steps": steps}, sort_keys=False))
        chain_project.source("inbox/x.csv")
        chain_project.copy("labels", ["inbox/x.csv"], "out/${rules.period_label}_${rules.next_period_start}.csv")
        chain_project.chain(
            "derived",
            self.DERIVED + "pipelines:\n  - name: load\n  - name: labels\n",
        )
        chain_project.chain("given", "parameters:\n  period_end: 2026-11-30\npipelines:\n  - name: load\n")
        return chain_project

    def test_month_end_add_days_and_format_date_take_the_derived_date(self, chain_project: Any) -> None:
        self.project(chain_project)
        plan = load_chain(chain_project.root, "derived")
        assert dict(plan.derived) == {
            "period_start": date(2026, 11, 1),
            "period_end": date(2026, 11, 30),
            "period_label": "November 2026",
            "next_period_start": date(2026, 12, 1),
        }
        assert type(plan.derived["period_end"]) is date

    def test_a_file_name_and_a_where_get_the_same_text_from_a_derived_date_and_a_date_default(
        self, chain_project: Any
    ) -> None:
        self.project(chain_project)
        derived = loaded(load_chain(chain_project.root, "derived"), "load")
        given = loaded(load_chain(chain_project.root, "given"), "load")
        assert derived.step("write").config["path"] == given.step("write").config["path"] == "out/2026-11-30.csv"
        where = derived.step("read").config["where"]
        assert where == given.step("read").config["where"]
        assert where == "[posted_on] <= date'2026-11-30'"  # the language's date, as a date default gives
        quoted = derived.step("read_text").config["where"]
        assert quoted == given.step("read_text").config["where"] == "[posted_on_text] = '2026-11-30'"


class TestUsed:
    def test_a_parameter_read_only_by_a_derived_value_counts_as_used(self, chain_project: Any) -> None:
        head = "parameters:\n  period: 2026-03-01\nderived:\n  period_end: month_end([period])\n"
        plan = load_chain(worked(chain_project, head, "out/${rules.period_end}.csv").root, "c")
        assert "period" not in plan.members["report"].given
        assert plan.users("period") == ("report",)

    def test_a_parameter_read_by_nothing_is_still_refused(self, chain_project: Any) -> None:
        head = "parameters:\n  period: 2026-03-01\n  spare: 1\nderived:\n  period_end: month_end([period])\n"
        message = refused(worked(chain_project, head, "out/${rules.period_end}.csv").root)
        assert "uses the parameter spare" in message

    def test_a_derived_value_no_pipeline_uses_is_refused(self, chain_project: Any) -> None:
        head = "parameters:\n  period: 2026-03-01\nderived:\n  period_end: month_end([period])\n  spare: month_start([period])\n"
        message = refused(worked(chain_project, head, "out/${rules.period_end}.csv").root)
        assert "uses the derived value spare" in message and "${rules.spare}" in message

    def test_a_derived_value_read_only_by_a_used_derived_value_counts_as_used(self, chain_project: Any) -> None:
        head = "parameters:\n  period: 2026-03-01\nderived:\n  start: month_start([period])\n  end: month_end([start])\n"
        assert load_chain(worked(chain_project, head, "out/${rules.end}.csv").root, "c").derived["end"] == date(2026, 3, 31)


class TestRefusedInTheFile:
    @pytest.mark.parametrize(
        ("name", "expression", "expected"),
        [
            ("end", "month_end([perod])", "[perod], which is not a parameter or a value of the chain. It may read: period."),
            ("end", "month_end([codes])", "[codes], which is a list"),
            ("period", "month_end([period])", "period is both a parameter and a derived value"),
            ("'a}b'", "month_end([period])", "is not a name a pipeline can use as ${rules.name}"),
            ("end", "add_days(today(), 1)", "calls today(). A chain's values must not change"),
            ("end", "month_end([period]", "is not an expression the library can read"),
        ],
    )
    def test_each_is_refused_naming_the_value_its_expression_and_what_to_change(
        self, chain_project: Any, name: str, expression: str, expected: str
    ) -> None:
        head = f"parameters:\n  period: 2026-03-01\n  codes: [A, B]\nderived:\n  {name}: {expression}\n"
        message = refused(worked(chain_project, head, "out/${rules.end}.csv").root)
        assert expected in message
        assert name.strip("'") in message and expression in message

    @pytest.mark.parametrize(
        ("written", "expected"),
        [('""', "Write one expression"), ("[period]", "was read as a list, because it starts with '['. Put the expression in quotes")],
    )
    def test_a_value_that_is_not_one_expression_is_refused(self, chain_project: Any, written: str, expected: str) -> None:
        head = f"parameters:\n  period: 2026-03-01\nderived:\n  end: {written}\n"
        message = refused(worked(chain_project, head, "out/${rules.end}.csv").root)
        assert "The derived value end" in message and expected in message


class TestRefusedWhenWorkedOut:
    def test_an_expression_that_does_not_compile_on_the_types_is_refused(self, chain_project: Any) -> None:
        head = "parameters:\n  label: March\nderived:\n  end: month_end([label])\n"
        message = refused(worked(chain_project, head, "out/${rules.end}.csv").root)
        assert "The derived value end in chain 'c', month_end([label]), cannot be worked out from label = 'March'" in message

    def test_a_null_result_is_refused_showing_the_values_read(self, chain_project: Any) -> None:
        head = "parameters:\n  period: '2026-13'\nderived:\n  start: parse_date(concat([period], '-01'), '%Y-%m-%d')\n"
        worked(chain_project, head, "out/${rules.start}.csv")
        message = refused(chain_project.root)
        assert "gives no value from period = '2026-13'" in message
        assert "parse_date(concat([period], '-01'), '%Y-%m-%d')" in message
        # The mirror: a period that reads gives a date.
        assert load_chain(chain_project.root, "c", {"period": "2026-12"}).derived["start"] == date(2026, 12, 1)

    def test_a_result_of_a_type_a_parameter_cannot_hold_is_refused(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        """No function gives such a type today; the check stands for the day one does."""
        import dantron_etl.expr as expr

        head = "parameters:\n  period: 2026-03-01\nderived:\n  end: month_end([period])\n"
        worked(chain_project, head, "out/${rules.end}.csv")
        assert load_chain(chain_project.root, "c").derived["end"] == date(2026, 3, 31)
        monkeypatch.setattr(expr, "compile_expr", lambda text, schema: pl.duration(days=pl.lit(1)))
        message = refused(chain_project.root)
        assert "of the type Duration" in message and "A chain's value is text, a whole number" in message


class TestGivenForADerivedName:
    HEAD = "parameters:\n  period: 2026-03-01\nderived:\n  start: month_start([period])\n  end: month_end([start])\n"

    def test_load_chain_refuses_it_naming_the_parameters_to_give(self, chain_project: Any) -> None:
        message = refused(worked(chain_project, self.HEAD, "out/${rules.end}.csv").root, {"end": "2026-03-31"})
        assert "A value was given for end, which chain 'c' works out from month_end([start]). Give period instead." in message

    def test_run_member_refuses_it(self, chain_project: Any) -> None:
        worked(chain_project, self.HEAD, "out/${rules.end}.csv")
        with pytest.raises(ChainError, match="works out from month_end"):
            run_member(chain_project.root, "c", "report", {"end": "2026-03-31"})
        assert not (chain_project.root / "out" / "2026-03-31.csv").exists()

    def test_the_command_refuses_it(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
        worked(chain_project, self.HEAD, "out/${rules.end}.csv")
        monkeypatch.chdir(chain_project.root)
        assert main(["run", "c", "--set", "end=2026-03-31", "--write", "--yes"]) != 0
        assert "Give period instead" in capsys.readouterr().err
        assert not (chain_project.root / "out" / "2026-03-31.csv").exists()

    def test_the_chain_page_refuses_it_and_has_no_field_for_it(self, chain_project: Any) -> None:
        worked(chain_project, self.HEAD, "out/${rules.end}.csv")
        project = chain_project.project()
        assert "Give period instead" in chain_plan(project, "c", {"end": "2026-03-31"})["problem"]
        assert [one.name for one in fields(project, "c") or ()] == ["period"]


class TestShown:
    def test_the_plan_text_shows_each_derived_value_with_its_expression(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        worked(chain_project)
        monkeypatch.chdir(chain_project.root)
        assert main(["run", "c", "--set", "period=2026-04-01"]) == 0
        text = capsys.readouterr().out
        assert "period: 2026-04-01 (given for this run), used by report" in text
        assert "Worked out from them:" in text
        assert "  period_end: 2026-04-30 = month_end([period]), used by report" in text

    def test_the_chain_page_shows_each_derived_value_read_only_with_its_expression(self, chain_project: Any) -> None:
        worked(chain_project)
        html = chain_page(chain_project.project(), "c")
        assert 'data-param="period_end"' not in html
        assert '<tr class="derived" data-value="period_end"><td><code>period_end</code></td><td>2026-03-31' in html
        assert "worked out from <code>month_end([period])</code>" in html
        shown = chain_plan(chain_project.project(), "c", {})
        assert {"name": "period_end", "value": "2026-03-31", "expression": "month_end([period])"} in shown["derived"]

    def test_the_saved_chain_run_and_each_pipelines_run_record_the_derived_values(self, chain_project: Any) -> None:
        import json

        from dantron_etl.viewer.runs import RUN_FILE, last_runs

        worked(chain_project)
        plan = load_chain(chain_project.root, "c", {"period": "2026-04-01"})
        run = run_chain(chain_project.root, "c", confirm_digest=plan.digest, parameters={"period": "2026-04-01"},
                        executor=threads, echo_steps=False)
        assert run.outcome == "finished"
        saved = chain_runs(chain_project.project(), "c")[0]
        assert saved.derived["period_end"] == "2026-04-30" and saved.derived["period_label"] == "April 2026"
        good, _ = last_runs(chain_project.project().runs_folder, "report")
        record = json.loads((good.directory / RUN_FILE).read_text(encoding="utf8"))
        assert record["chain"]["values"]["period_end"] == "2026-04-30"
        assert (chain_project.root / "out" / "r_2026-04-01_2026-04-30_2026-05-01_2026-03-09_April 2026.csv").exists()

"""An expression's size is counted only where its column types are known, so a plain one is never refused at load.

Without the column types a value cannot be worked out once, so it is copied where it is read and
the tree built is far larger than the one a step runs. Up to 0.24.1 that tree was counted all the
same, and a plain date expression was refused at load as "more than 100,000 parts for the engine",
though it compiles to about 200 parts on its step's frame.

The rules pinned here, each with its mirror:

- A quarter's last month-end worked out from a date loads and gives its value: in a chain's derived value
  (worked out at plan) and in a formula step of a pipeline (loaded with no frame, then run).
  Mirror: the same expression compiled on a schema is small, so the guard is not what lets it by.
- Without column types (None, or column names only) a deeply nested expression is built quickly and
  is not counted. Mirror: on a schema the same expression is counted, and passes because it is small.
- A genuinely oversized expression is still refused on a schema, as ExpressionTooLarge (an
  ExpressionError), by compile_expr and by a formula step before it gives any rows. A pipeline
  holding one loads, as a type mistake in a formula does, and is refused at that step, naming the
  field. Mirror: a step whose frame has no rows is refused the same way.
- In a chain's derived value an oversized expression is refused when the chain is planned, with
  advice to split part of it into another derived value above it, not into formula steps. Mirror:
  the derived value beside it that is small is worked out.
"""

import time
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl import load_pipeline, run_pipeline
from dantron_etl.authoring import REGISTRY, ConfigError, Ports, run_tool
from dantron_etl.chains import ChainError, load_chain
from dantron_etl.expr import MAX_COMPILED_PARTS, ExpressionError, ExpressionTooLarge, compile_expr, references
from dantron_etl.expr.compiler import build

#: The end of a date's month as text, when the month ends a quarter; no value for another month.
#: It nests month_end, make_date and mod.
QUARTER_MONTH_END = "format_date(month_end(make_date(year([d]), month([d]) * (1 - least(mod(month([d]), 3), 1)), 1)), '%Y-%m-%d')"

#: An expression of typed numbers only, nested: no rows to work out once, so it stays vast on a schema.
OVERSIZED = "mod(mod(mod(mod(7, 3), 3), 3), 3)"


def parts(expression: pl.Expr, budget: int = 10 * MAX_COMPILED_PARTS) -> int:
    """How many parts ``expression`` has in the engine's tree, counted no further than ``budget``."""
    counted, waiting = 0, [expression]
    while waiting and counted <= budget:
        counted += 1
        waiting.extend(waiting.pop().meta.pop())
    return counted


def nested(depth: int) -> str:
    text = "[d]"
    for _ in range(depth):
        text = f"month_end({text})"
    return text


# ---------------------------------------------------------------------------
# In a chain's derived value
# ---------------------------------------------------------------------------


def chain_with(chain_project: Any, derived: str, writes: str) -> Path:
    chain_project.source("inbox/ledger.csv")
    chain_project.copy("report", ["inbox/ledger.csv"], writes)
    head = "parameters:\n  p: '2026-09'\n" + ("  n: 4\n" if "[n]" in derived else "")
    chain_project.chain("c", head + "derived:\n" + derived + "pipelines:\n  - name: report\n")
    return chain_project.root


class TestInAChainsDerivedValue:
    def test_it_loads_and_gives_the_end_of_september(self, chain_project: Any) -> None:
        derived = f"  d: parse_date(concat([p], '-01'), '%Y-%m-%d')\n  quarter_end: \"{QUARTER_MONTH_END}\"\n"
        plan = load_chain(chain_with(chain_project, derived, "out/r_${rules.quarter_end}.csv"), "c")
        assert plan.derived["d"] == date(2026, 9, 1)
        assert plan.derived["quarter_end"] == "2026-09-30"
        assert {touch.target.shown for touch in plan.members["report"].writes} == {"out/r_2026-09-30.csv"}

    def test_another_quarter_end_month_given_for_the_run_gives_its_end(self, chain_project: Any) -> None:
        derived = f"  d: parse_date(concat([p], '-01'), '%Y-%m-%d')\n  quarter_end: \"{QUARTER_MONTH_END}\"\n"
        plan = load_chain(chain_with(chain_project, derived, "out/r_${rules.quarter_end}.csv"), "c", {"p": "2026-12"})
        assert plan.derived["quarter_end"] == "2026-12-31"

    def test_an_oversized_derived_value_is_refused_at_plan_saying_to_split_it_into_another_derived_value(
        self, chain_project: Any
    ) -> None:
        derived = f"  label: concat([p], '-01')\n  big: '[n] + {OVERSIZED}'\n"
        with pytest.raises(ChainError) as caught:
            load_chain(chain_with(chain_project, derived, "out/r_${rules.big}_${rules.label}.csv"), "c")
        message = str(caught.value)
        assert "The derived value big" in message and OVERSIZED in message
        assert f"more than {MAX_COMPILED_PARTS:,} parts" in message
        assert "another derived value above big" in message
        assert "formula step" not in message

    def test_one_reading_no_value_is_refused_the_same_way(self, chain_project: Any) -> None:
        derived = f"  label: concat([p], '-01')\n  big: '{OVERSIZED}'\n"
        with pytest.raises(ChainError, match="another derived value above big"):
            load_chain(chain_with(chain_project, derived, "out/r_${rules.big}_${rules.label}.csv"), "c")

    def test_the_mirror_a_small_derived_value_beside_it_is_worked_out(self, chain_project: Any) -> None:
        derived = "  label: concat([p], '-01')\n  small: '[n] + mod(7, 3)'\n"
        plan = load_chain(chain_with(chain_project, derived, "out/r_${rules.small}_${rules.label}.csv"), "c")
        assert plan.derived["small"] == 5


# ---------------------------------------------------------------------------
# In a formula step of a pipeline
# ---------------------------------------------------------------------------


def document(source: Path, target: Path, value: str) -> dict[str, Any]:
    return {
        "name": "quarter ends",
        "steps": [
            {"id": "read", "tool": "read_csv", "config": {"path": str(source), "column_types": [{"column": "d", "type": "Date"}]}},
            {"id": "mark", "tool": "formula", "config": {"columns": [{"name": "quarter_end", "value": value}]}, "inputs": {"rows": "read.rows"}},
            {"id": "write", "tool": "write_csv", "config": {"path": str(target), "overwrite": True}, "inputs": {"rows": "mark.rows"}},
        ],
    }


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "dates.csv"
    path.write_bytes(b"d\n2026-03-15\n2026-05-31\n2026-09-01\n2026-12-31\n")
    return path


class TestInAFormulaStep:
    def test_it_loads_and_runs(self, source: Path, tmp_path: Path) -> None:
        trace = run_pipeline(load_pipeline(document(source, tmp_path / "out.csv", QUARTER_MONTH_END)))
        assert trace.frame("mark.rows")["quarter_end"].to_list() == ["2026-03-31", None, "2026-09-30", "2026-12-31"]

    def test_an_oversized_formula_is_refused_at_its_step_naming_the_field_and_nothing_is_written(
        self, source: Path, tmp_path: Path
    ) -> None:
        target = tmp_path / "out.csv"
        with pytest.raises(Exception) as caught:
            run_pipeline(load_pipeline(document(source, target, f"year([d]) + {OVERSIZED}")))
        message = str(caught.value)
        assert "columns[0].value" in message and f"more than {MAX_COMPILED_PARTS:,} parts" in message
        assert "Split it across formula steps" in message
        assert not target.exists()


# ---------------------------------------------------------------------------
# Counted on a schema, not without one
# ---------------------------------------------------------------------------


class TestCountedOnlyOnASchema:
    @pytest.mark.parametrize("columns", [None, ["d"]], ids=["no columns", "names only"])
    def test_it_builds_without_types(self, columns: Any) -> None:
        compile_expr(QUARTER_MONTH_END, columns)
        assert references(QUARTER_MONTH_END) == {"d"}

    def test_the_mirror_on_a_schema_it_is_small(self) -> None:
        assert parts(compile_expr(QUARTER_MONTH_END, {"d": pl.Date()})) < 1_000

    @pytest.mark.parametrize("columns", [None, ["d"]], ids=["no columns", "names only"])
    def test_a_deep_nest_builds_quickly_without_types(self, columns: Any) -> None:
        """Untyped, nothing walks the tree: each level is copied many times, yet building stays quick.

        Up to 0.24.1, five levels took about nine seconds and was refused; twelve never finished.
        """
        for depth in range(1, 13):
            start = time.perf_counter()
            build(nested(depth), columns)
            # Each level checked as it is built, so a tree that is walked fails at five, not after minutes.
            assert time.perf_counter() - start < 2, depth

    def test_the_mirror_on_a_schema_a_deep_nest_is_counted_and_small(self) -> None:
        assert parts(compile_expr(nested(12), {"d": pl.Date()})) < 2_000

    def test_an_oversized_expression_builds_without_types(self) -> None:
        compile_expr(OVERSIZED, None)
        compile_expr(f"[d] + {OVERSIZED}", ["d"])

    @pytest.mark.parametrize("schema", [{}, {"d": pl.Int64()}], ids=["empty schema", "schema"])
    def test_the_mirror_on_a_schema_it_is_refused_as_too_large(self, schema: dict[str, pl.DataType]) -> None:
        with pytest.raises(ExpressionTooLarge) as caught:
            compile_expr(OVERSIZED, schema)
        assert isinstance(caught.value, ExpressionError)
        assert f"more than {MAX_COMPILED_PARTS:,} parts" in str(caught.value)

    def test_another_refusal_is_not_too_large(self) -> None:
        with pytest.raises(ExpressionError) as caught:
            compile_expr("[d] + 'x'", {"d": pl.Int64()})
        assert not isinstance(caught.value, ExpressionTooLarge)

    @pytest.mark.parametrize("rows", [[1, 2], []], ids=["rows", "no rows"])
    def test_a_formula_step_refuses_it_on_its_schema_with_rows_or_without(self, rows: list[int]) -> None:
        frame = pl.DataFrame({"d": rows}, schema={"d": pl.Int64()})
        with pytest.raises(ConfigError, match=r"columns\[0\]\.value.*parts for the engine"):
            run_tool(REGISTRY.get("formula"), Ports({"rows": frame}), {"columns": [{"name": "v", "value": f"[d] + {OVERSIZED}"}]})

"""A step that writes runs only after the flow's checks, so a failing check stops it writing.

A check (`assert_rows`, category ``assert``) often hangs off a side branch: it checks a join's
``left_only`` while the writer reads ``joined``. Before, the run order was file order between them,
so a writer written above its check wrote first. Now every writer (category ``output``) waits for
every check that no writer feeds.

The rules this file pins, each with its mirror:

- A writer written before a failing check in the file does not write. Mirror: the check passes and
  the writer writes the same bytes it wrote without the check.
- The same for a check on a join's ``left_only`` while the writer reads ``joined``; for a check on a
  ``group_by`` count; and for two checks and two writers.
- ``until=<writer>`` runs the checks it waits for, with what feeds them, and a failing one stops it.
  Mirror: ``until=<a step that does not write>`` pulls in no check. With ``cached=`` the checks still
  run.
- ``before_checks: true`` lets a writer write before a check that later fails. Mirror: ``false``
  is the same as leaving it out. It is refused on a step that does not write, and when not true or
  false.
- A check fed by a writer (on ``write_csv``'s ``rows``) holds no writer back, so two writers each
  checked through the other's output make no loop.
- Data lineage does not change: fingerprints (pinned from before the change), ``ancestor_closure``,
  ``consumers`` and the drawing's edges ignore the waits, and ``cached=`` and ``retain="live"`` still
  work.
- The step panel lists the checks a writer waits for, as links to exactly those steps; ``dantron-etl
  run --write`` says the same; and a saved run cut short by ``until`` does not list a check it ran
  as held back.
"""

import contextlib
import re
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl import CachedFrame, PipelineError, StepFailedError, load_pipeline, read_pipeline, run_pipeline
from dantron_etl.walk import walk_for

PROJECT_ROOT = Path(__file__).resolve().parents[2]

GOOD = pl.DataFrame({"invoice": ["INV-1", "INV-2"], "partner": ["Partner A", "Partner B"], "amount": [1234.56, 20.0]})
BAD = pl.DataFrame({"invoice": ["INV-1", "INV-2"], "partner": ["Partner A", "Partner B"], "amount": [1234.56, -20.0]})
PARTNERS = pl.DataFrame({"partner": ["Partner A", "Partner B"], "region": ["North", "South"]})


def _source(step_id: str) -> dict[str, Any]:
    """A source step. Its rows are handed in with ``sources``, so the path is never read."""
    return {"id": step_id, "tool": "read_csv", "config": {"path": f"{step_id}.csv"}}


def _writer(step_id: str, path: Path | str, reads: str, **more: Any) -> dict[str, Any]:
    return {"id": step_id, "tool": "write_csv", "config": {"path": str(path)}, "inputs": {"rows": reads}, **more}


def _check(step_id: str, predicate: str, reads: str, **config: Any) -> dict[str, Any]:
    return {"id": step_id, "tool": "assert_rows", "config": {"predicate": predicate, **config}, "inputs": {"rows": reads}}


def _flow(*steps: dict[str, Any]) -> Any:
    return load_pipeline({"name": "checks_first", "steps": list(steps)})


def _written_first(out: Path) -> Any:
    """The writer above the check in the file, as many flows are written."""
    return _flow(
        _source("ledger"),
        _writer("publish", out, "ledger.rows"),
        _check("no_negatives", "[amount] >= 0", "ledger.rows", label="no negative amounts"),
    )


# ---------------------------------------------------------------------------
# A failing check stops the writers
# ---------------------------------------------------------------------------


class TestAFailingCheckStopsTheWriters:
    def test_a_writer_written_before_a_failing_check_does_not_write(self, tmp_path: Path) -> None:
        out = tmp_path / "ledger_out.csv"
        spec = _written_first(out)

        with pytest.raises(StepFailedError) as failed:
            run_pipeline(spec, sources={"ledger.rows": BAD})

        assert failed.value.step_id == "no_negatives"
        assert not out.exists()
        assert [event.step_id for event in failed.value.trace.events] == ["ledger", "no_negatives"]

    def test_a_passing_check_lets_it_write_the_same_bytes_as_without_the_check(self, tmp_path: Path) -> None:
        out, plain = tmp_path / "ledger_out.csv", tmp_path / "plain.csv"
        run_pipeline(_written_first(out), sources={"ledger.rows": GOOD})
        run_pipeline(_flow(_source("ledger"), _writer("publish", plain, "ledger.rows")), sources={"ledger.rows": GOOD})

        assert out.read_bytes() == plain.read_bytes()
        assert len(out.read_bytes()) > 0

    def test_the_run_order_puts_the_check_first_and_nothing_else_moves(self, tmp_path: Path) -> None:
        spec = _written_first(tmp_path / "out.csv")

        assert spec.order() == ("ledger", "no_negatives", "publish")
        assert spec.checks_before("publish") == ("no_negatives",)
        assert spec.checks_before("ledger") == () and spec.checks_before("no_negatives") == ()

    def test_a_flow_with_no_check_keeps_file_order(self, tmp_path: Path) -> None:
        spec = _flow(
            _source("ledger"),
            _writer("first", tmp_path / "a.csv", "ledger.rows"),
            _writer("second", tmp_path / "b.csv", "ledger.rows"),
        )

        assert spec.order() == ("ledger", "first", "second")

    @pytest.mark.parametrize(("left", "writes"), [(GOOD, True), (BAD.with_columns(partner=pl.lit("Partner Z")), False)])
    def test_a_check_on_a_join_left_only_holds_back_the_writer_of_joined(
        self, tmp_path: Path, left: pl.DataFrame, writes: bool
    ) -> None:
        out = tmp_path / "joined.csv"
        spec = _flow(
            _source("invoices"),
            _source("partners"),
            {"id": "matched", "tool": "join", "config": {"keys": ["partner"]},
             "inputs": {"left": "invoices.rows", "right": "partners.rows"}},
            _writer("publish", out, "matched.joined"),
            _check("every_invoice_matched", "1 = 0", "matched.left_only", allow_empty=True),
        )
        sources = {"invoices.rows": left, "partners.rows": PARTNERS}

        if writes:
            run_pipeline(spec, sources=sources)
        else:
            with pytest.raises(StepFailedError):
                run_pipeline(spec, sources=sources)

        assert out.exists() is writes

    @pytest.mark.parametrize(("left", "writes"), [(GOOD, True), (BAD.with_columns(partner=pl.lit("Partner Z")), False)])
    def test_a_check_on_a_group_by_count_holds_back_the_writer(
        self, tmp_path: Path, left: pl.DataFrame, writes: bool
    ) -> None:
        out = tmp_path / "joined.csv"
        spec = _flow(
            _source("invoices"),
            _source("partners"),
            {"id": "matched", "tool": "join", "config": {"keys": ["partner"]},
             "inputs": {"left": "invoices.rows", "right": "partners.rows"}},
            _writer("publish", out, "matched.joined", config={"path": str(out), "allow_empty": True}),
            {"id": "unmatched", "tool": "group_by",
             "config": {"aggregations": [{"name": "lines", "function": "count"}]},
             "inputs": {"rows": "matched.left_only"}},
            _check("none_unmatched", "[lines] = 0", "unmatched.rows"),
        )
        sources = {"invoices.rows": left, "partners.rows": PARTNERS}

        assert spec.order().index("none_unmatched") < spec.order().index("publish")
        if writes:
            run_pipeline(spec, sources=sources)
        else:
            with pytest.raises(StepFailedError):
                run_pipeline(spec, sources=sources)

        assert out.exists() is writes

    def test_two_checks_hold_back_two_writers_and_either_failing_stops_both(self, tmp_path: Path) -> None:
        first, second = tmp_path / "first.csv", tmp_path / "second.csv"
        spec = _flow(
            _source("ledger"),
            _writer("first", first, "ledger.rows"),
            _check("known_partner", "[partner] != ''", "ledger.rows"),
            _writer("second", second, "ledger.rows"),
            _check("no_negatives", "[amount] >= 0", "ledger.rows"),
        )

        assert spec.checks_before("first") == spec.checks_before("second") == ("known_partner", "no_negatives")
        order = spec.order()
        assert max(order.index("known_partner"), order.index("no_negatives")) < min(
            order.index("first"), order.index("second")
        )
        with pytest.raises(StepFailedError) as failed:
            run_pipeline(spec, sources={"ledger.rows": BAD})

        assert failed.value.step_id == "no_negatives"
        assert not first.exists() and not second.exists()


# ---------------------------------------------------------------------------
# until= runs a writer's checks too
# ---------------------------------------------------------------------------


class TestUntilAWriterRunsItsChecks:
    def test_until_a_writer_runs_its_checks_and_what_feeds_them(self, tmp_path: Path) -> None:
        spec = _flow(
            _source("ledger"),
            _source("partners"),
            _writer("publish", tmp_path / "out.csv", "ledger.rows"),
            _check("known_partner", "[region] != ''", "partners.rows"),
        )

        requested, runs = walk_for(spec, "publish")

        assert requested == ("publish",)
        assert set(runs) == {"ledger", "partners", "known_partner", "publish"}

    def test_until_a_writer_does_not_write_when_its_check_fails(self, tmp_path: Path) -> None:
        out = tmp_path / "out.csv"

        with pytest.raises(StepFailedError):
            run_pipeline(_written_first(out), until="publish", sources={"ledger.rows": BAD})

        assert not out.exists()

    def test_until_a_step_that_does_not_write_pulls_in_no_check(self, tmp_path: Path) -> None:
        spec = _flow(
            _source("ledger"),
            {"id": "shaped", "tool": "formula", "config": {"columns": [{"name": "double", "value": "[amount] * 2"}]},
             "inputs": {"rows": "ledger.rows"}},
            _writer("publish", tmp_path / "out.csv", "shaped.rows"),
            _check("no_negatives", "[amount] >= 0", "ledger.rows"),
        )

        assert walk_for(spec, "shaped")[1] == ("ledger", "shaped")
        trace = run_pipeline(spec, until="shaped", sources={"ledger.rows": BAD})
        assert [event.step_id for event in trace.events] == ["ledger", "shaped"]

    def test_a_cached_run_until_a_writer_still_runs_its_checks(self, tmp_path: Path) -> None:
        out = tmp_path / "out.csv"
        spec = _flow(
            _source("ledger"),
            {"id": "shaped", "tool": "formula", "config": {"columns": [{"name": "double", "value": "[amount] * 2"}]},
             "inputs": {"rows": "ledger.rows"}},
            _writer("publish", out, "shaped.rows"),
            _check("no_negatives", "[amount] >= 0", "ledger.rows"),
        )
        first = run_pipeline(spec, until="shaped", sources={"ledger.rows": GOOD})
        cached = {"shaped.rows": CachedFrame(first.frame("shaped.rows"), spec.fingerprint("shaped"))}

        with pytest.raises(StepFailedError) as failed:
            run_pipeline(spec, until="publish", cached=cached, sources={"ledger.rows": BAD})

        assert failed.value.step_id == "no_negatives"
        assert not out.exists()
        trace = run_pipeline(spec, until="publish", cached=cached, sources={"ledger.rows": GOOD})
        assert [event.step_id for event in trace.events] == ["ledger", "shaped", "no_negatives", "publish"]
        assert trace.cached and out.exists()


# ---------------------------------------------------------------------------
# before_checks: a writer that shows what a check found
# ---------------------------------------------------------------------------


class TestBeforeChecks:
    def _flow(self, out: Path, **flag: Any) -> Any:
        return _flow(
            _source("ledger"),
            {"id": "negatives", "tool": "filter", "config": {"predicate": "[amount] < 0"},
             "inputs": {"rows": "ledger.rows"}},
            _writer("exceptions", out, "negatives.true", config={"path": str(out), "allow_empty": True}, **flag),
            _check("no_negatives", "[amount] >= 0", "negatives.false"),
            _check("none_negative", "1 = 0", "negatives.true", allow_empty=True),
        )

    def test_a_writer_marked_before_checks_writes_though_a_check_later_fails(self, tmp_path: Path) -> None:
        out = tmp_path / "exceptions.csv"
        spec = self._flow(out, before_checks=True)

        assert spec.checks_before("exceptions") == ()
        with pytest.raises(StepFailedError) as failed:
            run_pipeline(spec, sources={"ledger.rows": BAD})

        assert failed.value.step_id == "none_negative"
        assert pl.read_csv(out)["invoice"].to_list() == ["INV-2"]

    @pytest.mark.parametrize("flag", [{"before_checks": False}, {}])
    def test_false_or_left_out_the_writer_waits(self, tmp_path: Path, flag: dict[str, Any]) -> None:
        out = tmp_path / "exceptions.csv"
        spec = self._flow(out, **flag)

        assert spec.checks_before("exceptions") == ("no_negatives", "none_negative")
        with pytest.raises(StepFailedError):
            run_pipeline(spec, sources={"ledger.rows": BAD})
        assert not out.exists()

    @pytest.mark.parametrize("value", [True, False])
    def test_it_is_refused_on_a_step_that_does_not_write(self, value: bool) -> None:
        with pytest.raises(PipelineError) as refused:
            _flow(_source("ledger"), {**_check("no_negatives", "[amount] >= 0", "ledger.rows"), "before_checks": value})

        message = str(refused.value)
        assert "'no_negatives'" in message and "before_checks" in message and "'assert_rows'" in message

    @pytest.mark.parametrize("value", ["yes", 1, None])
    def test_it_must_be_true_or_false(self, tmp_path: Path, value: Any) -> None:
        with pytest.raises(PipelineError) as refused:
            _flow(_source("ledger"), _writer("publish", tmp_path / "o.csv", "ledger.rows", before_checks=value))

        assert "'before_checks' must be true or false" in str(refused.value) and "'publish'" in str(refused.value)

    def test_true_is_still_refused_where_a_whole_number_is_asked_for(self, tmp_path: Path) -> None:
        """The mirror of accepting true for before_checks: to Python true is the number 1."""
        with pytest.raises(PipelineError) as refused:
            load_pipeline({
                "name": "flow",
                "lanes": [{"id": "a", "title": "A", "order": True}],
                "steps": [_source("ledger"), _writer("publish", tmp_path / "o.csv", "ledger.rows")],
            })

        assert "'order' must be a whole number" in str(refused.value)

    def test_it_reads_from_a_yaml_file(self, tmp_path: Path) -> None:
        path = tmp_path / "flow.yaml"
        path.write_bytes(
            b"name: flow\nsteps:\n"
            b"  - {id: ledger, tool: read_csv, config: {path: ledger.csv}}\n"
            b"  - id: publish\n    tool: write_csv\n    before_checks: true\n"
            + f"    config: {{path: '{(tmp_path / 'o.csv').as_posix()}'}}\n".encode()
            + b"    inputs: {rows: ledger.rows}\n"
            b"  - {id: check, tool: assert_rows, config: {predicate: '[amount] >= 0'}, inputs: {rows: ledger.rows}}\n"
        )

        spec = read_pipeline(path)

        assert spec.step("publish").before_checks is True and spec.checks_before("publish") == ()


# ---------------------------------------------------------------------------
# A check of what a writer wrote holds no writer back
# ---------------------------------------------------------------------------


class TestACheckFedByAWriter:
    def test_two_writers_each_checked_through_the_others_output_make_no_loop(self, tmp_path: Path) -> None:
        first, second = tmp_path / "first.csv", tmp_path / "second.csv"
        spec = _flow(
            _source("ledger"),
            _writer("first", first, "ledger.rows"),
            _writer("second", second, "ledger.rows"),
            _check("first_written", "[amount] >= 0", "first.rows"),
            _check("second_written", "[amount] >= 0", "second.rows"),
        )

        assert spec.checks_before("first") == () and spec.checks_before("second") == ()
        assert spec.order() == ("ledger", "first", "second", "first_written", "second_written")
        trace = run_pipeline(spec, sources={"ledger.rows": GOOD})
        assert len(trace.events) == 5 and first.exists() and second.exists()

    def test_a_check_after_a_writer_does_not_hold_back_a_later_writer_but_a_free_one_does(self, tmp_path: Path) -> None:
        spec = _flow(
            _source("ledger"),
            _writer("first", tmp_path / "a.csv", "ledger.rows"),
            _check("first_written", "[amount] >= 0", "first.rows"),
            _check("free", "[amount] >= 0", "ledger.rows"),
            _writer("second", tmp_path / "b.csv", "first_written.rows"),
        )

        assert spec.checks_before("first") == ("free",)
        assert spec.checks_before("second") == ("free",)

    def test_a_check_far_downstream_of_a_writer_is_still_its_own(self, tmp_path: Path) -> None:
        spec = _flow(
            _source("ledger"),
            _writer("first", tmp_path / "a.csv", "ledger.rows"),
            {"id": "shaped", "tool": "formula", "config": {"columns": [{"name": "double", "value": "[amount] * 2"}]},
             "inputs": {"rows": "first.rows"}},
            _check("deep", "[double] >= 0", "shaped.rows"),
            _writer("second", tmp_path / "b.csv", "ledger.rows"),
        )

        assert spec.checks_before("first") == () and spec.checks_before("second") == ()


# ---------------------------------------------------------------------------
# Data lineage is unchanged
# ---------------------------------------------------------------------------

# Taken before writers waited for checks. A change here would make every saved cache stale.
PINNED = {
    "ledger": "e08c147cccb929dc15c996e8fe8bb0b767ed64781970aaf74afecf5afb368622",
    "publish": "fe197095e79c72cd33d3639c643d0fb21b83d9caeaf502a65f38a096bc92e7a8",
    "no_negatives": "4be8f33963e7f95a5b06bb58d22293ab36ed9a2d1d10fb6d004dffec98983fdd",
}
FIXTURE_PINNED = {
    "entries": "7a44b3fb6274cc8e82a953c655e3424844271a56b4d86e6644c2b849c4f0ed62",
    "receivable": "2fb11b91ff759ddd62c607c004004da228a86d547adc2a473450f2d5a98ceac4",
    "set_aside": "7cd666bd5e19ca3acf45d6764194b63734147488a3f2d2818f2f49b62a584b31",
    "monthly": "9a77eadddbc930b189f8b6fcca28daa71c36482645ca0457f231f82c4a480604",
    "totals": "2216c4128e99646b62f4abc92465829437719945427dabb1dd5516ba307a8c82",
    "published": "e33d91fdb20650a755616675e3d9f295a8fe991333aaae9081a202f65e862e26",
}


class TestLineageIsUnchanged:
    def test_the_fingerprints_are_the_ones_taken_before(self, tmp_path: Path) -> None:
        with contextlib.chdir(tmp_path):
            spec = _written_first(Path("ledger_out.csv"))

        assert {step.id: spec.fingerprint(step.id) for step in spec.steps} == PINNED

    def test_before_checks_does_not_change_a_fingerprint(self, tmp_path: Path) -> None:
        with contextlib.chdir(tmp_path):
            spec = _flow(
                _source("ledger"),
                _writer("publish", "ledger_out.csv", "ledger.rows", before_checks=True),
                _check("no_negatives", "[amount] >= 0", "ledger.rows", label="no negative amounts"),
            )

        assert spec.fingerprint("publish") == PINNED["publish"]

    def test_the_fixture_flow_fingerprints_are_the_ones_taken_before(self, fixture_flow_sandbox: Path) -> None:
        with contextlib.chdir(fixture_flow_sandbox):
            spec = read_pipeline(PROJECT_ROOT / "pipelines" / "fixture.yaml", rules={"revenue_type": "REVENUE"})

        assert {step.id: spec.fingerprint(step.id) for step in spec.steps} == FIXTURE_PINNED

    def test_the_wiring_answers_ignore_the_waits(self, tmp_path: Path) -> None:
        spec = _written_first(tmp_path / "out.csv")

        assert spec.ancestor_closure(("publish",)) == {"ledger", "publish"}
        assert spec.run_closure(("publish",)) == {"ledger", "publish", "no_negatives"}
        assert [ref.step for ref in spec.consumers(spec.step("publish").inputs["rows"])] == ["publish", "no_negatives"]

    def test_the_drawing_has_no_edge_for_a_wait(self, tmp_path: Path) -> None:
        from dantron_etl.viewer.layout import canvas

        spec = _written_first(tmp_path / "out.csv")
        drawn = canvas(spec, run_pipeline(spec, sources={"ledger.rows": GOOD}))

        assert set(re.findall(r'<g class="edge [a-z]+" data-from="([a-z_]+)" data-to="([a-z_]+)"', drawn)) == {
            ("ledger", "publish"), ("ledger", "no_negatives")
        }

    def test_a_cache_taken_from_a_whole_run_resumes(self, tmp_path: Path) -> None:
        out = tmp_path / "out.csv"
        spec = _flow(
            _source("ledger"),
            {"id": "shaped", "tool": "formula", "config": {"columns": [{"name": "double", "value": "[amount] * 2"}]},
             "inputs": {"rows": "ledger.rows"}},
            _writer("publish", out, "shaped.rows", config={"path": str(out), "overwrite": True}),
            _check("no_negatives", "[double] >= 0", "shaped.rows"),
        )
        first = run_pipeline(spec, sources={"ledger.rows": GOOD})
        cached = {"shaped.rows": CachedFrame(first.frame("shaped.rows"), spec.fingerprint("shaped"))}

        again = run_pipeline(spec, cached=cached)

        assert [event.step_id for event in again.events] == ["shaped", "no_negatives", "publish"]

    def test_retain_live_frees_the_frames_and_the_answers_match(self, tmp_path: Path) -> None:
        kept = run_pipeline(_written_first(tmp_path / "a.csv"), sources={"ledger.rows": GOOD})
        live = run_pipeline(_written_first(tmp_path / "b.csv"), sources={"ledger.rows": GOOD}, retain="live")

        assert dict(live.frames) == {}
        assert [(event.step_id, event.outputs) for event in live.events] == [
            (event.step_id, event.outputs) for event in kept.events
        ]


# ---------------------------------------------------------------------------
# Where it is shown
# ---------------------------------------------------------------------------


class TestItIsShown:
    def _page(self, tmp_path: Path, **flag: Any) -> str:
        from dantron_etl.viewer.render import build

        spec = _flow(
            _source("ledger"),
            _writer("publish", tmp_path / "out.csv", "ledger.rows", **flag),
            _check("no_negatives", "[amount] >= 0", "ledger.rows"),
            _check("known_partner", "[partner] != ''", "ledger.rows"),
        )
        trace = run_pipeline(spec, until="ledger", sources={"ledger.rows": GOOD})
        return build(spec, trace, None)

    @staticmethod
    def _detail(page: str, step_id: str) -> str:
        found = re.search(rf'<section class="detail[^"]*" data-step="{step_id}"(.*?)</section>', page, re.DOTALL)
        assert found is not None
        return found.group(1)

    @staticmethod
    def _waits(detail: str) -> str | None:
        row = re.search(r'<div class="cfg feeds waits"><span class="ck">waits for the checks</span><span>(.*?)</span></div>',
                        detail, re.DOTALL)
        return row.group(1) if row else None

    def test_a_writers_panel_links_to_exactly_the_checks_it_waits_for(self, tmp_path: Path) -> None:
        row = self._waits(self._detail(self._page(tmp_path), "publish"))

        assert row is not None
        assert re.findall(r'data-goto="([a-z_]+)"', row) == ["no_negatives", "known_partner"]
        assert re.findall(r'href="#step-([a-z_]+)"', row) == ["no_negatives", "known_partner"]

    def test_a_step_that_does_not_write_shows_no_such_row(self, tmp_path: Path) -> None:
        page = self._page(tmp_path)

        assert self._waits(self._detail(page, "ledger")) is None
        assert self._waits(self._detail(page, "no_negatives")) is None

    def test_a_writer_marked_before_checks_says_it_does_not_wait(self, tmp_path: Path) -> None:
        row = self._waits(self._detail(self._page(tmp_path, before_checks=True), "publish"))

        assert row is not None and "before_checks" in row
        assert re.findall(r'data-goto="([a-z_]+)"', row) == []

    def test_the_command_lists_the_checks_a_writer_waits_for(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dantron_etl.cli import main

        monkeypatch.delenv("ETL_PROJECT_ROOT", raising=False)

        (tmp_path / "etl-project.yaml").write_bytes(b"")
        (tmp_path / "pipelines").mkdir()
        (tmp_path / "ledger.csv").write_bytes(b"invoice,partner,amount\nINV-1,Partner A,1234.56\n")
        (tmp_path / "pipelines" / "ledger.yaml").write_bytes(
            b"name: ledger\nsteps:\n"
            b"  - {id: ledger, tool: read_csv, config: {path: ledger.csv}}\n"
            b"  - {id: publish, tool: write_csv, config: {path: out.csv}, inputs: {rows: ledger.rows}}\n"
            b"  - {id: no_negatives, tool: assert_rows, config: {predicate: '[amount] >= 0'}, inputs: {rows: ledger.rows}}\n"
        )

        with contextlib.chdir(tmp_path):
            code = main(["run", "ledger", "--write", "--yes"])

        printed = capsys.readouterr().out
        listed = printed[printed.index("will write:") : printed.index("  ledger (read_csv)")]
        assert code == 0
        assert re.findall(r"^  (\w+) waits for the checks: (.*)$", listed, re.MULTILINE) == [("publish", "no_negatives")]
        assert (tmp_path / "out.csv").exists()

    def test_a_saved_run_until_a_writer_lists_only_what_did_not_run_as_held_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dantron_etl.viewer.project import load_entry, load_project
        from dantron_etl.viewer.runs import save_run

        monkeypatch.delenv("ETL_PROJECT_ROOT", raising=False)

        (tmp_path / "etl-project.yaml").write_bytes(b"")
        (tmp_path / "pipelines").mkdir()
        (tmp_path / "ledger.csv").write_bytes(b"invoice,partner,amount\nINV-1,Partner A,1234.56\n")
        (tmp_path / "pipelines" / "ledger.yaml").write_bytes(
            b"name: ledger\nsteps:\n"
            b"  - {id: ledger, tool: read_csv, config: {path: ledger.csv}}\n"
            b"  - {id: publish, tool: write_csv, config: {path: out.csv}, inputs: {rows: ledger.rows}}\n"
            b"  - {id: other, tool: write_csv, config: {path: other.csv}, inputs: {rows: ledger.rows}}\n"
            b"  - {id: no_negatives, tool: assert_rows, config: {predicate: '[amount] >= 0'}, inputs: {rows: ledger.rows}}\n"
        )
        with contextlib.chdir(tmp_path):
            project = load_project(tmp_path)
            spec = load_entry(project, project.pipelines["ledger"])
            trace = run_pipeline(spec, until="publish")
            record = save_run(project, "ledger", spec, trace)

        ran = {event.step_id for event in trace.events}
        assert ran == {"ledger", "no_negatives", "publish"}
        assert record.held_back == ("other",)

"""What the drawing says with colour and shape, checked as facts about the markup.

The viewer marks rows set aside, steps that did not run and the kind of each tool. Each mark is a claim
a reader trusts without opening anything, so each is pinned here as a property of the page: the right
steps carry it and no others.

Drawn over the example pipeline `dantron-etl new` writes, run as a preview does: every step except the
one that writes, so `paid` sets five rows aside and `save` does not run.
"""

import re
from contextlib import chdir
from pathlib import Path

import polars as pl
import pytest

from dantron_etl import REGISTRY, read_pipeline, run_pipeline
from dantron_etl.contract import TERMINAL_CATEGORIES
from dantron_etl.focus import FocusSpec
from dantron_etl.viewer import build, build_panels
from dantron_etl.viewer.scaffold import write_project


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The starter project, written fresh, so a full run has its output folder to write into."""
    root = tmp_path_factory.mktemp("look") / "demo"
    write_project(root)
    return root


def _load(root: Path):
    with chdir(root):
        return read_pipeline(root / "pipelines" / "example.yaml", rules={"status": "paid"})


@pytest.fixture(scope="module")
def example(project: Path):
    spec = _load(project)
    with chdir(project):
        trace = run_pipeline(spec, until="by_customer")
    return spec, trace


@pytest.fixture(scope="module")
def page(example) -> str:
    spec, trace = example
    return build(spec, trace, FocusSpec(label="customer", identity=("customer",)))


def _nodes(page: str) -> dict[str, str]:
    """Each step's node markup, by step id. A node holds no other link, so the first close ends it."""
    return dict(re.findall(r'<a class="node[^"]*" id="node-([a-z_]+)"[^>]*>(.*?)</a>', page, re.DOTALL))


def _box(markup: str, cls: str | None = None) -> tuple[float, float, float, float]:
    tag = re.search(rf'<rect(?=[^>]*class="{cls}")[^>]*>' if cls else r"<rect[^>]*>", markup)
    assert tag is not None, f"no rectangle{f' of class {cls}' if cls else ''}"
    value = {k: float(re.search(rf'\b{k}="([\d.-]+)"', tag.group(0)).group(1)) for k in ("x", "y", "width", "height")}
    return value["x"], value["y"], value["width"], value["height"]


def _overlaps(one, other) -> bool:
    return one[0] < other[0] + other[2] and other[0] < one[0] + one[2] and one[1] < other[1] + other[3] and other[
        1
    ] < one[1] + one[3]


class TestRowsSetAside:
    """A port nothing reads ends in a box naming how many rows stop there; nowhere else does."""

    def test_every_unread_port_of_a_step_that_is_not_a_writer_ends_in_one_box(self, example, page: str) -> None:
        spec, trace = example
        nodes = _nodes(page)
        wanted = {
            (ref.step, ref.port): shape.rows
            for ref, shape in trace.shapes.items()
            if not spec.consumers(ref) and REGISTRY.get(spec.step(ref.step).tool).category not in TERMINAL_CATEGORIES
        }
        drawn = {
            (step, port): body
            for step, markup in nodes.items()
            for port, body in re.findall(r'<g class="spill" data-port="([^"]+)">(.*?)</g>', markup, re.DOTALL)
        }

        assert wanted == {("paid", "false"): 5}, "the example no longer sets rows aside, so nothing here is checked"
        assert set(drawn) == set(wanted)
        for key, rows in wanted.items():
            assert f"{rows} rows set aside" in drawn[key], f"{key}: the box does not say how many rows"

    def test_a_writers_unread_port_is_not_drawn_as_set_aside(self, project: Path) -> None:
        """The mirror: a written file's rows went where the step sent them. Run in full, `save` writes."""
        spec = _load(project)
        with chdir(project):
            trace = run_pipeline(spec)
        nodes = _nodes(build(spec, trace, None))

        assert any(not spec.consumers(ref) and ref.step == "save" for ref in trace.shapes), "save wrote no port"
        assert "spill" not in nodes["save"]

    def test_a_set_aside_box_sits_on_no_step(self, page: str) -> None:
        nodes = _nodes(page)
        steps = {step: _box(markup) for step, markup in nodes.items()}
        for markup in nodes.values():
            for body in re.findall(r'<g class="spill".*?</g>', markup, re.DOTALL):
                box = _box(body, "sbox")
                assert not [step for step, at in steps.items() if _overlaps(box, at)], "a set-aside box covers a step"


class TestAStepThatDidNotRun:
    def test_it_and_only_it_is_marked_and_says_so(self, example, page: str) -> None:
        _, trace = example
        ran = {event.step_id for event in trace.events}
        for step, markup in _nodes(page).items():
            head = re.search(rf'<a class="node([^"]*)" id="node-{step}"', page).group(1).split()
            assert ("notrun" in head) == (step not in ran), step
            assert ("did not run" in markup) == (step not in ran), step

    def test_a_line_is_dashed_exactly_when_one_of_its_ends_did_not_run(self, example, page: str) -> None:
        _, trace = example
        ran = {event.step_id for event in trace.events}
        lines = re.findall(r'<g class="edge ([a-z]+)" data-from="([a-z_]+)" data-to="([a-z_]+)"', page)

        assert lines, "no line is drawn"
        for kind, source, target in lines:
            assert kind == ("flow" if source in ran and target in ran else "held"), (source, target)


class TestEachStepSaysWhatItIs:
    def test_steps_are_numbered_in_file_order_on_the_canvas_and_in_the_settings(self, example, page: str) -> None:
        spec, _ = example
        for n, step in enumerate(spec.steps, start=1):
            node = _nodes(page)[step.id]
            assert f'<tspan class="nnum">{n:02d} </tspan>' in node, step.id
            detail = re.search(rf'<section class="detail[^"]*" data-step="{step.id}".*?</section>', page, re.DOTALL)
            assert f"step {n:02d}" in detail.group(0), step.id

    def test_each_node_and_settings_pane_wears_its_tools_category(self, example, page: str) -> None:
        spec, _ = example
        for step in spec.steps:
            category = REGISTRY.get(step.tool).category
            node = re.search(rf'<a class="node([^"]*)" id="node-{step.id}"', page).group(1).split()
            detail = re.search(rf'<section class="detail([^"]*)" data-step="{step.id}"', page).group(1).split()
            assert [c for c in node if c.startswith("cat-")] == [f"cat-{category}"], step.id
            assert [c for c in detail if c.startswith("cat-")] == [f"cat-{category}"], step.id


def test_every_port_table_says_how_each_column_is_set(example) -> None:
    """One letter per column, and a number column is a number: the script aligns fetched rows by it."""
    spec, trace = example
    panels = build_panels(spec, trace, None)
    tables = re.findall(r'<table class="data"[^>]*data-port="([^"]+)"[^>]*data-kinds="([^"]*)"', "".join(panels.values()))

    assert tables, "no port table carries its column kinds"
    for port, kinds in tables:
        frame = trace.frames[next(ref for ref in trace.frames if f"{ref.step}.{ref.port}" == port)]
        expected = [
            "n" if dtype.is_numeric() else "m" if dtype.is_temporal() or dtype == pl.Boolean else "t"
            for dtype in frame.dtypes
        ]
        assert kinds.split() == expected, port

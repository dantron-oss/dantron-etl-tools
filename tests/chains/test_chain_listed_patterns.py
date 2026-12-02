"""A chain with a list_files step whose patterns come in rows ('patterns_from').

Its patterns are not known until it runs, so the chain takes it to read any file: a hand-off taken
for one that is not there costs a refusal, one missed costs a wrong figure.

The rules pinned here, each with its mirror:

- The pipeline that lists loads in a chain when it runs after every pipeline that writes a file;
  it is refused, naming the writer, when it does not, or when a writer runs after it.
- A pipeline that writes only a table is no hand-off to it; one that writes a file is.
- A file the chain writes is still listed among its results, though the lister may read it; with
  'paths_matching' instead, a file the pattern takes in is a hand-off and not a result.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.chains import ChainError, load_chain
from dantron_etl.chains.handoffs import Target, _targets


def chain_text(*members: str) -> str:
    lines = ["pipelines:"]
    for member in members:
        name, _, after = member.partition(":")
        lines.append(f"  - name: {name.strip()}")
        if after.strip():
            lines.append(f"    after: [{after.strip()}]")
    return "\n".join(lines) + "\n"


def lister(project: Any, *, listing: dict[str, Any] | None = None) -> None:
    """A pipeline that reads its patterns from patterns.csv, lists the files and writes the list."""
    project.source("patterns.csv")
    (project.root / "lists").mkdir(exist_ok=True)
    listing = listing or {"patterns_from": "wanted"}
    inputs = {"wanted": "read.rows"} if "patterns_from" in listing else {}
    steps = [
        {"id": "list", "tool": "list_files", "config": listing, "inputs": inputs},
        {"id": "write", "tool": "write_csv", "config": {"path": "lists/files.csv", "overwrite": True}, "inputs": {"rows": "list.rows"}},
    ]
    if inputs:
        steps.insert(0, {"id": "read", "tool": "read_csv", "config": {"path": "patterns.csv"}})
    project.pipeline("lister", yaml.safe_dump({"name": "lister", "steps": steps}))


@pytest.fixture
def made(chain_project: Any) -> Any:
    chain_project.source("inbox/a.csv")
    chain_project.copy("maker", ["inbox/a.csv"], "out/2026-11/a.csv")
    lister(chain_project)
    return chain_project


def refused(root: Path) -> str:
    with pytest.raises(ChainError) as caught:
        load_chain(root, "c")
    return str(caught.value)


class TestTheOrder:
    def test_after_every_file_writer_it_loads_with_the_hand_off_shown(self, made: Any) -> None:
        made.chain("c", chain_text("maker", "lister: maker"))
        plan = load_chain(made.root, "c")
        assert [(h.writer, h.reader, h.target.shown) for h in plan.handoffs] == [
            ("maker", "lister", "any file the patterns on port 'wanted' match")
        ]

    def test_side_by_side_with_a_file_writer_it_is_refused_naming_the_writer(self, made: Any) -> None:
        made.chain("c", chain_text("maker", "lister"))
        message = refused(made.root)
        assert "lister reads any file the patterns on port 'wanted' match (step list), which maker writes" in message
        assert "Add maker to lister's 'after'" in message

    def test_before_a_file_writer_it_is_refused(self, made: Any) -> None:
        made.chain("c", chain_text("lister", "maker: lister"))
        assert "Reverse the order: lister must run after maker" in refused(made.root)

    def test_a_pipeline_that_writes_only_a_table_is_no_hand_off(self, chain_project: Any) -> None:
        chain_project.source("inbox/a.csv")
        steps = [
            {"id": "read", "tool": "read_csv", "config": {"path": "inbox/a.csv"}},
            {"id": "load", "tool": "write_table", "config": {"connection": "TARGET_URL", "table": "a", "mode": "replace"}, "inputs": {"rows": "read.rows"}},
        ]
        chain_project.pipeline("loader", yaml.safe_dump({"name": "loader", "steps": steps}))
        lister(chain_project)
        chain_project.chain("c", chain_text("loader", "lister"))
        assert load_chain(chain_project.root, "c").handoffs == ()


class TestResults:
    def test_a_file_the_chain_writes_is_still_a_result(self, made: Any) -> None:
        made.chain("c", chain_text("maker", "lister: maker"))
        assert ("out/2026-11/a.csv", "maker") in [(t.shown, w) for t, w in load_chain(made.root, "c").results]

    def test_with_paths_matching_a_file_the_pattern_takes_in_is_a_hand_off_not_a_result(self, chain_project: Any) -> None:
        chain_project.source("inbox/a.csv")
        chain_project.copy("maker", ["inbox/a.csv"], "out/2026-11/a.csv")
        lister(chain_project, listing={"paths_matching": "out/2026-11/*.csv"})
        chain_project.chain("c", chain_text("maker", "lister: maker"))
        plan = load_chain(chain_project.root, "c")
        assert [h.target.shown for h in plan.handoffs] == ["out/2026-11/*.csv"]
        assert "out/2026-11/a.csv" not in [t.shown for t, _ in plan.results]


def test_the_target_of_patterns_from_is_any_file() -> None:
    (target,) = _targets({"patterns_from": "wanted"}, Path("/project"))
    assert isinstance(target, Target) and target.anywhere and target.kind == "file"
    assert target.matches(Target("file", "x", "/elsewhere/deep/x.pdf"))
    assert not target.matches(Target("table", "t", "TARGET_URL", None, "t"))

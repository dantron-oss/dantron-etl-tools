"""A chain with a reader whose paths come in rows ('paths_from'), as list_files' 'patterns_from' does.

Its paths are not known until it runs, so the chain takes it to read any file: a hand-off taken for
one that is not there costs a refusal, one missed costs a wrong figure.

The rules pinned here, each with its mirror:

- The pipeline whose reader takes its paths from a port loads in a chain when it runs after every
  pipeline that writes a file; it is refused, naming the writer, when it does not.
- A pipeline that writes only a table is no hand-off to it; one that writes a file is.
- The same reader with 'paths_matching' meets only the files its pattern could take in.
- Each of read_csv, read_excel and read_json reads any file with 'paths_from', and touches nothing
  unknown.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.chains import ChainError, load_chain
from dantron_etl import read_pipeline
from dantron_etl.chains.handoffs import Target, _targets, touches


def chain_text(*members: str) -> str:
    lines = ["pipelines:"]
    for member in members:
        name, _, after = member.partition(":")
        lines.append(f"  - name: {name.strip()}")
        if after.strip():
            lines.append(f"    after: [{after.strip()}]")
    return "\n".join(lines) + "\n"


def picker(project: Any, *, reading: dict[str, Any] | None = None) -> None:
    """A pipeline that lists the CSV files in out/, reads them through 'paths_from', and loads them to a table."""
    reading = reading or {"paths_from": {"port": "paths", "column": "path"}, "file_column": "file"}
    steps = [
        {"id": "list", "tool": "list_files", "config": {"paths_matching": "out/*/*.csv"}},
        {"id": "read", "tool": "read_csv", "config": reading, "inputs": {"paths": "list.rows"} if "paths_from" in reading else {}},
        {"id": "load", "tool": "write_table", "config": {"connection": "TARGET_URL", "table": "a", "mode": "replace"}, "inputs": {"rows": "read.rows"}},
    ]
    if "paths_from" not in reading:
        steps.pop(0)
    project.pipeline("picker", yaml.safe_dump({"name": "picker", "steps": steps}))


@pytest.fixture
def made(chain_project: Any) -> Any:
    chain_project.source("inbox/a.csv")
    chain_project.copy("maker", ["inbox/a.csv"], "elsewhere/a.csv")
    picker(chain_project)
    return chain_project


def refused(root: Path) -> str:
    with pytest.raises(ChainError) as caught:
        load_chain(root, "c")
    return str(caught.value)


class TestTheOrder:
    def test_after_every_file_writer_it_loads_with_the_hand_off_shown(self, made: Any) -> None:
        made.chain("c", chain_text("maker", "picker: maker"))
        plan = load_chain(made.root, "c")

        assert [(h.writer, h.reader, h.target.shown) for h in plan.handoffs] == [
            ("maker", "picker", "any file the paths on port 'paths' name")
        ]

    def test_side_by_side_with_a_file_writer_it_is_refused_naming_the_writer(self, made: Any) -> None:
        made.chain("c", chain_text("maker", "picker"))
        message = refused(made.root)

        assert "picker reads any file the paths on port 'paths' name (step read), which maker writes" in message

    def test_a_pipeline_that_writes_only_a_table_is_no_hand_off(self, chain_project: Any) -> None:
        chain_project.source("inbox/a.csv")
        steps = [
            {"id": "read", "tool": "read_csv", "config": {"path": "inbox/a.csv"}},
            {"id": "load", "tool": "write_table", "config": {"connection": "OTHER_URL", "table": "b", "mode": "replace"}, "inputs": {"rows": "read.rows"}},
        ]
        chain_project.pipeline("loader", yaml.safe_dump({"name": "loader", "steps": steps}))
        picker(chain_project)
        chain_project.chain("c", chain_text("loader", "picker"))

        assert load_chain(chain_project.root, "c").handoffs == ()

    def test_with_paths_matching_a_file_outside_the_pattern_is_no_hand_off(self, made: Any) -> None:
        picker(made, reading={"paths_matching": "out/*.csv", "file_column": "file"})
        made.chain("c", chain_text("maker", "picker"))

        assert load_chain(made.root, "c").handoffs == ()


def test_the_target_of_paths_from_is_any_file() -> None:
    (target,) = _targets({"paths_from": {"port": "paths", "column": "path"}}, Path("/project"))

    assert isinstance(target, Target) and target.anywhere and target.kind == "file"
    assert target.matches(Target("file", "x", "/elsewhere/deep/x.xlsx"))
    assert not target.matches(Target("table", "t", "TARGET_URL", None, "t"))
    assert _targets({"paths_from": {"column": "path"}}, Path("/project")) == []


@pytest.mark.parametrize(("tool", "extra"), [("read_csv", {}), ("read_excel", {"sheet": "Data"}), ("read_json", {})])
def test_each_reader_with_paths_from_reads_any_file(tmp_path: Path, tool: str, extra: dict[str, Any]) -> None:
    steps = [
        {"id": "list", "tool": "list_files", "config": {"patterns_from": "wanted"}, "inputs": {"wanted": "wanted.rows"}},
        {"id": "wanted", "tool": "list_to_rows", "config": {"values": ["out/*"], "column": "pattern"}},
        {"id": "read", "tool": tool, "config": {"paths_from": {"port": "paths", "column": "path"}, "file_column": "file", **extra}, "inputs": {"paths": "list.rows"}},
        {"id": "load", "tool": "write_table", "config": {"connection": "TARGET_URL", "table": "a", "mode": "replace"}, "inputs": {"rows": "read.rows"}},
    ]
    path = tmp_path / "p.yaml"
    path.write_bytes(yaml.safe_dump({"name": "p", "steps": steps}).encode())

    reads, _, unknown = touches(read_pipeline(path), tmp_path)

    assert unknown == ()
    assert [(touch.step, touch.target.shown) for touch in reads if touch.target.anywhere] == [
        ("list", "any file the patterns on port 'wanted' match"),
        ("read", "any file the paths on port 'paths' name"),
    ]

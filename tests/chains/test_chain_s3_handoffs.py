"""A chain whose pipelines write and read files in S3, named by 's3://bucket/key' addresses.

Loading a chain reads no object: the hand-offs come from the pipeline files alone.

The rules pinned here, each with its mirror:

- An address is a file target as written, never joined to the project folder; a local path is joined.
- A writer's address and a later reader's same address are a hand-off; the reader must run after the
  writer, and is refused, naming the writer, when it does not.
- A reader's pattern over the writer's address is a hand-off too; a different key is none.
- A template read from an address is read like any other file.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.chains import ChainError, load_chain
from dantron_etl.chains.handoffs import _targets

WRITTEN = "s3://example-bucket/out/2026-11/ledger.csv"


def chain_text(*members: str) -> str:
    lines = ["pipelines:"]
    for member in members:
        name, _, after = member.partition(":")
        lines.append(f"  - name: {name.strip()}")
        if after.strip():
            lines.append(f"    after: [{after.strip()}]")
    return "\n".join(lines) + "\n"


def writer(project: Any) -> None:
    project.source("inbox/a.csv")
    steps = [
        {"id": "read", "tool": "read_csv", "config": {"path": "inbox/a.csv"}},
        {"id": "write", "tool": "write_csv", "config": {"path": WRITTEN, "overwrite": True}, "inputs": {"rows": "read.rows"}},
    ]
    project.pipeline("maker", yaml.safe_dump({"name": "maker", "steps": steps}))


def reader(project: Any, read: dict[str, Any]) -> None:
    (project.root / "out").mkdir(exist_ok=True)
    steps = [
        {"id": "read", "tool": "read_csv", "config": {**read, "aws_profile": "reporting"}},
        {"id": "write", "tool": "write_csv", "config": {"path": "out/copy.csv", "overwrite": True}, "inputs": {"rows": "read.rows"}},
    ]
    project.pipeline("taker", yaml.safe_dump({"name": "taker", "steps": steps}))


def refused(root: Path) -> str:
    with pytest.raises(ChainError) as caught:
        load_chain(root, "c")
    return str(caught.value)


def test_an_address_is_a_file_as_written_and_a_local_path_is_joined_to_the_project() -> None:
    (target,) = _targets({"path": WRITTEN}, Path("/project"))
    assert (target.kind, target.where, target.shown) == ("file", WRITTEN, WRITTEN)
    (local,) = _targets({"path": "out/ledger.csv"}, Path("/project"))
    assert local.where != "out/ledger.csv" and local.where.endswith("ledger.csv") and local.shown == "out/ledger.csv"


class TestTheHandOff:
    def test_the_same_address_written_then_read_is_a_hand_off(self, chain_project: Any) -> None:
        writer(chain_project)
        reader(chain_project, {"path": WRITTEN})
        chain_project.chain("c", chain_text("maker", "taker: maker"))
        assert [(h.writer, h.reader, h.target.shown) for h in load_chain(chain_project.root, "c").handoffs] == [
            ("maker", "taker", WRITTEN)
        ]

    def test_reading_it_beside_the_writer_is_refused_naming_the_writer(self, chain_project: Any) -> None:
        writer(chain_project)
        reader(chain_project, {"path": WRITTEN})
        chain_project.chain("c", chain_text("maker", "taker"))
        message = refused(chain_project.root)
        assert f"taker reads {WRITTEN} (step read), which maker writes" in message

    def test_a_pattern_over_the_address_is_a_hand_off(self, chain_project: Any) -> None:
        writer(chain_project)
        reader(chain_project, {"paths_matching": "s3://example-bucket/out/2026-11/*.csv", "file_column": "file"})
        chain_project.chain("c", chain_text("maker", "taker"))
        assert "which maker writes" in refused(chain_project.root)

    def test_another_key_is_no_hand_off(self, chain_project: Any) -> None:
        writer(chain_project)
        reader(chain_project, {"path": "s3://example-bucket/out/2026-10/ledger.csv"})
        chain_project.chain("c", chain_text("maker", "taker"))
        assert load_chain(chain_project.root, "c").handoffs == ()

    @pytest.mark.parametrize(("read", "handed"), [("templates/report.xlsx", True), ("templates/other.xlsx", False)])
    def test_a_template_at_an_address_is_read_like_a_file(self, chain_project: Any, read: str, handed: bool) -> None:
        chain_project.source("inbox/a.csv")
        (chain_project.root / "out").mkdir()

        def book(name: str, config: dict[str, Any]) -> None:
            steps = [
                {"id": "read", "tool": "read_csv", "config": {"path": "inbox/a.csv"}},
                {"id": "book", "tool": "write_excel", "config": {**config, "sheets": [{"port": "rows", "sheet": "Data"}]}, "inputs": {"rows": "read.rows"}},
            ]
            chain_project.pipeline(name, yaml.safe_dump({"name": name, "steps": steps}))

        book("maker", {"path": "s3://example-bucket/templates/report.xlsx", "overwrite": True})
        book("taker", {"path": "out/r.xlsx", "overwrite": True, "template": f"s3://example-bucket/{read}"})
        chain_project.chain("c", chain_text("maker", "taker: maker"))
        found = [(h.writer, h.reader, h.target.shown) for h in load_chain(chain_project.root, "c").handoffs]
        assert found == ([("maker", "taker", "s3://example-bucket/templates/report.xlsx")] if handed else [])

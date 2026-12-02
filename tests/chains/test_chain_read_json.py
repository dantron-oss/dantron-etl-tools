"""How the chain check treats a read_json step: the file it reads is a hand-off, as read_csv's is.

The rules pinned here, each with its mirror:

- A read_json step with 'path' reads that file; one with 'paths_matching' reads what the pattern
  could match. Neither is a step whose target cannot be told.
- A pattern read meets a file another pipeline writes in its folder, and misses one written elsewhere.
"""

from pathlib import Path

import pytest

from dantron_etl import load_pipeline
from dantron_etl.chains.handoffs import Target, touches


@pytest.fixture
def in_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "out").mkdir()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _reads(config: dict[str, str], root: Path) -> list[Target]:
    steps = [
        {"id": "read", "tool": "read_json", "config": config},
        {"id": "save", "tool": "write_csv", "config": {"path": "out/a.csv"}, "inputs": {"rows": "read.rows"}},
    ]
    reads, _, unknown = touches(load_pipeline({"name": "p", "steps": steps}), root)
    assert unknown == ()
    return [touch.target for touch in reads]


def test_a_path_is_a_read_of_that_file(in_project: Path) -> None:
    (target,) = _reads({"path": "in/manifest.json", "key_column": "file"}, in_project)
    assert target.kind == "file" and target.shown == "in/manifest.json" and not target.pattern


def test_a_pattern_is_a_read_of_what_it_could_match(in_project: Path) -> None:
    (target,) = _reads({"paths_matching": "in/orders_*.json", "file_column": "file"}, in_project)
    assert target.pattern and target.shown == "in/orders_*.json"
    written_here = Target("file", "in/orders_2026-01.json", str(in_project / "in/orders_2026-01.json"))
    written_elsewhere = Target("file", "out/orders_2026-01.json", str(in_project / "out/orders_2026-01.json"))
    assert target.matches(written_here) and not target.matches(written_elsewhere)

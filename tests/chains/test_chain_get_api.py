"""How the chain check treats a get_api step: it reads from the web, not from the project.

The rules pinned here, each with its mirror:

- A get_api step is no read of a project file or table, and is not a step whose target cannot be
  told; a read_csv step beside it is a read of its file.
- A pipeline that only reads from the web needs no 'after' in a chain beside one that writes files.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl import load_pipeline
from dantron_etl.chains import load_chain
from dantron_etl.chains.handoffs import touches


def pipeline(*steps: dict[str, Any]) -> dict[str, Any]:
    return {"name": "rates", "steps": list(steps)}


API_STEP = {
    "id": "rates",
    "tool": "get_api",
    "config": {"url": "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json", "records_at": "observations"},
}
WRITE_STEP = {"id": "save", "tool": "write_csv", "config": {"path": "out/rates.csv"}, "inputs": {"rows": "rates.rows"}}


@pytest.fixture
def in_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "out").mkdir()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_a_get_api_step_reads_nothing_of_the_project(in_project: Path) -> None:
    reads, written, unknown = touches(load_pipeline(pipeline(API_STEP, WRITE_STEP)), in_project)
    assert reads == () and unknown == ()
    assert [touch.target.shown for touch in written] == ["out/rates.csv"]


def test_a_read_csv_step_beside_it_is_a_read_of_its_file(in_project: Path) -> None:
    read = {"id": "partners", "tool": "read_csv", "config": {"path": "in/partners.csv"}}
    joined = {"id": "both", "tool": "union", "config": {}, "inputs": {"top": "rates.rows", "bottom": "partners.rows"}}
    save = {**WRITE_STEP, "inputs": {"rows": "both.rows"}}
    reads, _, unknown = touches(load_pipeline(pipeline(API_STEP, read, joined, save)), in_project)
    assert [(touch.step, touch.target.shown) for touch in reads] == [("partners", "in/partners.csv")]
    assert unknown == ()


def test_a_web_reader_needs_no_after_beside_a_file_writer(chain_project: Any) -> None:
    chain_project.source("inbox/a.csv")
    chain_project.copy("maker", ["inbox/a.csv"], "out/a.csv")
    rates = pipeline(API_STEP, {**WRITE_STEP, "config": {"path": "out/rates.csv"}})
    chain_project.pipeline("rates", yaml.safe_dump(rates))
    chain_project.chain("c", "pipelines:\n  - name: maker\n  - name: rates\n")
    assert load_chain(chain_project.root, "c").handoffs == ()

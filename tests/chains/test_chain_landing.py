"""How the chain check treats a landing folder: get_api's land_to and replay_from, and land_files' folder.

The rules pinned here, each with its mirror:

- get_api's 'land_to' is a write of every file in its folder, and 'replay_from' a read of them;
  get_api with neither touches nothing. land_files' 'folder' is a write of every file in it, and its
  'manifest_to' a write of that one file; without manifest_to, the folder is all it writes.
- A pipeline that replays a landing, or reads a file or pattern inside a landed folder (read_json of
  the manifest, list_files of the files), is a hand-off from the pipeline that lands: run after it,
  the chain passes; run before it, or beside it, the chain is refused naming both pipelines.
- A read outside the landed folder is no hand-off. An 's3://' landing folder is matched as written.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl import load_pipeline
from dantron_etl.chains import ChainError, load_chain
from dantron_etl.chains.handoffs import touches

URL = "https://api.example.com/rates"


def get_api(step: str, **config: Any) -> list[dict[str, Any]]:
    """A get_api step and a write_csv step after it, so the step is not a dead end."""
    return [
        {"id": step, "tool": "get_api", "config": {"url": URL, "records_at": "data", **config}},
        {"id": f"{step}_save", "tool": "write_csv", "config": {"path": f"out/{step}.csv", "overwrite": True}, "inputs": {"rows": f"{step}.rows"}},
    ]


def land_files(folder: str, **config: Any) -> list[dict[str, Any]]:
    return [
        {"id": "list", "tool": "list_files", "config": {"paths_matching": "inbox/*.csv"}},
        {"id": "land", "tool": "land_files", "config": {"folder": folder, **config}, "inputs": {"files": "list.rows"}},
    ]


def read_json(path: str) -> list[dict[str, Any]]:
    return [
        {"id": "manifest", "tool": "read_json", "config": {"path": path, "key_column": "file"}},
        {"id": "manifest_save", "tool": "write_csv", "config": {"path": "out/manifest.csv", "overwrite": True}, "inputs": {"rows": "manifest.rows"}},
    ]


def pipeline(name: str, steps: list[dict[str, Any]]) -> str:
    return yaml.safe_dump({"name": name, "steps": steps}, sort_keys=False)


@pytest.fixture
def in_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "out").mkdir()
    monkeypatch.chdir(tmp_path)
    return tmp_path


class TestWhatAStepTouches:
    def test_land_to_writes_every_file_in_its_folder(self, in_project: Path) -> None:
        reads, written, unknown = touches(load_pipeline({"name": "p", "steps": get_api("rates", land_to="landed/2026-01")}), in_project)
        assert [(touch.step, touch.target.shown) for touch in written] == [("rates", "landed/2026-01/*"), ("rates_save", "out/rates.csv")]
        assert reads == () and unknown == ()

    def test_replay_from_reads_every_file_in_its_folder(self, in_project: Path) -> None:
        reads, written, _ = touches(load_pipeline({"name": "p", "steps": get_api("rates", replay_from="landed/2026-01")}), in_project)
        assert [(touch.step, touch.target.shown) for touch in reads] == [("rates", "landed/2026-01/*")]
        assert [touch.target.shown for touch in written] == ["out/rates.csv"]

    def test_get_api_without_a_landing_touches_nothing(self, in_project: Path) -> None:
        reads, written, unknown = touches(load_pipeline({"name": "p", "steps": get_api("rates")}), in_project)
        assert reads == () and unknown == () and [touch.step for touch in written] == ["rates_save"]

    def test_land_files_writes_every_file_in_its_folder(self, in_project: Path) -> None:
        reads, written, unknown = touches(load_pipeline({"name": "p", "steps": land_files("landed/files")}), in_project)
        assert [(touch.step, touch.target.shown) for touch in written] == [("land", "landed/files/*")]
        assert [touch.step for touch in reads] == ["list"] and unknown == ()

    def test_land_files_manifest_to_is_one_more_file_it_writes(self, in_project: Path) -> None:
        steps = land_files("delivery", manifest_to="records/delivery.json")
        _, written, _ = touches(load_pipeline({"name": "p", "steps": steps}), in_project)
        assert [(touch.step, touch.target.shown) for touch in written] == [("land", "delivery/*"), ("land", "records/delivery.json")]

    def test_an_s3_landing_folder_is_matched_as_written(self, in_project: Path) -> None:
        _, written, _ = touches(load_pipeline({"name": "p", "steps": land_files("s3://example-bucket/landed")}), in_project)
        assert [touch.target.shown for touch in written] == ["s3://example-bucket/landed/*"]


def landing_chain(chain_project: Any, lander: list[dict[str, Any]], reader: list[dict[str, Any]], order: str) -> Any:
    chain_project.source("inbox/a.csv")
    (chain_project.root / "out").mkdir(exist_ok=True)
    chain_project.pipeline("lands", pipeline("lands", lander))
    chain_project.pipeline("reads", pipeline("reads", reader))
    chain_project.chain("c", order)
    return chain_project


RIGHT = "pipelines:\n  - name: lands\n  - name: reads\n    after: [lands]\n"
BACKWARDS = "pipelines:\n  - name: reads\n  - name: lands\n    after: [reads]\n"
BESIDE = "pipelines:\n  - name: lands\n  - name: reads\n"

CASES = {
    "replay": (get_api("rates", land_to="landed/2026-01"), get_api("again", replay_from="landed/2026-01")),
    "manifest": (land_files("landed/files"), read_json("landed/files/manifest.json")),
    "pattern": (
        land_files("landed/files"),
        [
            {"id": "listed", "tool": "list_files", "config": {"paths_matching": "landed/files/*.csv"}},
            {"id": "listed_save", "tool": "write_csv", "config": {"path": "out/listed.csv", "overwrite": True}, "inputs": {"rows": "listed.rows"}},
        ],
    ),
    "s3": (land_files("s3://example-bucket/landed"), read_json("s3://example-bucket/landed/manifest.json")),
    "manifest_to": (land_files("delivery", manifest_to="records/delivery.json"), read_json("records/delivery.json")),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_reading_after_the_landing_passes(chain_project: Any, case: str) -> None:
    lander, reader = CASES[case]
    landing_chain(chain_project, lander, reader, RIGHT)
    handoffs = load_chain(chain_project.root, "c").handoffs
    assert [(handoff.writer, handoff.reader) for handoff in handoffs] == [("lands", "reads")]


@pytest.mark.parametrize("case", sorted(CASES))
@pytest.mark.parametrize(("order", "said"), [(BACKWARDS, "Reverse the order"), (BESIDE, "Add lands to reads's 'after'")])
def test_reading_before_or_beside_the_landing_is_refused_naming_both(chain_project: Any, case: str, order: str, said: str) -> None:
    lander, reader = CASES[case]
    landing_chain(chain_project, lander, reader, order)
    with pytest.raises(ChainError) as caught:
        load_chain(chain_project.root, "c")
    message = str(caught.value)
    assert "reads reads" in message and "which lands writes" in message and said in message


def test_a_read_outside_the_landed_folder_is_no_handoff(chain_project: Any) -> None:
    chain_project.source("landed/other/manifest.json")
    landing_chain(chain_project, land_files("landed/files"), read_json("landed/other/manifest.json"), BESIDE)
    assert load_chain(chain_project.root, "c").handoffs == ()

"""How a chain counts a step with 'reads_under': it reads every file under those folders, and nothing else.

The rules pinned here, each with its mirror:

- list_files with 'patterns_from' and 'reads_under' touches one pattern per folder, '<folder>/*', shown
  as "any file under inbox/ (patterns on port 'plan')"; a reader with 'paths_from' the same, shown
  "(paths on port ...)". An 's3://' folder is matched as written. Without 'reads_under', the step
  still reads any file.
- The pattern takes in files in folders below the folder, and not a folder whose name only starts
  the same.
- Two pipelines that each list their own folder and land the files in their own landing folder: with
  'reads_under' neither reads what the other writes, so the chain loads with 'after:' and without
  it, with no hand-off. Without 'reads_under' the same pair is refused even with 'after:'.
- When one reads under the other's landing folder (the folder itself, a folder below it, or a folder
  above it), it is a hand-off: run after it, the chain loads and shows it; beside it, or before it,
  the chain is refused naming both pipelines.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.chains import ChainError, load_chain
from dantron_etl.chains.handoffs import Target, _targets


def test_each_folder_is_every_file_under_it() -> None:
    root = Path("/project")
    found = _targets({"patterns_from": "plan", "reads_under": ["inbox/", "s3://example-bucket/archive"]}, root)

    assert [target.shown for target in found] == [
        "any file under inbox/ (patterns on port 'plan')",
        "any file under s3://example-bucket/archive/ (patterns on port 'plan')",
    ]
    assert all(target.pattern and not target.anywhere for target in found)
    assert found[1].where == "s3://example-bucket/archive/*"


def test_a_reader_s_paths_from_is_shown_by_its_paths() -> None:
    (target,) = _targets({"paths_from": {"port": "paths", "column": "path"}, "reads_under": ["inbox"]}, Path("/project"))

    assert target.shown == "any file under inbox/ (paths on port 'paths')" and not target.anywhere


@pytest.mark.parametrize("config", [{"patterns_from": "plan"}, {"paths_from": {"port": "paths", "column": "path"}}])
def test_without_reads_under_it_is_still_any_file(config: dict[str, Any]) -> None:
    (target,) = _targets(config, Path("/project"))

    assert target.anywhere


def test_the_pattern_takes_in_folders_below_and_not_a_lookalike(tmp_path: Path) -> None:
    (under,) = _targets({"patterns_from": "plan", "reads_under": ["inbox/"]}, tmp_path)

    def file(name: str) -> Target:
        return Target("file", name, str(tmp_path / name))

    assert under.matches(file("inbox/a.csv")) and under.matches(file("inbox/2026/01/a.csv"))
    assert not under.matches(file("inbox2/a.csv")) and not under.matches(file("a.csv"))


def chain_text(*members: str) -> str:
    lines = ["pipelines:"]
    for member in members:
        name, _, after = member.partition(":")
        lines.append(f"  - name: {name.strip()}")
        if after.strip():
            lines.append(f"    after: [{after.strip()}]")
    return "\n".join(lines) + "\n"


def copier(project: Any, name: str, reads_under: list[str] | None, landing: str) -> None:
    """A pipeline that reads its pattern plan, lists the files and lands them in its own folder."""
    project.source(f"plans/{name}.csv")
    listing: dict[str, Any] = {"patterns_from": "plan"}
    if reads_under is not None:
        listing["reads_under"] = reads_under
    steps = [
        {"id": "plan", "tool": "read_csv", "config": {"path": f"plans/{name}.csv"}},
        {"id": "files", "tool": "list_files", "config": listing, "inputs": {"plan": "plan.rows"}},
        {"id": "land", "tool": "land_files", "config": {"folder": landing}, "inputs": {"files": "files.rows"}},
    ]
    project.pipeline(name, yaml.safe_dump({"name": name, "steps": steps}, sort_keys=False))


def refused(root: Path) -> str:
    with pytest.raises(ChainError) as caught:
        load_chain(root, "c")
    return str(caught.value)


class TestTwoCopiers:
    @pytest.mark.parametrize("order", [("first", "second"), ("first", "second: first")], ids=["beside", "after"])
    def test_each_under_its_own_folder_loads_with_no_hand_off(self, chain_project: Any, order: tuple[str, ...]) -> None:
        copier(chain_project, "first", ["inbox/first/"], "landed/first")
        copier(chain_project, "second", ["inbox/second/"], "landed/second")
        chain_project.chain("c", chain_text(*order))

        assert load_chain(chain_project.root, "c").handoffs == ()

    def test_without_reads_under_the_pair_is_refused_even_with_after(self, chain_project: Any) -> None:
        copier(chain_project, "first", None, "landed/first")
        copier(chain_project, "second", None, "landed/second")
        chain_project.chain("c", chain_text("first", "second: first"))

        message = refused(chain_project.root)

        assert "first reads any file the patterns on port 'plan' match (step files), which second writes" in message

    @pytest.mark.parametrize("folder", ["landed/first/", "landed/first/2026", "landed"])
    def test_reading_under_the_other_s_landing_after_it_is_a_hand_off(self, chain_project: Any, folder: str) -> None:
        copier(chain_project, "first", ["inbox/first/"], "landed/first")
        copier(chain_project, "second", [folder], "out/second")
        chain_project.chain("c", chain_text("first", "second: first"))

        handoffs = load_chain(chain_project.root, "c").handoffs

        shown = folder.rstrip("/") + "/"
        assert [(h.writer, h.reader, h.target.shown) for h in handoffs] == [
            ("first", "second", f"any file under {shown} (patterns on port 'plan')")
        ]

    @pytest.mark.parametrize(
        ("order", "said"),
        [(("first", "second"), "Add first to second's 'after'"), (("second", "first: second"), "Reverse the order")],
        ids=["beside", "before"],
    )
    def test_reading_under_the_other_s_landing_beside_or_before_it_is_refused(
        self, chain_project: Any, order: tuple[str, ...], said: str
    ) -> None:
        copier(chain_project, "first", ["inbox/first/"], "landed/first")
        copier(chain_project, "second", ["landed/first/"], "out/second")
        chain_project.chain("c", chain_text(*order))

        message = refused(chain_project.root)

        assert "second reads any file under landed/first/ (patterns on port 'plan') (step files), which first writes" in message
        assert said in message

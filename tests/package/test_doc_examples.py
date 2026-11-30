"""The code examples in README.md, MANUAL.md and docs/ work as a reader would copy them.

- A block fenced ``yaml`` is a whole pipeline file: the loader must accept it.
- A block fenced ``yaml fragment`` is part of one (a list of steps, an ``inputs:`` map, a settings
  file). It must still parse as YAML.
- A block fenced ``yaml chain`` is a whole chain file: the chain reader must accept it.
- A block fenced ``yaml project`` is a whole ``etl-project.yaml``: the project must load, and every
  action in it must read without a problem.
- A block fenced ``python`` must compile, and every name it uses must be imported or defined in
  the block (a missing import is the commonest way a copied example fails). A block fenced ``python fragment`` continues an earlier one, so only compiling is
  required.

Examples that fail today are marked ``xfail(strict=True)`` with the reason. When the docs are fixed
the mark starts failing, and is removed then.

A whole pipeline is loaded in an empty folder holding an ``output/`` folder, so an example may write
to ``output/...`` as the scaffold's pipeline does. docs/design/ holds notes, not examples, and is
not checked.
"""

import ast
import builtins
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl.paths import project_root
from dantron_etl import load_pipeline
from dantron_etl.chains.chain_file import parse_chain

PROJECT_ROOT = project_root(__file__)
DOCS = PROJECT_ROOT / "docs"
DOCUMENTS = (
    PROJECT_ROOT / "README.md",
    PROJECT_ROOT / "src" / "dantron_etl" / "MANUAL.md",
    *sorted(path for path in DOCS.rglob("*.md") if "design" not in path.relative_to(DOCS).parts),
)
_FENCE = re.compile(r"^```(?P<info>[^\n`]*)\n(?P<body>.*?)^```\s*$", re.MULTILINE | re.DOTALL)

# Blocks that fail today, by "<file> <language> #<n>" (n counts that language's blocks in that file,
# from 0). Each needs a docs change, not a test change.
_FAILING_TODAY: dict[str, str] = {}


def _blocks() -> list[tuple[str, str, str, str]]:
    """(id, language, kind, body) for every ``yaml`` and ``python`` block in the docs.

    The kind is ``fragment``, ``chain``, ``project`` or ``whole``, from the word after the language.
    """
    found: list[tuple[str, str, str, str]] = []
    for document in DOCUMENTS:
        counts: dict[str, int] = {}
        for match in _FENCE.finditer(document.read_text(encoding="utf8")):
            words = match["info"].split()
            if not words or words[0] not in ("yaml", "python"):
                continue
            language = words[0]
            number = counts.get(language, 0)
            counts[language] = number + 1
            name = document.relative_to(PROJECT_ROOT).as_posix() if document.is_relative_to(DOCS) else document.name
            kind = next((word for word in ("fragment", "chain", "project") if word in words[1:]), "whole")
            found.append((f"{name} {language} #{number}", language, kind, match["body"]))
    return found


def _params(language: str) -> list[Any]:
    return [
        pytest.param(
            kind,
            body,
            id=block_id,
            marks=[pytest.mark.xfail(strict=True, reason=_FAILING_TODAY[block_id])] if block_id in _FAILING_TODAY else [],
        )
        for block_id, block_language, kind, body in _blocks()
        if block_language == language
    ]


def _bound_names(tree: ast.AST) -> set[str]:
    """Names the block itself imports, assigns, or defines as a function, a class or an argument."""
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            bound.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
    return bound


@pytest.mark.parametrize(("kind", "body"), _params("yaml"))
def test_a_yaml_example_loads_as_a_pipeline_or_is_marked_a_fragment(
    kind: str, body: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = yaml.safe_load(body)
    if kind == "fragment":
        return
    if kind == "chain":
        parse_chain(document, "example", Path("chains/example.yaml"))
        return
    if kind == "project":
        _check_project(body, document, tmp_path)
        return
    assert isinstance(document, dict) and "steps" in document, (
        "not a whole pipeline file; fence it as `yaml fragment` if it is meant as a part of one"
    )
    (tmp_path / "output").mkdir()
    monkeypatch.chdir(tmp_path)
    load_pipeline(document)


def _check_project(body: str, document: Any, root: Path) -> None:
    """Load ``body`` as a project's settings, with a one-pipeline chain file for each chain an action names."""
    from dantron_etl.viewer.project import load_project

    assert isinstance(document, dict), "a project settings file is a mapping of settings"
    (root / "pipelines").mkdir()
    (root / "chains").mkdir()
    for action in (document.get("actions") or {}).values():
        if isinstance(action, dict) and isinstance(action.get("chain"), str):
            (root / "chains" / f"{action['chain']}.yaml").write_text("pipelines:\n  - name: one\n", encoding="utf8")
    (root / "etl-project.yaml").write_text(body, encoding="utf8")
    project = load_project(root)
    problems = {name: action.problem for name, action in project.actions.items() if action.problem}
    assert not problems, problems


@pytest.mark.parametrize(("kind", "body"), _params("python"))
def test_a_python_example_compiles_and_imports_what_it_uses(kind: str, body: str) -> None:
    tree = ast.parse(body)
    if kind == "fragment":
        return
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    unbound = sorted(used - _bound_names(tree) - set(dir(builtins)) - {"__file__", "__name__"})
    assert not unbound, f"the example uses {unbound} but never imports or defines them"


def test_the_examples_are_found() -> None:
    """Guard against the fence pattern quietly matching nothing, and against a stale entry in the list."""
    found = {block_id for block_id, *_ in _blocks()}
    assert any(block_id.startswith("README.md yaml") for block_id in found)
    assert any(block_id.startswith("MANUAL.md python") for block_id in found)
    assert any(block_id.startswith("docs/cookbook.md yaml") for block_id in found)
    assert any(kind == "chain" for _, _, kind, _ in _blocks())
    assert any(kind == "project" for _, _, kind, _ in _blocks())
    stale = sorted(set(_FAILING_TODAY) - found)
    assert not stale, f"_FAILING_TODAY names blocks that no longer exist: {stale}"

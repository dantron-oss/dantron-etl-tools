"""Which environment variables a pipeline or a chain reads, and whether each is set here. Names only.

The viewer shows this beside the run buttons, so a variable that is not set is seen before a run
stops on it. The names come from the pipeline files as written: nothing is loaded and no project
code runs to draw a page. A name written with a rule, such as ``${rules.database}``, is shown as
written, because its value is only known when the pipeline loads.

A value is never read for the page. Only whether the variable is set.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .assets import escape as _e
from .project import PipelineEntry, Project
from .project_settings import ProjectError, read_yaml

__all__ = ["Needed", "chain_needs", "environment_panel", "pipeline_needs"]

#: A name that holds this is written with a rule, and is known only when the pipeline loads.
_RULE_MARK = "${"


@dataclass(frozen=True)
class Needed:
    """The variables the steps name: the plain names, and those written with a rule, as written."""

    names: tuple[str, ...] = ()
    by_rule: tuple[str, ...] = ()


def _step_settings(entry: PipelineEntry) -> list[Any]:
    """Each step's settings as the pipeline file writes them. Nothing when the file cannot be read."""
    if entry.problem:
        return []
    try:
        document = read_yaml(entry.path)
    except ProjectError:
        return []
    steps = document.get("steps") if isinstance(document, Mapping) else None
    if not isinstance(steps, list):
        return []
    return [step.get("config") for step in steps if isinstance(step, Mapping)]


def _needed(settings: Iterable[Any]) -> Needed:
    from ..scheduling.needs import named_variables

    found = named_variables(settings)
    return Needed(
        names=tuple(name for name in found if _RULE_MARK not in name),
        by_rule=tuple(name for name in found if _RULE_MARK in name),
    )


def pipeline_needs(entry: PipelineEntry) -> Needed:
    """The environment variables one pipeline's steps name."""
    return _needed(_step_settings(entry))


def chain_needs(project: Project, name: str) -> Needed:
    """The environment variables the steps of every pipeline in chain ``name`` name. Nothing when it cannot be read."""
    from ..chains import ChainError
    from ..chains.chain_file import read_chain_file

    try:
        chain = read_chain_file(project.chains[name])
    except ChainError:
        return Needed()
    settings: list[Any] = []
    for member in chain.members:
        entry = project.pipelines.get(member.name)
        if entry is not None:
            settings += _step_settings(entry)
    return _needed(settings)


def environment_panel(
    needed: Needed,
    from_file: Collection[str] = (),
    file_shown: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """The list beside the run buttons: each variable the steps read, set or not set. Nothing when they read none.

    ``from_file`` names the variables the env file set, called ``file_shown`` in the settings. A
    variable not set is marked, and said again in one line, so it is seen before a run is started.
    """
    if not needed.names and not needed.by_rule:
        return ""
    environ = os.environ if environ is None else environ
    items = []
    missing = []
    for name in needed.names:
        here = name in environ
        if not here:
            missing.append(name)
        said = "set" if here else "not set"
        if here and name in from_file and file_shown:
            said = f"set from {file_shown}"
        items.append(
            f'<li class="{"set" if here else "missing"}" data-variable="{_e(name)}" data-set="{1 if here else 0}">'
            f"<code>{_e(name)}</code> {_e(said)}</li>"
        )
    for written in needed.by_rule:
        items.append(
            f'<li class="by-rule" data-variable="{_e(written)}" data-set="">'
            f"<code>{_e(written)}</code> named by a rule: checked when the run starts</li>"
        )
    warning = ""
    if missing:
        where = f", or add {'it' if len(missing) == 1 else 'them'} to {file_shown} and start the viewer again" if file_shown else ""
        warning = (
            f'<p class="missing-said">Not set: {_e(", ".join(missing))}. A step that reads '
            f"{'it' if len(missing) == 1 else 'one'} stops. Set {'it' if len(missing) == 1 else 'them'} before "
            f"you start the viewer{_e(where)}.</p>"
        )
    return (
        f'<div class="environment" data-missing="{len(missing)}"><p>Environment variables its steps read:</p>'
        f'<ul>{"".join(items)}</ul>{warning}</div>'
    )

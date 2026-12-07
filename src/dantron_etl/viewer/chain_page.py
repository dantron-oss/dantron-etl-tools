"""A chain's page: its pipelines as boxes, the order as lines, and a form to check and run it.

The page shows no rows. Each box opens that pipeline's own page, where its steps and rows are. When
the chain has run, each box says how its pipeline did in the chain's latest run. Drawing the page
loads the chain's pipelines, the way checking it does, and runs nothing.

Below the graph is a form with one field per parameter. **Check** shows what a run with those values
would do and runs nothing. **Real run** lists every write, asks for the chain's name to be typed, and
runs the chain the way the command does (chain_web.py). A chain that a project action names has no
real run here: the page links to the action instead.

Why: docs/design/chains.md#the-chains-page-draws-the-chain-and-runs-it
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..chains import ChainError, ChainPlan, ChainRun, chain_runs, load_chain
from ..chains.plan import SET_WHEN_RUN_STARTS
from ..cli import COMMAND
from ..chains.chain_file import read_chain_file, run_order
from .assets import escape as _e
from .assets import page, page_data
from .chain_web import Field, action_for, action_sentence, fields, live_state
from .environment import chain_needs, environment_panel
from .live import RUNNING, STOPPED
from .project import Project
from .runs import latest, project_runs

__all__ = ["chain_page"]

BOX_W, BOX_H, COL_W, ROW_H, PAD = 210, 66, 400, 96, 24
#: How many files a line's label names before it gives a count instead.
LABEL_NAMES = 1


@dataclass(frozen=True)
class _Box:
    name: str
    title: str
    after: tuple[str, ...]


def chain_page(
    project: Project,
    name: str,
    running: bool = False,
    from_file: Collection[str] = (),
    file_shown: str | None = None,
) -> str:
    """The page for one chain of ``project``: its graph, its form, its values, its hand-offs and its last run.

    ``running`` says a run started from this page is going, so the page follows it as it loads. A run
    started anywhere else on this computer, such as from the command line, is followed too.
    ``from_file`` names the variables the project's env file set, called ``file_shown`` in the settings.
    """
    entry = project.chains[name]
    live = live_state(project, name)
    running = running or (live is not None and live["state"] == RUNNING)
    plan: ChainPlan | None = None
    refusal: str | None = None
    try:
        plan = load_chain(project, name)
    except ChainError as error:
        refusal = str(error)
    boxes, order = _boxes(project, name, plan)
    runs = chain_runs(project, name, limit=1)
    last = runs[0] if runs else None
    title = plan.title if plan else entry.title
    return page(
        "chain",
        scripts=("runbar", "live", "chainrun", "pan"),
        title=_e(title),
        name=_e(name),
        path=_e(_shown(project, entry.path)),
        refusal=f'<pre class="message">{_e(refusal)}</pre>' if refusal else "",
        graph=_graph(boxes, order, plan, last, live) if boxes else "",
        values=_values(plan),
        last=_last(project, last),
        handoffs=_handoffs(plan),
        runner=_runner(project, name, running, environment_panel(chain_needs(project, name), from_file, file_shown))
        + _live_box(name, live),
        pagedata=page_data({"chain": name, "pipelines": list(order)}),
    )


def _runner(project: Project, name: str, running: bool, environment: str = "") -> str:
    """The form, the Check and Real run buttons, the variables its pipelines read, where answers go, and the hint.

    A chain an action names keeps its form and Check, and says to start it from the action.
    """
    found = fields(project, name)
    if found is None:
        return ""
    action = action_for(project, name)
    inputs = "".join(_field(one) for one in found)
    form = f'<form class="params">{inputs}</form>' if inputs else ""
    check = '<button type="button" class="btn primary" data-chain-act="check">Check</button>'
    if action is not None:
        buttons = f'<p class="buttons">{check}</p><p class="by-action">{action_sentence(action, link=True)}</p>'
        hint = ""
    else:
        buttons = (
            f'<p class="buttons">{check}'
            '<button type="button" class="btn real" data-chain-act="real">Real run&hellip;</button></p>'
        )
        hint = (
            f'<p class="hint">Or in a terminal, in the project folder: <code>{_e(f"{COMMAND} run {name} --write")}'
            "</code>. Without <code>--write</code> it shows the plan and runs nothing.</p>"
        )
    return (
        f'<section class="chainrun" data-chain="{_e(name)}" data-running="{1 if running else 0}">'
        '<h2>Check or run</h2><p class="hint">Check shows what a run with these values would do, and runs '
        f"nothing.</p>{form}{buttons}{environment}"
        '<div class="plan" aria-live="polite"></div><p class="state" aria-live="polite"></p>'
        f'<ol class="lines"></ol></section>{hint}'
    )


def _field(one: Field) -> str:
    """One parameter's field, by the kind of its default. Every field sends text."""
    label = f"<span>{_e(one.name)}</span>"
    common = f'name="{_e(one.name)}" data-param="{_e(one.name)}" data-default="{_e(one.default)}"'
    if one.kind == "checkbox":
        checked = " checked" if one.default == "true" else ""
        control = f'<input type="checkbox" {common} data-kind="checkbox"{checked}>'
    elif one.kind == "date":
        control = f'<input type="date" {common} data-kind="date" value="{_e(one.default)}">'
    else:
        placeholder = ' placeholder="A;B"' if one.kind == "list" else ""
        control = f'<input type="text" {common} data-kind="{_e(one.kind)}" value="{_e(one.default)}"{placeholder}>'
    note = '<small>values between semicolons, A;B</small>' if one.kind == "list" else ""
    return f'<label class="param">{label}{control}{note}</label>'


def _shown(project: Project, path: Any) -> str:
    try:
        return path.relative_to(project.root).as_posix()
    except ValueError:
        return str(path)


def _boxes(project: Project, name: str, plan: ChainPlan | None) -> tuple[dict[str, _Box], tuple[str, ...]]:
    """The boxes to draw: from the checked plan, or from the chain file alone when it was refused."""
    if plan is not None:
        boxes = {one: _Box(one, member.title, member.after) for one, member in plan.members.items()}
        return boxes, plan.order
    try:
        chain = read_chain_file(project.chains[name])
        order = run_order(chain.members, name)
    except ChainError:
        return {}, ()
    titles = {one: entry.title for one, entry in project.pipelines.items()}
    boxes = {member.name: _Box(member.name, titles.get(member.name, member.name), member.after) for member in chain.members}
    return boxes, order


def _depths(boxes: Mapping[str, _Box], order: Sequence[str]) -> dict[str, int]:
    """Each pipeline's column: one more than the furthest column of what it runs after."""
    depth: dict[str, int] = {}
    for one in order:
        depth[one] = 1 + max((depth[before] for before in boxes[one].after), default=-1)
    return depth


def _graph(
    boxes: Mapping[str, _Box],
    order: Sequence[str],
    plan: ChainPlan | None,
    last: ChainRun | None,
    live: Mapping[str, Any] | None = None,
) -> str:
    depth = _depths(boxes, order)
    rows: dict[int, int] = {}
    place: dict[str, tuple[int, int]] = {}
    for one in order:
        row = rows.get(depth[one], 0)
        rows[depth[one]] = row + 1
        place[one] = (PAD + depth[one] * COL_W, PAD + row * ROW_H)
    width = PAD * 2 + (max(depth.values()) * COL_W) + BOX_W
    height = PAD * 2 + (max(rows.values()) - 1) * ROW_H + BOX_H
    edges = [_edge(before, one, place, plan) for one in order for before in boxes[one].after]
    # While a run goes, or when one stopped without saving, each box says what its pipeline is doing in it.
    shown = live if live is not None and live["state"] in (RUNNING, STOPPED) else None
    now = {str(one["pipeline"]): one for one in shown["members"]} if shown else {}
    nodes = [_node(boxes[one], place[one], last, now.get(one)) for one in order]
    return (
        f'<svg class="chain-graph" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'role="img" aria-label="The pipelines of this chain and the order they run in">'
        f'<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
        f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z"/></marker></defs>'
        f"{''.join(edges)}{''.join(nodes)}</svg>"
    )


def _edge(before: str, one: str, place: Mapping[str, tuple[int, int]], plan: ChainPlan | None) -> str:
    (x1, y1), (x2, y2) = place[before], place[one]
    start_x, start_y, end_x, end_y = x1 + BOX_W, y1 + BOX_H / 2, x2, y2 + BOX_H / 2
    bend = (end_x - start_x) / 2
    path = f"M{start_x},{start_y} C{start_x + bend},{start_y} {end_x - bend},{end_y} {end_x - 2},{end_y}"
    passed = [plan.shown(handoff.target.shown) for handoff in plan.handoffs_between(before, one)] if plan else []
    passed = list(dict.fromkeys(passed))
    kind = "passes" if passed else "order"
    if not passed:
        label, full = "order only", f"{one} runs after {before}; no file or table passes between them"
    elif len(passed) <= LABEL_NAMES:
        label, full = passed[0], f"{before} writes {passed[0]}, which {one} reads"
    else:
        label, full = f"{len(passed)} files and tables", f"{before} writes, and {one} reads: " + ", ".join(passed)
    mid_x, mid_y = (start_x + end_x) / 2, (start_y + end_y) / 2 - 6
    return (
        f'<g class="edge {kind}" data-from="{_e(before)}" data-to="{_e(one)}"><title>{_e(full)}</title>'
        f'<path d="{path}" marker-end="url(#arrow)"/>'
        f'<text class="elab" x="{mid_x}" y="{mid_y}" text-anchor="middle">{_e(_short(label, 30))}</text></g>'
    )


def _short(text: str, most: int = 34) -> str:
    return text if len(text) <= most else "…" + text[-(most - 1) :]


def _node(box: _Box, at: tuple[int, int], last: ChainRun | None, live: Mapping[str, Any] | None = None) -> str:
    x, y = at
    outcome, said = "never", "not run in a chain yet"
    if last is not None:
        result = last.member(box.name) if box.name in {m.pipeline for m in last.members} else None
        if result is not None:
            outcome = result.outcome.replace(" ", "-")
            said = result.outcome if result.outcome != "finished" else f"finished {_when(result.finished)}"
    marked = ""
    if live is not None:
        marked = f" live-{str(live['state']).replace(' ', '-')}"
        said = str(live["label"])
    return (
        f'<a href="/{_e(box.name)}/" class="node {_e(outcome)}{_e(marked)}" data-pipeline="{_e(box.name)}" '
        f'data-outcome="{_e(outcome)}"><title>{_e(box.title)}: {_e(said)}</title>'
        f'<rect x="{x}" y="{y}" width="{BOX_W}" height="{BOX_H}" rx="8"/>'
        f'<text class="ntitle" x="{x + 12}" y="{y + 24}">{_e(_short(box.title, 26))}</text>'
        f'<text class="nname" x="{x + 12}" y="{y + 41}">{_e(_short(box.name, 30) if box.title != box.name else "")}</text>'
        f'<text class="nstate" x="{x + 12}" y="{y + 57}">{_e(said)}</text></a>'
    )


def _live_box(name: str, live: Mapping[str, Any] | None) -> str:
    """What the chain's latest run is doing, or how it ended, and for each pipeline running now the step
    it is on and each step that has ended, with its rows in and out. live.js keeps it up to date."""
    if live is None:
        return f'<section class="livechain" data-live-chain="{_e(name)}" hidden><p class="liveline"></p></section>'
    parts = []
    for member in live["members"]:
        if member["state"] != RUNNING or not member["line"]:
            continue
        items = "".join(
            f'<li class="live-{_e(one["state"])}" data-step="{_e(one["step"])}">{_e(one["step"])}'
            f'{": " + _e(one["counts"]) if one["counts"] else ""}{" (running)" if one["state"] == RUNNING else ""}</li>'
            for one in member["steps"]
            if one["state"] != "waiting"
        )
        parts.append(
            f'<div class="livemember" data-pipeline="{_e(member["pipeline"])}"><p>{_e(member["line"])}</p>'
            f'<ol class="livesteps">{items}</ol></div>'
        )
    saved = (
        f' Saved to <code class="livesaved">{_e(live["saved_to"])}</code>.'
        if live["state"] != RUNNING and live["saved_to"]
        else ""
    )
    return (
        f'<section class="livechain" data-live-chain="{_e(name)}" data-state="{_e(live["state"])}">'
        f'<p class="liveline">{_e(live["line"])}{saved}</p>{"".join(parts)}</section>'
    )


def _when(text: str | None) -> str:
    return text[:16].replace("T", " ") if text else ""


def _values(plan: ChainPlan | None) -> str:
    """The parameters, then the values taken from a pipeline and those worked out, each with who uses it.

    Only parameters are in the form. A value taken from a pipeline says where it is taken from; a
    derived value shows its expression. Neither can be given a value here. The checks follow, each
    with its expression and message.
    """
    if plan is None or not (plan.values or plan.taken or plan.derived or plan.chain.checks):
        return ""
    rows = []
    for key, value in plan.values.items():
        users = plan.users(key)
        replaced = [
            f"{one}'s own setting says {member.replaced[key]}"
            for one, member in plan.members.items()
            if key in member.replaced
        ]
        note = f'<p class="note">Replaces: {_e("; ".join(replaced))}</p>' if replaced else ""
        rows.append(f"<tr><td><code>{_e(key)}</code></td><td>{_e(value)}{note}</td><td>{_e(', '.join(users))}</td></tr>")
    for key, value in plan.taken.items():
        rule = plan.chain.from_pipelines[key]
        said = f"{rule.described()}; checked with {value}"
        rows.append(
            f'<tr class="taken" data-value="{_e(key)}"><td><code>{_e(key)}</code></td><td>{_e(said)}</td>'
            f"<td>{_e(', '.join(plan.users(key)))}</td></tr>"
        )
    for key, value in plan.derived.items():
        expression = plan.chain.derived[key].expression
        # A value from run_started() is not known until the run starts: never show the moment of the plan.
        value = SET_WHEN_RUN_STARTS if plan.set_when_run_starts(key) else value
        rows.append(
            f'<tr class="derived" data-value="{_e(key)}"><td><code>{_e(key)}</code></td><td>{_e(value)}'
            f'<p class="note">worked out from <code>{_e(expression)}</code></p></td>'
            f"<td>{_e(plan.used_by_text(key).removeprefix('used by '))}</td></tr>"
        )
    table = (
        "<section><h2>Parameters</h2><p class=\"hint\">The default values in the chain file. To check or run "
        "with another value, change it in the form above, or give <code>--set name=value</code> in a terminal. "
        "A value taken from a pipeline, or worked out, follows from the others and is not in the form.</p>"
        "<table><thead><tr><th>Parameter</th><th>Value</th>"
        f"<th>Used by</th></tr></thead><tbody>{''.join(rows)}</tbody></table></section>"
    ) if rows else ""
    return table + _checks(plan)


def _checks(plan: ChainPlan) -> str:
    """The chain's checks: each name, its expression, the message it gives when false, and that it passes."""
    if not plan.chain.checks:
        return ""
    rows = "".join(
        f'<tr class="check" data-check="{_e(key)}"><td><code>{_e(key)}</code></td><td><code>{_e(one.expression)}'
        f'</code><p class="note">When false: {_e(one.message)}</p></td><td>{_e(plan.check_said(key))}</td></tr>'
        for key, one in plan.chain.checks.items()
    )
    return (
        "<section><h2>Checks</h2><p class=\"hint\">Each must be true for the chain to run. A check that is false "
        "refuses the chain, with its message, before anything runs.</p><table><thead><tr><th>Check</th>"
        f"<th>Must be true</th><th>Now</th></tr></thead><tbody>{rows}</tbody></table></section>"
    )


def _last(project: Project, last: ChainRun | None) -> str:
    if last is None:
        return '<section><h2>Last run</h2><p class="hint">This chain has not been run yet.</p></section>'
    rows = []
    for result in last.members:
        note = ""
        if result.started:
            good, failed = project_runs(project, result.pipeline)
            now = latest(good, failed)
            if now is None or now.started != result.started:
                note = '<p class="note">Run again since, on its own or in another chain: its page shows the later run.</p>'
        message = f'<p class="note">{_e(result.message)}</p>' if result.message and result.outcome != "finished" else ""
        rows.append(
            f'<tr><td><a href="/{_e(result.pipeline)}/">{_e(result.pipeline)}</a>{note}</td>'
            f'<td class="outcome {_e(result.outcome.replace(" ", "-"))}">{_e(result.outcome)}{message}</td>'
            f"<td>{_e(_when(result.started))}</td><td>{_e(_when(result.finished))}</td></tr>"
        )
    shown = [f"{key} = {value}" for key, value in last.values.items()]
    shown += [f"{key} = {one['value']} ({one['how']}, from {one['file']})" for key, one in last.taken.items()]
    shown += [f"{key} = {value}" for key, value in last.derived.items()]
    told = f" with {', '.join(shown)}" if shown else ""
    why = f'<pre class="message">{_e(last.message)}</pre>' if last.message else ""
    return (
        f'<section><h2>Last run</h2><p>Started {_e(_when(last.started))}{_e(told)}: '
        f'<span class="outcome {_e(last.outcome)}">{_e(last.outcome)}</span>.</p>{why}'
        "<table><thead><tr><th>Pipeline</th><th>Outcome</th><th>Started</th><th>Finished</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></section>"
    )


def _handoffs(plan: ChainPlan | None) -> str:
    if plan is None:
        return ""
    parts = []
    if plan.handoffs:
        rows = "".join(
            f"<tr><td>{_e(writer)}</td><td>{_e(shown)}</td><td>{_e(reader)}</td></tr>" for writer, shown, reader in plan.handoff_lines()
        )
        parts.append(
            "<section><h2>What passes between them</h2><table><thead><tr><th>Written by</th><th>File or table</th>"
            f"<th>Read by</th></tr></thead><tbody>{rows}</tbody></table></section>"
        )
    if plan.outside:
        items = "".join(f"<li><code>{_e(plan.shown(t.shown))}</code>, read by {_e(', '.join(r))}</li>" for t, r in plan.outside)
        parts.append(f"<section><h2>Read from outside the chain</h2><ul>{items}</ul></section>")
    if plan.results:
        items = "".join(f"<li><code>{_e(plan.shown(t.shown))}</code>, written by {_e(w)}</li>" for t, w in plan.results)
        parts.append(f"<section><h2>Written and not read again inside the chain</h2><ul>{items}</ul></section>")
    return "".join(parts)

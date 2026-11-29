"""Where each step of a flow is drawn: the canvas, its lanes, its containers and its connections.

Everything here is read from the pipeline and the trace of a run. The shape of the canvas comes from
the edges; nothing is placed by hand.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from ..contract import TERMINAL_CATEGORIES
from ..spec import Container, Pipeline, PortRef, Step
from ..trace import PipelineTrace, StepEvent
from .assets import escape as _e
from .icons import icon_shapes

NODE_W, NODE_H, COL_W, PAD = 176, 62, 232, 28

# The box a port nothing reads ends in, drawn in the next column: "5 rows set aside".
SPILL_H = 48

# How far apart two ports on one side of a step are drawn, and the radius of a bend in a line.
PORT_GAP, BEND = 18, 10

# What a count pill on a line is drawn at: its height, and a character's width in its 11px mono type.
PILL_H, PILL_CHAR = 24, 6.6

# Vertical breathing room: between two steps stacked in one lane cell, inside a lane band, and
# between one lane band and the next.
STACK_GAP, LANE_PAD, LANE_GAP = 18, 22, 26

# A container's own margins: the room its outline keeps round the steps it holds, and the band above
# them its sentence and its counts are written in. The band is what a closed container shrinks to,
# so it has to be tall enough to be read on its own -- and the outline has to stay clear of the
# steps of neighbouring lanes, which a box drawn tight to its members does not.
GROUP_PAD, GROUP_HEAD = 12, 46

# The margins above keep a container's outline inside its own columns and lane, which `_slots`
# relies on. Why: docs/design/viewer.md#the-canvas


# Containers cost canvas height; the measurements are in docs/design/viewer.md#the-canvas.


def _depths(spec: Pipeline) -> dict[str, int]:
    """How far along the flow each step sits -- its longest path from a source."""
    depth: dict[str, int] = {}
    for step_id in spec.order():
        feeders = [ref.step for ref in spec.step(step_id).inputs.values()]
        depth[step_id] = 1 + max((depth[f] for f in feeders), default=-1)
    return depth


def _lane_index(spec: Pipeline) -> dict[str, int]:
    ordered = sorted(spec.lanes, key=lambda lane: lane.order)
    return {lane.id: i for i, lane in enumerate(ordered)}


def _lane_row(step: Step, lanes: dict[str, int]) -> int:
    """Which band a step is drawn in. A step naming no lane, or a lane the page never heard of,
    goes in the first band rather than nowhere -- the layout is not the place a bad lane is reported,
    and `_refuse_undeclared_lanes` has already refused one that came out of a file."""
    return lanes.get(step.lane or "", 0)


def _group_parts(spec: Pipeline, lanes: dict[str, int]) -> list[tuple[int, tuple[str, ...]]]:
    """Each container's members, split by lane, as (lane row, members).

    A container over two lanes is refused at load, but a Pipeline built in Python can still have one; each
    half is then placed in its own lane, so two steps are never drawn at one spot.
    """
    split: list[tuple[int, tuple[str, ...]]] = []
    for group in spec.containers:
        mine: dict[int, list[str]] = {}
        for member in spec.container_members(group.id):
            mine.setdefault(_lane_row(spec.step(member), lanes), []).append(member)
        split.extend((row, tuple(members)) for row, members in mine.items())
    return split


def _claimed_slots(base: int, deep: int) -> int:
    """The slots a container claims, as a bit per slot: its `deep` rows from `base`, and the row above for its header.

    A header (46px) reaches into the slot above (80px pitch), so it needs that slot, except at slot 0,
    where the gap above the lane already has room. Why: docs/design/viewer.md#the-canvas
    """
    return (1 << (base + deep)) - (1 << (base - 1 if base else 0))


def _slots(
    spec: Pipeline,
    depth: dict[str, int],
    lanes: dict[str, int],
    spills: Sequence[PortRef] = (),
) -> tuple[dict[str, int], dict[PortRef, int]]:
    """Where each step sits within its lane-and-depth cell, so no two steps share a spot.

    Containers are placed first, widest first in a fixed order, each claiming a rectangle of its lane's grid
    that nothing else may use; that rectangle is the outline drawn. Then each loose step takes the lowest
    free slot in its cell. With no containers this is the plain sequential fill.

    Last, each port in ``spills`` (one nothing reads) gets the lowest free slot in the column after its
    step, for the box that says how many rows stop there. Placed after every step, so no step moves for one.
    Why: docs/design/viewer.md#the-canvas
    """
    slot: dict[str, int] = {}
    # Which slots of each (lane, column) cell are taken, as one integer per cell with a bit per
    # slot. Both loops below read it and the first one reads whole rectangles of it at a time.
    used: dict[tuple[int, int], int] = {}

    widest_first = sorted(_group_parts(spec, lanes), key=lambda part: (-_width(part[1], depth), part[1]))
    for row, members in widest_first:
        # The members of one container, gathered into the columns they sit in. One pass, because the
        # claim is measured off these columns and the members are then placed down them.
        held: dict[int, list[str]] = {}
        for member in members:
            held.setdefault(depth[member], []).append(member)
        first, last, deep = min(held), max(held), max(len(at_column) for at_column in held.values())

        # Asking whether a whole rectangle is free is then one AND against the columns it spans,
        # rather than a sweep over its cells. It is the difference between a page that renders and
        # one that does not: 150 containers over 152 columns is a few million cell questions.
        wall = 0
        for column in range(first, last + 1):
            wall |= used.get((row, column), 0)
        base = 0
        while wall & _claimed_slots(base, deep):
            base += 1
        for column in range(first, last + 1):
            used[(row, column)] = used.get((row, column), 0) | _claimed_slots(base, deep)

        # Members fill their own column downwards from the top of the claim, so every column that
        # holds one puts it at `base`. That is what makes the claim and the outline the same
        # rectangle: a column whose members started lower would leave the top row of the claim empty
        # in every column, and the outline would sit a slot below the room reserved for its header.
        for at_column in held.values():
            for n, member in enumerate(at_column):
                slot[member] = base + n

    for step in spec.steps:
        if step.id in slot:
            continue
        cell = (_lane_row(step, lanes), depth[step.id])
        free = 0
        while used.get(cell, 0) >> free & 1:
            free += 1
        used[cell] = used.get(cell, 0) | 1 << free
        slot[step.id] = free

    spill_slot: dict[PortRef, int] = {}
    for port in spills:
        cell = (_lane_row(spec.step(port.step), lanes), depth[port.step] + 1)
        free = 0
        while used.get(cell, 0) >> free & 1:
            free += 1
        used[cell] = used.get(cell, 0) | 1 << free
        spill_slot[port] = free
    return slot, spill_slot


def _width(members: tuple[str, ...], depth: dict[str, int]) -> int:
    """How many columns a container's members span, which is how hard it is to place."""
    columns = [depth[member] for member in members]
    return max(columns) - min(columns) + 1


def step_numbers(spec: Pipeline) -> dict[str, str]:
    """Each step's number as the page shows it, two digits at least, in the order the pipeline file lists them."""
    width = max(2, len(str(len(spec.steps))))
    return {step.id: str(n).zfill(width) for n, step in enumerate(spec.steps, start=1)}


def tool_category(spec: Pipeline, tool: str) -> str | None:
    """The catalog category of ``tool``, which decides its colour and icon, or None for a tool not registered."""
    registry = spec.registry
    return registry.get(tool).category if registry is not None and tool in registry else None


def wire(x1: float, y1: float, x2: float, y2: float) -> str:
    """A line from one port to another: along, then up or down at the midpoint, then along, with rounded bends.

    The page script draws the same line when a container closes, so the two must stay alike.
    """
    if abs(y2 - y1) < 0.5:
        return f"M{x1},{y1} H{x2}"
    mid = (x1 + x2) / 2
    out = 1 if mid >= x1 else -1
    back = 1 if x2 >= mid else -1
    down = 1 if y2 > y1 else -1
    r = min(BEND, abs(y2 - y1) / 2, abs(mid - x1), abs(x2 - mid))
    return (
        f"M{x1},{y1} H{mid - out * r} Q{mid},{y1} {mid},{y1 + down * r} "
        f"V{y2 - down * r} Q{mid},{y2} {mid + back * r},{y2} H{x2}"
    )


def _pill(box: str, words: str, x: float, y: float, label: str, text: str) -> str:
    """A count pill centred on (x, y), its box and its words classed ``box`` and ``words``.

    ``label`` is the markup shown and ``text`` the same words as plain text, which sets the width: the page
    is written without a browser to measure text.
    """
    width = round(len(text) * PILL_CHAR + 16, 1)
    return (
        f'<rect class="{box}" x="{x - width / 2}" y="{y - PILL_H / 2}" width="{width}" height="{PILL_H}" rx="6"/>'
        f'<text class="{words}" x="{x}" y="{y + 3.8}">{label}</text>'
    )


def _fit(text: str, room: float, per_char: float) -> str:
    """``text`` cut to the room it has, with an ellipsis, so a long name stays inside its box."""
    most = max(int(room // per_char), 2)
    return text if len(text) <= most else text[: most - 1] + "…"


def _port_y(top: float, index: int, count: int) -> float:
    """How far down a step's box its port number ``index`` of ``count`` sits: spread round the middle."""
    gap = min(PORT_GAP, (NODE_H - 16) / max(count - 1, 1))
    return top + NODE_H / 2 + (index - (count - 1) / 2) * gap


def canvas(spec: Pipeline, trace: PipelineTrace) -> str:
    """The flow as it is wired: a node per step, an edge per port-to-port connection.

    A port that nothing reads, on a step that is not a writer, ends in a box saying how many rows stop
    there, drawn in the next column.
    """
    depth, lanes = _depths(spec), _lane_index(spec)
    ran: dict[str, StepEvent] = {event.step_id: event for event in trace.events}
    category = {step.id: tool_category(spec, step.tool) for step in spec.steps}

    # The ports each step writes, in a fixed order: the tool's own, then any a run or a reader names.
    read: dict[str, list[str]] = {}
    for step in spec.steps:
        for ref in step.inputs.values():
            read.setdefault(ref.step, []).append(ref.port)
    outs: dict[str, list[str]] = {}
    for step in spec.steps:
        registry = spec.registry
        named = list(registry.get(step.tool).output_ports) if registry is not None and step.tool in registry else []
        if step.id in ran:
            named += [shape.port.port for shape in ran[step.id].outputs]
        named += read.get(step.id, [])
        outs[step.id] = list(dict.fromkeys(named))

    # A port nothing reads is rows set aside, unless the step is a writer or a check: there the rows
    # went where the step sent them. Why: docs/design/viewer.md#the-canvas
    spills = [
        shape.port
        for step in spec.steps
        if step.id in ran and category[step.id] not in TERMINAL_CATEGORIES
        for shape in ran[step.id].outputs
        if not spec.consumers(shape.port)
    ]
    slot, spill_slot = _slots(spec, depth, lanes, spills)

    # A lane is as tall as the most crowded cell in it, so a lane holding one step stays slim and
    # one holding four grows to fit rather than overflowing into its neighbour.
    stacked: dict[int, int] = {}
    for step in spec.steps:
        row = _lane_row(step, lanes)
        stacked[row] = max(stacked.get(row, 1), slot[step.id] + 1)
    for port, at in spill_slot.items():
        row = _lane_row(spec.step(port.step), lanes)
        stacked[row] = max(stacked.get(row, 1), at + 1)

    top: dict[int, float] = {}
    tall: dict[int, float] = {}
    y = PAD
    for row in sorted(set(lanes.values()) | set(stacked)):
        count = stacked.get(row, 1)
        tall[row] = count * NODE_H + (count - 1) * STACK_GAP + 2 * LANE_PAD
        top[row] = y
        y += tall[row] + LANE_GAP

    reach = max([*depth.values(), *(depth[port.step] + 1 for port in spills)])
    width = (reach + 1) * COL_W + PAD
    height = y - LANE_GAP + PAD

    def box(step_id: str) -> tuple[float, float]:
        step = spec.step(step_id)
        row = _lane_row(step, lanes)
        x = PAD + depth[step_id] * COL_W
        return x, top[row] + LANE_PAD + slot[step_id] * (NODE_H + STACK_GAP)

    bands = "".join(
        f'<rect class="band" x="0" y="{top[lanes[lane.id]]}" width="{width}" height="{tall[lanes[lane.id]]}"/>'
        for lane in spec.lanes
    )
    # The lane's name is drawn last, over a halo, so a container header in the same gap cannot hide it.
    lane_names = "".join(
        f'<text class="lane" x="6" y="{top[lanes[lane.id]] - 7}">{_e(lane.title)}</text>' for lane in spec.lanes
    )

    edges = []
    for step in spec.steps:
        tx, ty = box(step.id)
        for n, ref in enumerate(step.inputs.values()):
            sx, sy = box(ref.step)
            ports = outs[ref.step]
            x1, y1 = sx + NODE_W, _port_y(sy, ports.index(ref.port) if ref.port in ports else 0, len(ports))
            x2, y2 = tx, _port_y(ty, n, len(step.inputs))
            rows = trace.shapes[ref].rows if ref in trace.shapes else None
            # Escape the data, never the markup: `_e` on a string that already holds an entity
            # turns its `&` into `&amp;` and the reader is shown the entity's source text.
            label = f"{_e(ref.port)} &middot; {rows:,}" if rows is not None else _e(ref.port)
            words = f"{ref.port} . {rows:,}" if rows is not None else ref.port
            line = wire(x1, y1, x2, y2)
            # A line into or out of a step that did not run carries nothing on this run, and is dashed.
            kind = "flow" if ref.step in ran and step.id in ran else "held"
            # One group per connection, naming its two end steps, their containers ("" for none) and their
            # coordinates, with a 14px transparent twin path to click on. Why: docs/design/viewer.md#the-canvas
            edges.append(
                f'<g class="edge {kind}" data-from="{_e(ref.step)}" data-to="{_e(step.id)}" data-port="{_e(ref.port)}"'
                f' data-from-group="{_e(spec.step(ref.step).container or "")}"'
                f' data-to-group="{_e(step.container or "")}"'
                f' data-sx="{x1}" data-sy="{y1}" data-tx="{x2}" data-ty="{y2}">'
                f'<path class="wire" d="{line}"/><path class="hit" d="{line}"/>'
                f"{_pill('epill', 'elab', (x1 + x2) / 2, (y1 + y2) / 2, label, words)}"
                f"</g>"
            )

    numbers = step_numbers(spec)
    nodes: dict[str, str] = {}
    for step in spec.steps:
        x, y_node = box(step.id)
        event = ran.get(step.id)
        level = event.level if event else "info"
        cat = category[step.id]
        ports = outs[step.id]

        def port_kind(port: str, step: Step = step, event: StepEvent | None = event) -> str:
            if event is None:
                return "held"
            readers = spec.consumers(PortRef(step.id, port))
            if not readers:
                return "flow" if category[step.id] in TERMINAL_CATEGORIES else "aside"
            return "flow" if any(reader.step in ran for reader in readers) else "held"

        anchors_out = "".join(
            f'<circle class="anchor out {port_kind(port)}" cx="{x + NODE_W}" cy="{_port_y(y_node, n, len(ports))}" r="4"/>'
            for n, port in enumerate(ports)
        )
        anchors_in = "".join(
            f'<circle class="anchor in {"flow" if event is not None and ref.step in ran else "held"}" cx="{x}"'
            f' cy="{_port_y(y_node, n, len(step.inputs))}" r="4"/>'
            for n, ref in enumerate(step.inputs.values())
        )
        number = numbers[step.id]
        name_room = NODE_W - 64 - (len(number) + 1) * PILL_CHAR
        # A step the run never reached says so in words, on a tag over its top edge, as well as by its outline.
        held_tag = (
            f'<rect class="ntagbox" x="{x + NODE_W - 76}" y="{y_node - 8}" width="66" height="16" rx="4"/>'
            f'<text class="ntag" x="{x + NODE_W - 43}" y="{y_node + 3.5}">did not run</text>'
            if event is None
            else ""
        )
        spill_marks = []
        for port in [p for p in spills if p.step == step.id]:
            rows = trace.shapes[port].rows
            x1, y1 = x + NODE_W, _port_y(y_node, ports.index(port.port), len(ports))
            bx = PAD + (depth[step.id] + 1) * COL_W
            row = _lane_row(step, lanes)
            by = top[row] + LANE_PAD + spill_slot[port] * (NODE_H + STACK_GAP) + (NODE_H - SPILL_H) / 2
            line = wire(x1, y1, bx, by + SPILL_H / 2)
            first = f"{rows:,} row{'' if rows == 1 else 's'} set aside,"
            spill_marks.append(
                f'<g class="spill" data-port="{_e(port.port)}"><path class="swire" d="{line}"/>'
                f'<rect class="sbox" x="{bx}" y="{by}" width="{NODE_W}" height="{SPILL_H}" rx="10"/>'
                f'<text class="stext" x="{bx + 10}" y="{by + 20}">{_e(first)}'
                f'<tspan x="{bx + 10}" dy="15">nothing reads them further</tspan></text>'
                f"{_pill('spill-pill', 'spill-lab', (x1 + bx) / 2, (y1 + by + SPILL_H / 2) / 2, f'{_e(port.port)} &middot; {rows:,}', f'{port.port} . {rows:,}')}"
                f"</g>"
            )
        state = f"{level}{'' if event else ' notrun'}{f' cat-{_e(cat)}' if cat else ''}"
        nodes[step.id] = (
            f'<a class="node {state}" id="node-{_e(step.id)}" href="#step-{_e(step.id)}">'
            f"<title>{number} {_e(step.id)} · {_e(step.tool)}</title>"
            f'<rect x="{x}" y="{y_node}" width="{NODE_W}" height="{NODE_H}" rx="10" class="nbox"/>'
            f'<rect class="nchip" x="{x + 12}" y="{y_node + 14}" width="34" height="34" rx="9"/>'
            f'<g class="nico" transform="translate({x + 20} {y_node + 22}) scale(.75)">{icon_shapes(step.tool, cat)}</g>'
            f'<text class="nid" x="{x + 56}" y="{y_node + 27}"><tspan class="nnum">{number} </tspan>'
            f"{_e(_fit(step.id, name_room, 8.0))}</text>"
            f'<text class="ntool" x="{x + 56}" y="{y_node + 45}">{_e(_fit(step.tool, NODE_W - 64, 6.9))}</text>'
            # The port dots sit inside the node rather than beside it, so a faded step fades whole:
            # six hundred bright anchors over dimmed boxes is the noise the trace exists to remove.
            # The set-aside box is inside it for the same reason, and a click on it opens the step.
            f"{held_tag}{anchors_in}{anchors_out}{''.join(spill_marks)}</a>"
        )

    # The containers, each holding the steps it was declared over. A step in no container is written
    # out exactly as it always was: most of a 672-step flow will be in none for a long while, and a
    # canvas that indented those, or reserved space for a box round them, would make the first person
    # who tries this feature undo it.
    boxed = {member for group in spec.containers for member in spec.container_members(group.id)}
    containers = "".join(_group_box(spec, trace, group, box, nodes) for group in spec.containers)
    loose = "".join(nodes[step.id] for step in spec.steps if step.id not in boxed)
    return (
        f'<div class="scroll canvas" id="flow"><svg viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" data-w="{width}" data-h="{height}">'
        # A layer with nothing in it, last of everything, for the one title a reader has clicked
        # into. It has to be a place in the document rather than a class on the title, because SVG
        # has no z-index: what is written last is drawn on top, and nothing a stylesheet says will
        # move a title written above the lane names to below them on the screen.
        f"{bands}{''.join(edges)}{containers}{loose}{lane_names}"
        f'<g class="front"></g></svg></div>'
    )


def _group_box(
    spec: Pipeline,
    trace: PipelineTrace,
    group: Container,
    box: Callable[[str], tuple[float, float]],
    nodes: Mapping[str, str],
) -> str:
    """One container: the outline round its steps, the bar it becomes when closed, and the steps inside it.

    The steps are inside the element, so closing is one class. The bar keeps the full width, so the title
    fits. Connections stay at the root of the drawing and name their containers at both ends.
    Why: docs/design/viewer.md#the-canvas
    """
    members = spec.container_members(group.id)
    corners = [box(member) for member in members]
    left = min(x for x, _ in corners) - GROUP_PAD
    top = min(y for _, y in corners) - GROUP_HEAD
    width = max(x for x, _ in corners) + NODE_W + GROUP_PAD - left
    height = max(y for _, y in corners) + NODE_H + GROUP_PAD - top

    rows_in = sum(trace.shapes[port].rows for port in spec.container_inputs(group.id) if port in trace.shapes)
    rows_out = sum(trace.shapes[port].rows for port in spec.container_outputs(group.id) if port in trace.shapes)
    return (
        f'<g class="group" id="group-{_e(group.id)}" data-group="{_e(group.id)}" '
        f'data-rows-in="{rows_in}" data-rows-out="{rows_out}">'
        f'<rect class="gbox" x="{left}" y="{top}" width="{width}" height="{height}" rx="12"/>'
        f'<rect class="gpill" x="{left}" y="{top}" width="{width}" height="{GROUP_HEAD}" rx="12"/>'
        # A click target over the header strip, sized from the title's length; not the whole box, which
        # would take clicks from the connections crossing it.
        f'<rect class="ghit" x="{left}" y="{top}" width="{12 + len(group.title) * 7.0 + 8}"'
        f' height="{GROUP_HEAD}"/>'
        # The plate the raised title sits on, sized by the same character-count estimate.
        f'<rect class="gplate" x="{left + 5}" y="{top + 4}"'
        f' width="{len(group.title) * 7.0 + 14}" height="22" rx="4"/>'
        f'<text class="gtitle" x="{left + 12}" y="{top + 18}">{_e(group.title)}</text>'
        # Grouped digits like every count on the page; the tooltip and data attributes carry the plain figures.
        f'<text class="gcount" x="{left + 12}" y="{top + 34}">'
        f"<title>{rows_in} rows came in from outside this container, {rows_out} rows left it</title>"
        f"{rows_in:,} in &middot; {rows_out:,} out</text>"
        f'<g class="gctl" data-collapse="{_e(group.id)}">'
        f'<rect x="{left + width - 26}" y="{top + 8}" width="18" height="18" rx="4"/>'
        f'<text class="gopen" x="{left + width - 17}" y="{top + 21}">&minus;</text>'
        f'<text class="gshut" x="{left + width - 17}" y="{top + 21}">+</text>'
        f"</g>"
        f"{''.join(nodes[member] for member in members)}"
        f"</g>"
    )


"""The lines a run's show_message steps show: read from a finished run, printed, and drawn on its page.

Each show_message step puts its lines on its `shown` port, so they are kept with the run like any
frame. This module reads them back, in run order, and writes them as the plain text the command
prints at the end of a run.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..spec import Pipeline, PortRef
from ..tools.show_message import CONTROL_CHARACTERS, LINE_COLUMN, SHOWN_PORT
from ..trace import PipelineTrace

__all__ = ["SHOWS_ONLY", "Message", "from_plain", "message_lines", "messages", "messages_text", "to_plain"]

#: Tools of the output category that write nothing, so a preview runs them and a real run lists no write for them.
SHOWS_ONLY = frozenset({"show_message"})
_CONTROL = re.compile(CONTROL_CHARACTERS)


@dataclass(frozen=True)
class Message:
    """What one show_message step showed: its id, its title if it has one, and its lines."""

    step: str
    title: str | None
    lines: tuple[str, ...]


def messages(spec: Pipeline, trace: PipelineTrace) -> tuple[Message, ...]:
    """Every show_message step that ran, in run order, with the lines on its `shown` port."""
    found: list[Message] = []
    for step_id in spec.order():
        step = spec.step(step_id)
        if step.tool not in SHOWS_ONLY or trace.event_or_none(step_id) is None:
            continue
        ref = PortRef(step_id, SHOWN_PORT)
        if ref not in trace.frames:
            continue
        lines = tuple(str(line) for line in trace.frame(ref).get_column(LINE_COLUMN).to_list())
        title = step.config.get("title")
        found.append(Message(step_id, str(title) if title is not None else None, lines))
    return tuple(found)


def _clean(text: str) -> str:
    """``text`` without control characters other than tab, so it cannot change the terminal."""
    return _CONTROL.sub("", text)


def message_lines(message: Message, indent: str = "") -> list[str]:
    """One message as lines of text: a heading naming the step and its title, then its lines."""
    heading = f"Message from step {_clean(message.step)}"
    if message.title:
        heading += f": {_clean(message.title)}"
    return [f"{indent}{heading}", *(f"{indent}  {_clean(line)}" for line in message.lines)]


def messages_text(found: Iterable[Message], indent: str = "") -> str:
    """Every message as the text the command prints, or '' when there is none."""
    return "\n".join(line for message in found for line in message_lines(message, indent))


def to_plain(found: Sequence[Message]) -> list[dict[str, Any]]:
    """Messages as plain values, to pass from a worker process."""
    return [{"step": one.step, "title": one.title, "lines": list(one.lines)} for one in found]


def from_plain(data: Iterable[Mapping[str, Any]] | None) -> tuple[Message, ...]:
    """Messages back from plain values."""
    return tuple(Message(str(one["step"]), one.get("title"), tuple(one["lines"])) for one in data or ())

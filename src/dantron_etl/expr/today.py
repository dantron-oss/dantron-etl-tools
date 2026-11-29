"""The run's date, which ``today()`` gives.

A clock read inside a flow would give the same file different figures on different days, and the run
would not say why. So ``today()`` never reads a clock. The run is given its date once, before any step,
and every ``today()`` in it gives that date. Outside a run, while a file is only being checked, it gives
a stand-in date that no figure is ever made from: a step that runs with no date set is refused before
it starts.

Why: docs/design/expressions.md#today
"""

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from typing import Final

from .parse import front_door

__all__ = ["TODAY", "calls_today", "run_date", "the_run_date"]

#: The function's name in an expression.
TODAY: Final[str] = "today"

# The date given to today() while a file is only being checked, never while a step runs.
_CHECKING: Final[date] = date(2000, 1, 1)

_run_date: ContextVar[date | None] = ContextVar("run_date", default=None)


@contextmanager
def run_date(day: date) -> Iterator[None]:
    """Give every ``today()`` compiled inside the ``with`` block the date ``day``."""
    if not isinstance(day, date) or hasattr(day, "hour"):
        raise TypeError(f"a run's date is a date, not {type(day).__name__}")
    token = _run_date.set(day)
    try:
        yield
    finally:
        _run_date.reset(token)


def the_run_date() -> date | None:
    """The date the current run was given, or None outside a run."""
    return _run_date.get()


def date_for_today() -> date:
    """What ``today()`` gives where it is compiled: the run's date, or the stand-in while checking."""
    day = _run_date.get()
    return day if day is not None else _CHECKING


def calls_today(text: str) -> bool:
    """Whether the expression ``text`` calls ``today()`` anywhere. Refuses text that is not an expression."""
    tree, _, _ = front_door(text, None)
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == TODAY
        for node in ast.walk(tree)
    )

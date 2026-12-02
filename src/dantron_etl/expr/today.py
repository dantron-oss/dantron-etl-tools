"""The run's clock: the date ``today()`` gives, and the moment ``run_started()`` gives.

A clock read inside a flow would give the same file different figures on different days, and the run
would not say why. So ``today()`` never reads a clock. The run is given its date once, before any step,
and every ``today()`` in it gives that date. Outside a run, while a file is only being checked, it gives
a stand-in date that no figure is ever made from: a step that runs with no date set is refused before
it starts.

``run_started()`` is the moment the run started, by the real clock. It is read once when the run
starts and every ``run_started()`` in the run gives it. Unlike the date, it is never given by hand:
``--as-of`` does not move it. While a file is only being checked it gives a stand-in moment too, and a
step run on its own, outside a run, reads the clock once for that step.

Why: docs/design/expressions.md#today
"""

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from typing import Final

from .parse import front_door

__all__ = [
    "RUN_STARTED",
    "TODAY",
    "calls_run_started",
    "calls_today",
    "moment_now",
    "run_date",
    "run_moment",
    "the_run_date",
    "the_run_moment",
]

#: The function's name in an expression.
TODAY: Final[str] = "today"

#: The name of the function that gives the moment the run started.
RUN_STARTED: Final[str] = "run_started"

# The date given to today() while a file is only being checked, never while a step runs.
_CHECKING: Final[date] = date(2000, 1, 1)

# The moment given to run_started() while a file is only being checked, never while a step runs.
_CHECKING_MOMENT: Final[datetime] = datetime(2000, 1, 1)

_run_date: ContextVar[date | None] = ContextVar("run_date", default=None)

_run_moment: ContextVar[datetime | None] = ContextVar("run_moment", default=None)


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


def moment_now() -> datetime:
    """The computer's clock now: local wall-clock time, with no zone, to the whole second.

    This is the one place the clock is read for ``run_started()``.
    """
    return datetime.now().replace(microsecond=0)


def check_moment(moment: object) -> datetime:
    """``moment`` when it is a moment ``run_started()`` can give, or a TypeError or ValueError saying why not."""
    if not isinstance(moment, datetime):
        raise TypeError(f"the moment a run started is a date and time, not {type(moment).__name__}")
    if moment.tzinfo is not None:
        raise ValueError(f"the moment a run started is local wall-clock time with no time zone; got {moment.isoformat()}")
    if moment.microsecond:
        raise ValueError(f"the moment a run started is to the whole second; got {moment.isoformat()}")
    return moment


@contextmanager
def run_moment(moment: datetime) -> Iterator[None]:
    """Give every ``run_started()`` compiled inside the ``with`` block the moment ``moment``."""
    token = _run_moment.set(check_moment(moment))
    try:
        yield
    finally:
        _run_moment.reset(token)


def the_run_moment() -> datetime | None:
    """The moment the current run started, or None outside a run."""
    return _run_moment.get()


def moment_for_run_started() -> datetime:
    """What ``run_started()`` gives where it is compiled: the run's moment, or the stand-in while checking."""
    moment = _run_moment.get()
    return moment if moment is not None else _CHECKING_MOMENT


def calls_today(text: str) -> bool:
    """Whether the expression ``text`` calls ``today()`` anywhere. Refuses text that is not an expression."""
    return _calls(text, TODAY)


def calls_run_started(text: str) -> bool:
    """Whether the expression ``text`` calls ``run_started()`` anywhere. Refuses text that is not an expression."""
    return _calls(text, RUN_STARTED)


def _calls(text: str, name: str) -> bool:
    tree, _, _ = front_door(text, None)
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
        for node in ast.walk(tree)
    )

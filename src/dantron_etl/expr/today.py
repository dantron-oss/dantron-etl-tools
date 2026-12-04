"""The run's clock: the date ``today()`` gives, and the moment ``run_started()`` and ``run_started_utc()`` give.

A clock read inside a flow would give the same file different figures on different days, and the run
would not say why. So ``today()`` never reads a clock. The run is given its date once, before any step,
and every ``today()`` in it gives that date. Outside a run, while a file is only being checked, it gives
a stand-in date that no figure is ever made from: a step that runs with no date set is refused before
it starts.

``run_started()`` is the moment the run started, by the real clock. It is read once when the run
starts and every ``run_started()`` in the run gives it. Unlike the date, it is never given by hand:
``--as-of`` does not move it. While a file is only being checked it gives a stand-in moment too, and a
step run on its own, outside a run, reads the clock once for that step.

``run_started_utc()`` is the same moment as an instant in UTC. The clock is read once, with the
computer's UTC offset at that moment, so both come from one reading and the UTC instant is exact even
in the hour a local clock repeats in autumn.

Why: docs/design/expressions.md#today
"""

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timezone
from typing import Final

from .errors import Refusal
from .parse import front_door

__all__ = [
    "RUN_STARTED",
    "RUN_STARTED_UTC",
    "TODAY",
    "calls_run_started",
    "calls_run_started_utc",
    "calls_today",
    "moment_now",
    "run_date",
    "run_moment",
    "the_run_date",
    "the_run_moment",
    "utc_instant",
    "wall_time",
]

#: The function's name in an expression.
TODAY: Final[str] = "today"

#: The name of the function that gives the moment the run started.
RUN_STARTED: Final[str] = "run_started"

#: The name of the function that gives the moment the run started as an instant in UTC.
RUN_STARTED_UTC: Final[str] = "run_started_utc"

# The date given to today() while a file is only being checked, never while a step runs.
_CHECKING: Final[date] = date(2000, 1, 1)

# The moment given to run_started() while a file is only being checked, never while a step runs.
_CHECKING_MOMENT: Final[datetime] = datetime(2000, 1, 1)

# The instant given to run_started_utc() while a file is only being checked, never while a step runs.
_CHECKING_INSTANT: Final[datetime] = datetime(2000, 1, 1, tzinfo=timezone.utc)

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
    """The computer's clock now, to the whole second: local wall-clock time with its UTC offset.

    This is the one place the clock is read for ``run_started()`` and ``run_started_utc()``. The
    instant is read in UTC and only then shown in local time, so the UTC instant is never guessed
    from the wall time, even in the hour a local clock repeats in autumn.
    Why: docs/design/expressions.md#run_started_utc
    """
    return _read_clock().astimezone().replace(microsecond=0)


def _read_clock() -> datetime:
    """The instant now, in UTC."""
    return datetime.now(timezone.utc)


def check_moment(moment: object) -> datetime:
    """``moment`` when it is a moment a run can start at, or a TypeError or ValueError saying why not.

    A moment is local wall-clock time to the whole second. With its UTC offset (as
    ``datetime.now().astimezone()`` gives) it serves both ``run_started()`` and ``run_started_utc()``.
    Without one it serves only ``run_started()``.
    """
    if not isinstance(moment, datetime):
        raise TypeError(f"the moment a run started is a date and time, not {type(moment).__name__}")
    if moment.tzinfo is not None and moment.utcoffset() is None:
        raise ValueError(f"the moment a run started has a time zone that gives no UTC offset; got {moment!r}")
    if moment.microsecond:
        raise ValueError(f"the moment a run started is to the whole second; got {moment.isoformat()}")
    return moment


def wall_time(moment: datetime) -> datetime:
    """The local wall-clock time of ``moment``, with no zone: what ``run_started()`` gives."""
    return moment.replace(tzinfo=None)


def utc_instant(moment: datetime) -> datetime | None:
    """``moment`` as an instant in UTC: what ``run_started_utc()`` gives. None when its offset is unknown."""
    if moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc)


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
    return wall_time(moment) if moment is not None else _CHECKING_MOMENT


def instant_for_run_started_utc() -> datetime:
    """What ``run_started_utc()`` gives where it is compiled: the run's moment in UTC, or the stand-in.

    Refuses a run given a moment with no UTC offset: the instant would be a guess.
    """
    moment = _run_moment.get()
    if moment is None:
        return _CHECKING_INSTANT
    instant = utc_instant(moment)
    if instant is None:
        raise Refusal(no_offset_refusal(moment))
    return instant


def no_offset_refusal(moment: datetime) -> str:
    """Why ``run_started_utc()`` cannot be given for a run whose moment has no UTC offset."""
    return (
        f"run_started_utc() gives the moment the run started in UTC, and this run was given the moment "
        f"{moment.isoformat()} with no UTC offset, so which instant it was is not known. Give the moment with "
        f"its offset, as datetime.now().astimezone().replace(microsecond=0) reads it, or leave it out and the "
        f"run reads the clock"
    )


def calls_today(text: str) -> bool:
    """Whether the expression ``text`` calls ``today()`` anywhere. Refuses text that is not an expression."""
    return _calls(text, TODAY)


def calls_run_started(text: str) -> bool:
    """Whether the expression ``text`` reads the moment the run started: calls ``run_started()`` or
    ``run_started_utc()`` anywhere. Refuses text that is not an expression."""
    return _calls(text, RUN_STARTED, RUN_STARTED_UTC)


def calls_run_started_utc(text: str) -> bool:
    """Whether the expression ``text`` calls ``run_started_utc()`` anywhere. Refuses text that is not an expression."""
    return _calls(text, RUN_STARTED_UTC)


def _calls(text: str, *names: str) -> bool:
    tree, _, _ = front_door(text, None)
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in names
        for node in ast.walk(tree)
    )

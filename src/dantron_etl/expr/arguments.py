"""The kinds of argument a function takes, and how each one is checked.

A value argument is worked out for each row, and must belong to a type family. Every other kind is
written in the file as a literal: a whole number, quoted text, a regular expression pattern, or a
UUID namespace. Each of those is read and checked before any row is.
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

import polars as pl

from .dates import zone_is_known
from .errors import Refusal
from .families import Family

# A decimal place or a capture group beyond a few thousand has no meaning, and the engine rejects
# one with an error of its own type, which would escape this package. See the bounds in compiler.py.
_SMALL_NUMBER_LIMIT: Final[int] = 65_535

# How a refusal names an argument by where it sits.
POSITIONS: Final[tuple[str, ...]] = (
    "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth",
)


def ordinal(index: int) -> str:
    """How a refusal names the argument at ``index`` (from 0): 'first', 'second' ... then '11th', '12th'."""
    if index < len(POSITIONS):
        return POSITIONS[index]
    number = index + 1
    suffix = "th" if 10 <= number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"

# Why an argument has to be quoted text written in the file. Three wordings, because the three
# arguments that carry this rule worry about different things: one is what the data becomes, one is
# how the data is spelled, and one is which key space the data lands in.
REWRITE_REASON: Final[str] = (
    "a rewrite whose replacement came out of the data would let the data decide what the data becomes"
)

SEPARATOR_REASON: Final[str] = (
    "a separator is a decision written in the file, the way the rest of a report's spelling is, and never a value a "
    "row supplies -- figures that chose their own separators would be deciding how they read"
)

_NAMESPACE_REASON: Final[str] = (
    "a namespace is what keeps one flow's ids from colliding with another's, so a namespace out of the data would "
    "let the data choose which key space its own id lands in -- and it could not be checked until the row that is "
    "malformed, by which time the ids before it have been written"
)

# Shown to an author whose namespace did not parse, so that the refusal carries the shape as well
# as the complaint: lowercase hex, hyphenated 8-4-4-4-12. The same one the manual uses, because an
# author who meets it twice should meet it spelled identically both times.
_UUID_EXAMPLE: Final[str] = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"


#: Newer polars versions add this note, naming its own internal expression, to an error. It means
#: nothing to the author of a pipeline, so it is cut from what they are told.
_ENGINE_NOTE: Final[str] = "\n\nThis error occurred in the following expression:"


def probe_pattern(name: str, pattern: str, build: Callable[[pl.Expr], pl.Expr]) -> None:
    """Ask polars whether it accepts a pattern, both ways, since polars and Python's `re` disagree on some."""
    try:
        pl.select(build(pl.lit("", dtype=pl.String)))
    except Exception as failure:
        said = str(failure).split(_ENGINE_NOTE, 1)[0]
        raise Refusal(f"{name}() was given a pattern the engine cannot compile: '{pattern}' ({said})") from None


@dataclass(frozen=True)
class Value:
    """An argument worked out for each row: a column, a literal, or another expression.

    `family` is the family it must belong to; None means the arguments must agree with each other, as in
    coalesce(). `requirement` completes a refusal ("lower() works on text"). `whole`, when set, also
    requires a whole number and completes that refusal. Text reaches the builder cast to a plain String.
    """

    family: Family | None
    requirement: str
    whole: str | None = None
    #: Refuse a zone-aware timestamp. Which day such a timestamp falls on depends on a zone, and a
    #: function that works on dates has no way to know which one the author meant.
    no_time_zone: bool = False


@dataclass(frozen=True)
class WholeNumber:
    """A whole number written in the file, from `least` to :data:`_SMALL_NUMBER_LIMIT`.

    `least` is 0 unless a function says otherwise: 1 for a position counted from 1, or the negative
    limit where a negative count means something. `nonzero` refuses 0 as well.
    """

    least: int = 0
    nonzero: bool = False

    def read(self, name: str, value: Any, position: str) -> int:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not self.least <= value <= _SMALL_NUMBER_LIMIT
            or (self.nonzero and value == 0)
        ):
            other = ", other than 0," if self.nonzero else ""
            raise Refusal(
                f"{name}() needs a whole number between {self.least} and {_SMALL_NUMBER_LIMIT}{other} as its "
                f"{position} argument"
            )
        return value


#: The most a count of characters can be either way, for a function where a negative count means something.
LARGEST_COUNT: Final[int] = _SMALL_NUMBER_LIMIT


@dataclass(frozen=True)
class QuotedText:
    """Quoted text that must be written in the file, such as a separator; the reason travels with it."""

    reason: str = REWRITE_REASON

    def read(self, name: str, value: Any, position: str) -> str:
        if not isinstance(value, str):
            raise Refusal(f"{name}() needs quoted text as its {position} argument: {self.reason}")
        return value


@dataclass(frozen=True)
class Characters:
    """Text written in the file that a function lays text out with: one character, or at least one.

    `exactly_one` is for a fill character (pad_left); otherwise the text must not be empty (split_part's
    delimiter, since text split on nothing has no parts).
    """

    exactly_one: bool = False

    def read(self, name: str, value: Any, position: str) -> str:
        if self.exactly_one:
            if not isinstance(value, str) or len(value) != 1:
                raise Refusal(
                    f"{name}() needs exactly one character, in quotes, as its {position} argument, such as '0' or ' '"
                )
            return value
        if not isinstance(value, str):
            raise Refusal(
                f"{name}() needs quoted text as its {position} argument, such as ',': where text is split is a "
                f"decision written in the file, the same on every row"
            )
        if not value:
            raise Refusal(f"{name}() was given an empty delimiter as its {position} argument; text split on nothing has no parts")
        return value


@dataclass(frozen=True)
class Choice:
    """One of a fixed set of words, quoted in the file: a decision a reviewer reads in the line."""

    options: tuple[str, ...]

    def read(self, name: str, value: Any, position: str) -> str:
        if not isinstance(value, str) or value not in self.options:
            listed = " or ".join(f"'{option}'" for option in self.options)
            raise Refusal(f"{name}() needs {listed}, in quotes, as its {position} argument")
        return value


class Pattern:
    """A regex pattern: quoted text in the file, checked by polars before any row is read."""

    def read(self, name: str, value: Any, position: str) -> str:
        if not isinstance(value, str):
            raise Refusal(
                f"{name}() needs a quoted pattern as its {position} argument, as in {name}([label], '[a-z]+'...): a "
                f"pattern is a fixed decision recorded in the file, so it cannot come out of a column"
            )
        # Ask the engine that will run the pattern whether it compiles, before any row is read.
        probe_pattern(name, value, lambda probe: probe.str.contains(value))
        return value


class DateFormat:
    """parse_date()'s format: quoted text in the file, checked by the engine before any row is read.

    The engine writes a known date and time in the format and reads it back. A format it refuses, or
    one that does not give the same date back, is refused: '%Y-%m' would read every value as the 1st.
    """

    def read(self, name: str, value: Any, position: str) -> str:
        if not isinstance(value, str):
            raise Refusal(
                f"{name}() needs a quoted format as its {position} argument, as in {name}([shipped], '%d/%m/%Y'): a "
                f"format is a fixed decision recorded in the file, so it cannot come out of a column"
            )
        try:
            written = pl.select(pl.lit(_FORMAT_PROBE).dt.strftime(value)).item()
            read_back = pl.select(pl.lit(written).str.strptime(pl.Date, value, strict=False)).item()
        except Exception as failure:
            said = str(failure).split(_ENGINE_NOTE, 1)[0]
            raise Refusal(f"{name}() was given a format the engine cannot use: '{value}' ({said})") from None
        if read_back != _FORMAT_PROBE.date():
            raise Refusal(
                f"{name}() was given the format '{value}', which does not read a whole date: a format needs a year, "
                f"month and day, as '%d/%m/%Y' does. For text such as '2026-01', add the day first: "
                f"{name}(concat([period], '-01'), '%Y-%m-%d')"
            )
        return value


# A date and time whose every part differs, so a format that drops or mixes up a part reads it back wrong.
_FORMAT_PROBE: Final[datetime] = datetime(2001, 2, 3, 4, 5, 6)

#: What each part format_date() may write stands for. Names of months and days are English on every computer.
DATE_PARTS: Final[dict[str, str]] = {
    "Y": "the year, 2026",
    "y": "the year in two digits, 26",
    "m": "the month, 01 to 12",
    "d": "the day, 01 to 31",
    "B": "the month's name, November",
    "b": "the month's short name, Nov",
    "A": "the day's name, Monday",
    "a": "the day's short name, Mon",
    "j": "the day of the year, 001 to 366",
    "H": "the hour, 00 to 23",
    "M": "the minute, 00 to 59",
    "S": "the second, 00 to 59",
    "%": "a percent sign",
}
#: The parts that are a time of day. A Date has none.
TIME_PARTS: Final[frozenset[str]] = frozenset({"H", "M", "S"})
#: Parts whose text depends on the computer's language settings.
_LOCAL_PARTS: Final[frozenset[str]] = frozenset({"c", "x", "X", "p", "P", "r"})


class TextFormat:
    """format_date()'s format: quoted text in the file, each '%' part one this library writes the same everywhere.

    Only the parts in :data:`DATE_PARTS` are taken. A part whose text follows the computer's language
    settings, such as '%c' or '%p', and a flag such as '%-d', which some computers read and others do
    not, are refused when the file loads.
    """

    def read(self, name: str, value: Any, position: str) -> str:
        if not isinstance(value, str):
            raise Refusal(
                f"{name}() needs a quoted format as its {position} argument, as in {name}([report_date], '%Y%m%d'): a "
                f"format is a fixed decision recorded in the file, so it cannot come out of a column"
            )
        allowed = " ".join(f"'%{part}'" for part in DATE_PARTS)
        parts = date_parts(value)
        for part in parts:
            if part in DATE_PARTS:
                continue
            if part in _LOCAL_PARTS:
                why = "its text follows the language settings of the computer the flow runs on"
            elif part == "":
                why = "a '%' needs a letter after it; write '%%' for a percent sign"
            elif part[0] in "-_0#^":
                why = f"a flag such as '{part[0]}' after the '%' is read by some computers and not others"
            else:
                why = "it is not one of the parts format_date() writes"
            shown = f"'%{part}'" if part else "a '%' at the end"
            raise Refusal(f"{name}() was given the format '{value}', which holds {shown}: {why}. It may use {allowed}")
        if not [part for part in parts if part != "%"]:
            raise Refusal(
                f"{name}() was given the format '{value}', which holds no part of a date, so every row would get the "
                f"same text. Use parts such as '%Y', '%m' and '%d'"
            )
        return value


def date_parts(text: str) -> list[str]:
    """Each '%' part of a format, without its '%': 'Y' for '%Y', '-d' for '%-d', '' for a '%' at the end."""
    found = []
    index = 0
    while index < len(text):
        if text[index] != "%":
            index += 1
            continue
        rest = text[index + 1 : index + 3]
        part = rest[:2] if rest[:1] in "-_0#^" and rest else rest[:1]
        found.append(part)
        index += 1 + max(len(part), 1)
    return found


class Namespace:
    """uuid5()'s first argument: a UUID in the file, checked with the same `uuid` library that makes the ids."""

    def read(self, name: str, value: Any, position: str) -> uuid.UUID:
        written = QuotedText(_NAMESPACE_REASON).read(name, value, position)
        try:
            return uuid.UUID(written)
        except ValueError as failure:
            raise Refusal(
                f"{name}() was given a namespace that is not a UUID: {written!r} ({failure}) -- write one as "
                f"'{_UUID_EXAMPLE}'"
            ) from None


@dataclass(frozen=True)
class TimeZone:
    """A time zone name, such as 'America/New_York': quoted text in the file, checked by the engine when it loads.

    `role` says what the zone is for, so a refusal of a column in its place can say why it is written in the file.
    """

    role: str

    def read(self, name: str, value: Any, position: str) -> str:
        if not isinstance(value, str):
            raise Refusal(
                f"{name}() needs a time zone in quotes as its {position} argument, such as 'America/New_York': "
                f"{self.role} is a decision written in the file, the same on every row"
            )
        # The engine reads empty text as no zone at all, so it is refused here by hand.
        if not value or not zone_is_known(value):
            raise Refusal(
                f"{name}() was given the time zone {value!r} as its {position} argument, which is not one the "
                f"engine knows; write an IANA name such as 'UTC' or 'America/New_York'"
            )
        return value


#: A placeholder name: letters, digits and underscores, as written between braces in fill()'s text.
PLACEHOLDER_NAME: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_]+")


class PlaceholderName:
    """fill()'s name for a placeholder: quoted text of letters, digits and underscores, such as 'pct'."""

    def read(self, name: str, value: Any, position: str) -> str:
        if isinstance(value, str) and PLACEHOLDER_NAME.fullmatch(value):
            return value
        given = f", not {value!r}" if isinstance(value, str) else ""
        raise Refusal(
            f"{name}() needs a placeholder name in quotes as its {position} argument, made of letters, digits and "
            f"underscores, such as 'pct'{given}: the names are written in the file, so a reader sees which "
            f"placeholder each value fills"
        )


Param = (
    Value | WholeNumber | QuotedText | Characters | Pattern | Namespace | Choice | DateFormat | TextFormat
    | PlaceholderName | TimeZone
)

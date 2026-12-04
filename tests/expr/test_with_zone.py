"""with_zone(moment, zone): a timestamp with no zone, read as the wall-clock time in a zone.

The rules pinned here, each with its mirror:

- A timestamp with no zone becomes the same wall-clock time in the zone, typed Datetime(unit, zone):
  UTC keeps the clock time, and New York's winter and summer times are the moments five and four
  hours later in UTC. The time unit is kept; a null stays null.
- The compiler knows the answer's zone and unit, so a check that needs them still runs: the answer beside a
  timestamp in another zone is refused, beside one in the same zone it is not, and a date function
  refuses it as it refuses any zoned timestamp. A nanosecond answer moved past 2262 stops.
  A typeless null gives a timestamp in the zone.
- with_zone and local_time undo each other: local_time(with_zone(t, z), z) is t, and with_zone of
  local_time gives the moment back.
- A time the zone's clocks skip, or show twice, stops the step naming the rows; never guessed. The
  same times read in UTC are not stopped, nor a null or an empty frame.
- A timestamp that already has a zone is refused, saying to use local_time; a plain one is not.
  A date, text, a number and a time are refused on the schema. Zero rows and rows alike.
- The zone is a known name written in the file: an unknown or blank name, a column or a number in
  its place is refused when the file loads; known names load. One argument or three is refused.
"""

from datetime import date, datetime, timezone

import polars as pl
import pytest

from dantron_etl.authoring import DataError, Ports, run_tool
from dantron_etl.errors import ToolError
from dantron_etl.expr import ExpressionError, compile_expr
from dantron_etl.registry import REGISTRY

UTC = timezone.utc


def _formula(frame: pl.DataFrame, value: str) -> pl.Series:
    config = {"columns": [{"name": "out", "value": value}]}
    return run_tool(REGISTRY.get("formula"), Ports({"rows": frame}), config)["rows"]["out"]


def _refused(text: str, schema: dict | None = None) -> str:
    with pytest.raises(ExpressionError) as raised:
        compile_expr(text, schema)
    return str(raised.value)


def _plain(*times: datetime | None, unit: str = "us") -> pl.Series:
    return pl.Series(list(times), dtype=pl.Datetime(unit))


class TestWithZone:
    def test_utc_keeps_the_clock_time_and_adds_the_zone(self) -> None:
        frame = pl.DataFrame({"t": _plain(datetime(2026, 12, 3, 23, 59, 59), None)})
        out = _formula(frame, "with_zone([t], 'UTC')")
        assert out.dtype == pl.Datetime("us", "UTC")
        assert out.to_list() == [datetime(2026, 12, 3, 23, 59, 59, tzinfo=UTC), None]

    @pytest.mark.parametrize(
        ("written", "moment"),
        [
            (datetime(2026, 1, 15, 12, 0), datetime(2026, 1, 15, 17, 0, tzinfo=UTC)),
            (datetime(2026, 7, 15, 12, 0), datetime(2026, 7, 15, 16, 0, tzinfo=UTC)),
        ],
        ids=["winter", "summer"],
    )
    def test_new_york_times_are_the_moments_they_name(self, written: datetime, moment: datetime) -> None:
        out = _formula(pl.DataFrame({"t": _plain(written)}), "with_zone([t], 'America/New_York')")
        assert out.dtype == pl.Datetime("us", "America/New_York")
        assert out.to_list() == [moment]  # an aware datetime compares as the instant it is

    @pytest.mark.parametrize("unit", ["ms", "us", "ns"])
    def test_the_time_unit_is_kept(self, unit: str) -> None:
        out = _formula(pl.DataFrame({"t": _plain(datetime(2026, 1, 15, 12, 0), unit=unit)}), "with_zone([t], 'UTC')")
        assert out.dtype == pl.Datetime(unit, "UTC")

    def test_a_null_stays_null(self) -> None:
        assert _formula(pl.DataFrame({"t": _plain(None, None)}), "with_zone([t], 'America/New_York')").to_list() == [
            None,
            None,
        ]

    def test_a_typeless_null_gives_a_timestamp_in_the_zone(self) -> None:
        out = _formula(pl.DataFrame({"t": pl.Series([None], dtype=pl.Null)}), "with_zone([t], 'America/New_York')")
        assert out.dtype == pl.Datetime("us", "America/New_York") and out.to_list() == [None]


class TestTheCompilerKnowsTheAnswersZone:
    def test_beside_a_timestamp_in_another_zone_it_is_refused_and_in_the_same_zone_it_is_not(self) -> None:
        schema = {"t": pl.Datetime("us"), "z": pl.Datetime("us", "America/New_York")}
        said = _refused("greatest(with_zone([t], 'UTC'), [z])", schema)
        assert "time zone" in said, said
        compile_expr("greatest(with_zone([t], 'America/New_York'), [z])", schema)

    def test_a_nanosecond_answer_moved_past_2262_stops_rather_than_wraps(self) -> None:
        """The answer's unit is known too: a later check reads it to find a move the unit cannot hold."""
        frame = pl.DataFrame({"t": _plain(datetime(2262, 1, 1), unit="ns"), "n": [200]})
        moved = "add_days(local_time(with_zone([t], 'UTC'), 'UTC'), [n])"
        with pytest.raises(DataError):
            _formula(frame, moved)
        assert _formula(frame.with_columns(n=pl.lit(10)), moved).to_list() == [datetime(2262, 1, 11)]

    def test_a_date_function_refuses_it_as_it_refuses_any_zoned_timestamp(self) -> None:
        said = _refused("month_end(with_zone([t], 'UTC'))", {"t": pl.Datetime("us")})
        assert "time zone 'UTC'" in said, said
        compile_expr("month_end([t])", {"t": pl.Datetime("us")})


class TestRoundTrips:
    TIMES = [datetime(2026, 1, 15, 12, 0), datetime(2026, 7, 15, 23, 30), datetime(2026, 12, 31, 23, 59, 59), None]

    @pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Kolkata"])
    def test_local_time_of_with_zone_gives_the_times_back(self, zone: str) -> None:
        frame = pl.DataFrame({"t": _plain(*self.TIMES)})
        out = _formula(frame, f"local_time(with_zone([t], '{zone}'), '{zone}')")
        assert out.dtype == pl.Datetime("us") and out.to_list() == self.TIMES

    def test_with_zone_of_local_time_gives_the_moment_back(self) -> None:
        moments = _plain(*self.TIMES).dt.replace_time_zone("UTC")
        out = _formula(pl.DataFrame({"z": moments}), "with_zone(local_time([z], 'America/New_York'), 'America/New_York')")
        assert out.to_list() == moments.to_list()


class TestClockChanges:
    @pytest.mark.parametrize(
        "unclear",
        [datetime(2026, 3, 8, 2, 30), datetime(2026, 11, 1, 1, 30)],
        ids=["skipped-in-spring", "shown-twice-in-autumn"],
    )
    def test_a_time_the_clocks_skip_or_show_twice_stops_the_step_naming_the_rows(self, unclear: datetime) -> None:
        frame = pl.DataFrame({"code": ["a", "b", "c"], "t": [datetime(2026, 1, 15, 12, 0), unclear, None]})
        with pytest.raises(DataError) as raised:
            _formula(frame, "with_zone([t], 'America/New_York')")
        said = str(raised.value)
        assert "with_zone()" in said and "'America/New_York'" in said and "skip, or show twice" in said, said
        assert f"date'{unclear.isoformat()}'" in said, said
        assert raised.value.offending_rows == 1 and "'code': 'b'" in said

    @pytest.mark.parametrize("unclear", [datetime(2026, 3, 8, 2, 30), datetime(2026, 11, 1, 1, 30)])
    def test_the_same_times_read_in_utc_are_not_stopped(self, unclear: datetime) -> None:
        out = _formula(pl.DataFrame({"t": [unclear]}), "with_zone([t], 'UTC')")
        assert out.to_list() == [unclear.replace(tzinfo=UTC)]

    def test_a_null_and_an_empty_frame_are_not_stopped(self) -> None:
        frame = pl.DataFrame({"t": _plain(None)})
        assert _formula(frame, "with_zone([t], 'America/New_York')").to_list() == [None]
        assert _formula(frame.head(0), "with_zone([t], 'America/New_York')").to_list() == []


class TestRefusals:
    @pytest.mark.parametrize("rows", [0, 1])
    def test_a_timestamp_that_already_has_a_zone_is_refused_and_a_plain_one_is_not(self, rows: int) -> None:
        moment = datetime(2026, 1, 1, 12)
        zoned = pl.DataFrame({"t": _plain(moment).dt.replace_time_zone("Europe/Paris")}).head(rows)
        with pytest.raises(ToolError) as raised:
            _formula(zoned, "with_zone([t], 'UTC')")
        said = str(raised.value)
        assert "time zone 'Europe/Paris'" in said and "already says so" in said and "local_time(" in said, said
        assert _formula(pl.DataFrame({"t": _plain(moment)}).head(rows), "with_zone([t], 'UTC')").len() == rows

    @pytest.mark.parametrize(
        ("column", "said"),
        [
            (pl.Series([date(2026, 1, 1)]), "a date has no time of day"),
            (pl.Series(["2026-01-01 12:00"]), "read text as a Datetime first with the cast_columns tool"),
            (pl.Series([12]), "reads a timestamp"),
            (pl.Series([None], dtype=pl.Time), "holds Time"),
        ],
        ids=["date", "text", "number", "time"],
    )
    @pytest.mark.parametrize("rows", [0, 1])
    def test_anything_but_a_timestamp_is_refused_on_the_schema(self, column: pl.Series, said: str, rows: int) -> None:
        frame = pl.DataFrame({"t": column}).head(rows)
        with pytest.raises(ToolError) as raised:
            _formula(frame, "with_zone([t], 'UTC')")
        assert "with_zone()" in str(raised.value) and said in str(raised.value), str(raised.value)

    @pytest.mark.parametrize("zone", ["America/Nowhere", "Mars/Base", "", " "])
    def test_an_unknown_or_blank_zone_is_refused_when_the_file_loads(self, zone: str) -> None:
        said = _refused(f"with_zone([t], '{zone}')")
        assert "not one the engine knows" in said and "as its second argument" in said, said

    @pytest.mark.parametrize("text", ["with_zone([t], [zone])", "with_zone([t], 5)"])
    def test_a_zone_not_written_in_the_file_is_refused_when_it_loads(self, text: str) -> None:
        assert "needs a time zone in quotes as its second argument" in _refused(text)

    @pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Kolkata", "Europe/London"])
    def test_a_known_zone_loads(self, zone: str) -> None:
        compile_expr(f"with_zone([t], '{zone}')")

    @pytest.mark.parametrize("arguments", ["[t]", "[t], 'UTC', 'UTC'"])
    def test_one_argument_or_three_is_refused(self, arguments: str) -> None:
        assert "takes exactly 2 arguments" in _refused(f"with_zone({arguments})")

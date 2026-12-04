"""from_epoch(count, unit) and local_time(moment, zone [, written_in]): counts since 1970 and wall clocks.

The rules pinned here, each with its mirror:

- from_epoch reads a count of 's', 'ms' or 'us' since 1970-01-01 UTC as a moment in UTC, typed
  Datetime('us', 'UTC'). The three units agree on the same moment; a negative count is before 1970;
  a null stays null. Every whole-number type is read; nothing else is.
- The unit is one of the three, written in the file. Anything else, or a column, is refused when the
  file loads, naming the units; each of the three is taken.
- A decimal (Float or Decimal) is refused on the schema, saying to round and convert it; text is
  refused saying to read it as Int64 with cast_columns; a date, a time and a duration are refused.
  Zero rows and rows are refused alike; a whole number with zero rows is not refused.
- A count landing outside the years 1 to 9999 stops the step, naming the values and the unit. The
  last count inside each end works, the first outside stops. A count too large to multiply stops; it
  never wraps round. A null and an empty frame are not stopped.
- local_time gives the wall-clock time in a zone as a timestamp with no zone, in the moment's time
  unit: winter and summer either side of both 2026 US clock changes, a half-hour zone, UTC, and a
  moment whose local date is the day before its UTC date. The compiler knows the answer's type, so a
  check that needs it (a date beside it, a nanosecond timestamp moved past 2262) still runs.
- A timestamp with no zone is refused unless a third argument says where it was written; then it is
  read there, and a time that zone's clocks skip or show twice stops the step, naming the rows. The
  same times written in UTC are not stopped. A third argument beside a zoned timestamp is refused.
- Both zones are known names, written in the file: an unknown name or a column is refused when the
  file loads, in either place. A date, text, a time and a number are refused as the moment.
- from_epoch feeds local_time, and the cookbook's recipe for /Date(...)/ text runs end to end.
"""

import re
from datetime import date, datetime, timezone
from pathlib import Path

import polars as pl
import pytest
import yaml

from dantron_etl import load_pipeline, run_pipeline
from dantron_etl.authoring import DataError, Ports, run_tool
from dantron_etl.errors import ToolError
from dantron_etl.expr import ExpressionError, compile_expr
from dantron_etl.paths import project_root
from dantron_etl.registry import REGISTRY

UTC = timezone.utc
NEW_YEAR = datetime(2026, 1, 1, tzinfo=UTC)


def _values(frame: pl.DataFrame, text: str) -> list:
    return frame.select(compile_expr(text, frame.schema).alias("out"))["out"].to_list()


def _formula(frame: pl.DataFrame, value: str) -> pl.Series:
    config = {"columns": [{"name": "out", "value": value}]}
    return run_tool(REGISTRY.get("formula"), Ports({"rows": frame}), config)["rows"]["out"]


def _refused(text: str, schema: dict | None = None) -> str:
    with pytest.raises(ExpressionError) as raised:
        compile_expr(text, schema)
    return str(raised.value)


def _zoned(*moments: datetime | None, zone: str = "UTC", unit: str = "us") -> pl.Series:
    return pl.Series(list(moments), dtype=pl.Datetime(unit)).dt.replace_time_zone(zone)


# ---------------------------------------------------------------------------- from_epoch


class TestFromEpoch:
    def test_the_three_units_name_the_same_moment(self) -> None:
        frame = pl.DataFrame({"s": [1767225600], "ms": [1767225600000], "us": [1767225600000000]})
        for unit in ("s", "ms", "us"):
            out = _formula(frame, f"from_epoch([{unit}], '{unit}')")
            assert out.dtype == pl.Datetime("us", "UTC")
            assert out.to_list() == [NEW_YEAR]

    def test_a_negative_count_is_before_1970_and_a_null_stays_null(self) -> None:
        frame = pl.DataFrame({"ms": [-1000, 0, None, 1767225600123]})
        assert _formula(frame, "from_epoch([ms], 'ms')").to_list() == [
            datetime(1969, 12, 31, 23, 59, 59, tzinfo=UTC),
            datetime(1970, 1, 1, tzinfo=UTC),
            None,
            datetime(2026, 1, 1, 0, 0, 0, 123_000, tzinfo=UTC),
        ]

    @pytest.mark.parametrize(
        "dtype", [pl.Int8, pl.Int16, pl.Int32, pl.Int64, pl.UInt8, pl.UInt16, pl.UInt32, pl.UInt64]
    )
    def test_every_whole_number_type_is_read(self, dtype: pl.DataType) -> None:
        frame = pl.DataFrame({"n": pl.Series([100], dtype=dtype)})
        assert _formula(frame, "from_epoch([n], 's')").to_list() == [datetime(1970, 1, 1, 0, 1, 40, tzinfo=UTC)]

    def test_a_number_written_in_the_file_is_read(self) -> None:
        assert _values(pl.DataFrame({"x": [1]}), "from_epoch(1767225600, 's')") == [NEW_YEAR]

    @pytest.mark.parametrize("unit", ["'m'", "'ns'", "'S'", "'MS'", "''", "'seconds'", "[n]", "1000"])
    def test_a_unit_other_than_the_three_is_refused_when_the_file_loads(self, unit: str) -> None:
        said = _refused(f"from_epoch([n], {unit})")
        assert "from_epoch()" in said and "'s' or 'ms' or 'us'" in said, said

    @pytest.mark.parametrize("unit", ["s", "ms", "us"])
    def test_each_of_the_three_units_loads(self, unit: str) -> None:
        compile_expr(f"from_epoch([n], '{unit}')")

    @pytest.mark.parametrize(
        ("dtype", "said"),
        [
            (pl.Float64, "round it and convert it to Int64"),
            (pl.Float32, "round it and convert it to Int64"),
            (pl.Decimal(18, 2), "round it and convert it to Int64"),
            (pl.Decimal(18, 0), "round it and convert it to Int64"),
            (pl.String, "as Int64 first with the cast_columns tool"),
            (pl.Date, "whole number"),
            (pl.Boolean, "whole number"),
            (pl.Time, "holds Time"),
            (pl.Duration("us"), "holds Duration"),
        ],
    )
    @pytest.mark.parametrize("rows", [0, 2])
    def test_anything_but_a_whole_number_is_refused_on_the_schema(self, dtype: pl.DataType, said: str, rows: int) -> None:
        frame = pl.DataFrame({"n": pl.Series([None, None], dtype=dtype)}).head(rows)
        with pytest.raises(ToolError) as raised:
            _formula(frame, "from_epoch([n], 's')")
        assert "from_epoch()" in str(raised.value) and said in str(raised.value), str(raised.value)

    @pytest.mark.parametrize("rows", [0, 2])
    def test_a_whole_number_is_not_refused_with_rows_or_without(self, rows: int) -> None:
        frame = pl.DataFrame({"n": pl.Series([1, None], dtype=pl.Int64)}).head(rows)
        assert _formula(frame, "from_epoch([n], 's')").len() == rows


class TestFromEpochAtTheEdges:
    """The years 1 to 9999, as parse_date reads dates. Outside them the step stops; it never wraps round."""

    FIRST = datetime(1, 1, 1, tzinfo=UTC)
    LAST_SECOND = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("unit", "first", "last"),
        [
            ("s", -62_135_596_800, 253_402_300_799),
            ("ms", -62_135_596_800_000, 253_402_300_799_999),
            ("us", -62_135_596_800_000_000, 253_402_300_799_999_999),
        ],
    )
    def test_the_last_count_inside_each_end_works_and_the_next_stops(self, unit: str, first: int, last: int) -> None:
        frame = pl.DataFrame({"code": ["a", "b"], "n": [first, last]})
        out = _formula(frame, f"from_epoch([n], '{unit}')").to_list()
        assert out[0] == self.FIRST
        assert out[1].replace(microsecond=0) == self.LAST_SECOND
        for outside in (first - 1, last + 1):
            beyond = pl.DataFrame({"code": ["a", "b", "c"], "n": [0, outside, None]})
            with pytest.raises(DataError) as raised:
                _formula(beyond, f"from_epoch([n], '{unit}')")
            said = str(raised.value)
            assert "from_epoch()" in said and f"'{unit}'" in said and str(outside) in said, said
            assert "1 to 9999" in said and raised.value.offending_rows == 1

    @pytest.mark.parametrize(
        ("dtype", "count"), [(pl.Int64, 2**63 - 1), (pl.Int64, -(2**63)), (pl.UInt64, 2**64 - 1)]
    )
    def test_a_count_too_large_to_multiply_stops_rather_than_wraps(self, dtype: pl.DataType, count: int) -> None:
        frame = pl.DataFrame({"n": pl.Series([count], dtype=dtype)})
        with pytest.raises(DataError) as raised:
            _formula(frame, "from_epoch([n], 's')")
        assert str(count) in str(raised.value)

    def test_a_count_of_milliseconds_read_as_seconds_stops_and_says_to_check_the_unit(self) -> None:
        frame = pl.DataFrame({"n": [1767225600000]})
        with pytest.raises(DataError) as raised:
            _formula(frame, "from_epoch([n], 's')")
        assert "Check that 's' is the unit" in str(raised.value)
        assert _formula(frame, "from_epoch([n], 'ms')").to_list() == [NEW_YEAR]

    def test_a_null_and_an_empty_frame_are_not_stopped(self) -> None:
        frame = pl.DataFrame({"n": pl.Series([None], dtype=pl.Int64)})
        assert _formula(frame, "from_epoch([n], 's')").to_list() == [None]
        assert _formula(frame.head(0), "from_epoch([n], 's')").to_list() == []


# ---------------------------------------------------------------------------- local_time

# 2026 in New York: clocks go forward at 07:00 UTC on 8 March and back at 06:00 UTC on 1 November.
NEW_YORK_CASES = [
    (datetime(2026, 1, 15, 17, 0), datetime(2026, 1, 15, 12, 0)),  # winter, EST, -5
    (datetime(2026, 3, 8, 6, 59), datetime(2026, 3, 8, 1, 59)),  # the last minute of winter
    (datetime(2026, 3, 8, 7, 0), datetime(2026, 3, 8, 3, 0)),  # the first minute of summer, EDT, -4
    (datetime(2026, 7, 15, 16, 0), datetime(2026, 7, 15, 12, 0)),  # summer
    (datetime(2026, 11, 1, 5, 59), datetime(2026, 11, 1, 1, 59)),  # the last minute of summer
    (datetime(2026, 11, 1, 6, 0), datetime(2026, 11, 1, 1, 0)),  # back to winter: 01:00 again
]


class TestLocalTime:
    @pytest.mark.parametrize(("moment", "local"), NEW_YORK_CASES)
    def test_winter_and_summer_either_side_of_each_change_of_clocks(self, moment: datetime, local: datetime) -> None:
        frame = pl.DataFrame({"paid_at": _zoned(moment)})
        out = _formula(frame, "local_time([paid_at], 'America/New_York')")
        assert out.dtype == pl.Datetime("us") and out.to_list() == [local]

    def test_a_moment_just_after_midnight_utc_falls_on_the_day_before_in_new_york(self) -> None:
        """The business-day case: 03:30 UTC on 1 February is 22:30 on 31 January in New York."""
        frame = pl.DataFrame({"paid_at": _zoned(datetime(2026, 2, 1, 3, 30))})
        assert _formula(frame, "local_time([paid_at], 'America/New_York')").to_list() == [datetime(2026, 1, 31, 22, 30)]
        assert _formula(frame, "month_end(local_time([paid_at], 'America/New_York'))").to_list() == [date(2026, 1, 31)]
        assert _formula(frame, "month_end(local_time([paid_at], 'UTC'))").to_list() == [date(2026, 2, 28)]

    def test_a_zone_half_an_hour_off_the_hour(self) -> None:
        frame = pl.DataFrame({"paid_at": _zoned(datetime(2026, 1, 1, 0, 0), datetime(2026, 6, 30, 20, 0))})
        assert _formula(frame, "local_time([paid_at], 'Asia/Kolkata')").to_list() == [
            datetime(2026, 1, 1, 5, 30),
            datetime(2026, 7, 1, 1, 30),
        ]

    def test_utc_gives_the_same_wall_time_without_its_zone(self) -> None:
        frame = pl.DataFrame({"paid_at": _zoned(datetime(2026, 3, 8, 7, 0), None)})
        out = _formula(frame, "local_time([paid_at], 'UTC')")
        assert out.dtype == pl.Datetime("us") and out.to_list() == [datetime(2026, 3, 8, 7, 0), None]

    def test_a_moment_in_another_zone_is_read_as_the_moment_it_is(self) -> None:
        frame = pl.DataFrame({"paid_at": _zoned(datetime(2026, 7, 15, 18, 0), zone="Europe/Paris")})
        assert _formula(frame, "local_time([paid_at], 'America/New_York')").to_list() == [datetime(2026, 7, 15, 12, 0)]

    @pytest.mark.parametrize("unit", ["ms", "us", "ns"])
    def test_the_time_unit_is_kept(self, unit: str) -> None:
        frame = pl.DataFrame({"paid_at": _zoned(datetime(2026, 1, 15, 17, 0), unit=unit)})
        out = _formula(frame, "local_time([paid_at], 'America/New_York')")
        assert out.dtype == pl.Datetime(unit) and out.to_list() == [datetime(2026, 1, 15, 12, 0)]

    def test_a_null_stays_null(self) -> None:
        frame = pl.DataFrame({"paid_at": _zoned(None, None)})
        assert _formula(frame, "local_time([paid_at], 'America/New_York')").to_list() == [None, None]


class TestTheCompilerKnowsTheAnswersType:
    """Checks downstream read local_time's type; a wrong or missing one would let them pass quietly."""

    def test_the_answer_beside_a_date_is_refused_as_a_timestamp_beside_a_date(self) -> None:
        schema = {"paid_at": pl.Datetime("us", "UTC")}
        said = _refused("local_time([paid_at], 'UTC') = date'2026-01-01'", schema)
        assert "a timestamp" in said and "midnight" in said, said
        compile_expr("local_time([paid_at], 'UTC') >= date'2026-01-01'", schema)

    def test_a_nanosecond_answer_moved_past_2262_stops_rather_than_wraps(self) -> None:
        frame = pl.DataFrame({"paid_at": _zoned(datetime(2262, 1, 1), unit="ns"), "n": [200]})
        with pytest.raises(DataError):
            _formula(frame, "add_days(local_time([paid_at], 'UTC'), [n])")
        assert _formula(frame.with_columns(n=pl.lit(10)), "add_days(local_time([paid_at], 'UTC'), [n])").to_list() == [
            datetime(2262, 1, 11)
        ]


class TestWrittenIn:
    """A timestamp with no zone is read as written in the third argument's zone."""

    def test_times_written_in_utc_give_what_the_same_moments_in_utc_give(self) -> None:
        moments = [moment for moment, _ in NEW_YORK_CASES]
        plain = pl.DataFrame({"paid_at": moments})
        zoned = pl.DataFrame({"paid_at": _zoned(*moments)})
        assert _formula(plain, "local_time([paid_at], 'America/New_York', 'UTC')").to_list() == (
            _formula(zoned, "local_time([paid_at], 'America/New_York')").to_list()
        )

    def test_times_written_in_new_york_shown_in_london(self) -> None:
        plain = pl.DataFrame({"t": [datetime(2026, 3, 8, 1, 59), datetime(2026, 3, 8, 3, 0), None]})
        assert _formula(plain, "local_time([t], 'Europe/London', 'America/New_York')").to_list() == [
            datetime(2026, 3, 8, 6, 59),
            datetime(2026, 3, 8, 7, 0),
            None,
        ]

    @pytest.mark.parametrize(
        "unclear",
        [datetime(2026, 3, 8, 2, 30), datetime(2026, 11, 1, 1, 30)],
        ids=["skipped-in-spring", "shown-twice-in-autumn"],
    )
    def test_a_time_the_clocks_skip_or_show_twice_stops_the_step_naming_the_rows(self, unclear: datetime) -> None:
        frame = pl.DataFrame({"code": ["a", "b", "c"], "t": [datetime(2026, 1, 15, 12, 0), unclear, None]})
        with pytest.raises(DataError) as raised:
            _formula(frame, "local_time([t], 'UTC', 'America/New_York')")
        said = str(raised.value)
        assert "local_time()" in said and "'America/New_York'" in said and "skip, or show twice" in said, said
        assert f"date'{unclear.isoformat()}'" in said, said
        assert raised.value.offending_rows == 1 and "'code': 'b'" in said

    @pytest.mark.parametrize("unclear", [datetime(2026, 3, 8, 2, 30), datetime(2026, 11, 1, 1, 30)])
    def test_the_same_times_written_in_utc_are_not_stopped(self, unclear: datetime) -> None:
        frame = pl.DataFrame({"t": [unclear]})
        assert _formula(frame, "local_time([t], 'UTC', 'UTC')").to_list() == [unclear]

    def test_an_empty_frame_and_a_null_are_not_stopped(self) -> None:
        frame = pl.DataFrame({"t": pl.Series([None], dtype=pl.Datetime("us"))})
        assert _formula(frame, "local_time([t], 'UTC', 'America/New_York')").to_list() == [None]
        assert _formula(frame.head(0), "local_time([t], 'UTC', 'America/New_York')").to_list() == []


class TestLocalTimeRefusals:
    @pytest.mark.parametrize("rows", [0, 1])
    def test_a_timestamp_with_no_zone_is_refused_without_a_third_argument(self, rows: int) -> None:
        frame = pl.DataFrame({"t": [datetime(2026, 1, 1, 12)]}).head(rows)
        with pytest.raises(ToolError) as raised:
            _formula(frame, "local_time([t], 'America/New_York')")
        assert "no time zone" in str(raised.value) and "third argument" in str(raised.value)
        assert _formula(frame, "local_time([t], 'America/New_York', 'UTC')").len() == rows

    @pytest.mark.parametrize("rows", [0, 1])
    def test_a_third_argument_beside_a_zoned_timestamp_is_refused(self, rows: int) -> None:
        frame = pl.DataFrame({"t": _zoned(datetime(2026, 1, 1, 12))}).head(rows)
        with pytest.raises(ToolError) as raised:
            _formula(frame, "local_time([t], 'America/New_York', 'UTC')")
        assert "time zone 'UTC'" in str(raised.value) and "Take out the third argument" in str(raised.value)
        assert _formula(frame, "local_time([t], 'America/New_York')").len() == rows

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
            _formula(frame, "local_time([t], 'UTC')")
        assert "local_time()" in str(raised.value) and said in str(raised.value), str(raised.value)

    @pytest.mark.parametrize(
        ("text", "position"),
        [
            ("local_time([t], 'America/Nowhere')", "second"),
            ("local_time([t], 'EST5EDT_NOT')", "second"),
            ("local_time([t], '')", "second"),
            ("local_time([t], 'UTC', 'Mars/Base')", "third"),
        ],
    )
    def test_an_unknown_zone_is_refused_when_the_file_loads(self, text: str, position: str) -> None:
        said = _refused(text)
        assert "not one the engine knows" in said and f"as its {position} argument" in said, said

    @pytest.mark.parametrize(
        ("text", "position"),
        [("local_time([t], [zone])", "second"), ("local_time([t], 'UTC', [zone])", "third"), ("local_time([t], 5)", "second")],
    )
    def test_a_zone_not_written_in_the_file_is_refused_when_it_loads(self, text: str, position: str) -> None:
        said = _refused(text)
        assert f"needs a time zone in quotes as its {position} argument" in said, said

    @pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Kolkata", "Europe/London"])
    def test_a_known_zone_loads_in_either_place(self, zone: str) -> None:
        compile_expr(f"local_time([t], '{zone}')")
        compile_expr(f"local_time([t], 'UTC', '{zone}')")

    @pytest.mark.parametrize("arguments", ["[t]", "[t], 'UTC', 'UTC', 'UTC'"])
    def test_one_argument_or_four_is_refused(self, arguments: str) -> None:
        assert "takes 2 or 3 arguments" in _refused(f"local_time({arguments})")


# ---------------------------------------------------------------------------- together


class TestTogether:
    def test_from_epoch_feeds_local_time(self) -> None:
        frame = pl.DataFrame({"created_ms": [1767225600000, 1783296000000, None]})
        out = _formula(frame, "local_time(from_epoch([created_ms], 'ms'), 'America/New_York')")
        assert out.to_list() == [datetime(2025, 12, 31, 19, 0), datetime(2026, 7, 5, 20, 0), None]

    def test_format_date_writes_a_from_epoch_moment_in_utc(self) -> None:
        frame = pl.DataFrame({"created_ms": [1767225600000]})
        assert _formula(frame, "format_date(from_epoch([created_ms], 'ms'), '%Y-%m-%d %H:%M')").to_list() == [
            "2026-01-01 00:00"
        ]

    def test_the_cookbook_recipe_for_date_text_runs(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The cookbook's block is run, not only loaded: regex_extract, cast_columns, from_epoch, local_time."""
        cookbook = (project_root(__file__) / "docs" / "cookbook.md").read_text(encoding="utf8")
        section = cookbook.split("## A moment written as a count since 1970", 1)[1]
        block = re.search(r"```yaml\r?\n(.*?)```", section, re.DOTALL)
        assert block is not None
        (tmp_path / "data").mkdir()
        (tmp_path / "output").mkdir()
        (tmp_path / "data" / "payments.csv").write_bytes(
            b"invoice,created\nA-1,/Date(1767225600000+0000)/\nA-2,/Date(-1000+0000)/\nA-3,\n"
        )
        monkeypatch.chdir(tmp_path)
        run_pipeline(load_pipeline(yaml.safe_load(block[1])))
        written = pl.read_csv(tmp_path / "output" / "payment_times.csv")
        assert written["created_local"].to_list() == ["2025-12-31T19:00:00.000000", "1969-12-31T18:59:59.000000", None]
        assert written["created_ms"].to_list() == [1767225600000, -1000, None]


class TestToolsShareTheZoneCheck:
    """cast_columns' in_zone and local_time() ask the same question of a zone name, so they cannot disagree."""

    @pytest.mark.parametrize(("zone", "refused"), [("Mars/Base", True), ("America/New_York", False)])
    def test_an_unknown_zone_in_a_tool_is_refused_and_a_known_one_is_not(self, zone: str, refused: bool) -> None:
        frame = pl.DataFrame({"t": _zoned(datetime(2026, 2, 1, 3, 30))})
        config = {"columns": [{"column": "t", "type": "Date", "in_zone": zone}]}
        if not refused:
            out = run_tool(REGISTRY.get("cast_columns"), Ports({"rows": frame}), config)["rows"]["t"]
            assert out.to_list() == [date(2026, 1, 31)]
            return
        with pytest.raises(ToolError) as raised:
            run_tool(REGISTRY.get("cast_columns"), Ports({"rows": frame}), config)
        assert "'columns[0].in_zone'" in str(raised.value) and "'Mars/Base'" in str(raised.value)


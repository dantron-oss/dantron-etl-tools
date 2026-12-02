"""format_date(date, format): a date or timestamp written as text, the counterpart of parse_date.

The rules pinned here, each with its mirror:

- Each part the format may hold writes what it says, on a Date and on a timestamp; a null gives
  null, on either.
- Month and day names are English, whatever the computer's language settings.
- A part outside the list is refused when the file loads, naming it: one that follows the
  language settings ('%c', '%p' ...), a flag ('%-d'), an unknown letter, a '%' at the end. Every
  part on the list is taken.
- A format with no part of a date is refused; one part is enough.
- A time of day ('%H', '%M', '%S') on a Date is refused on the schema, with no row read and with
  rows alike; the same parts on a timestamp are written.
- The format is quoted text in the file, never a column.
- The first argument is a date or a timestamp: text, a number and a time of day alone are refused.
- A timestamp in a time zone is written in its own zone.
"""

import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import polars as pl
import pytest

import dantron_etl
from dantron_etl.authoring import Ports, run_tool
from dantron_etl.errors import ToolError
from dantron_etl.expr import ExpressionError, compile_expr
from dantron_etl.expr.arguments import DATE_PARTS
from dantron_etl.registry import REGISTRY

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

FRAME = pl.DataFrame(
    {
        "d": [date(2026, 11, 30), None],
        "t": [datetime(2026, 12, 1, 13, 4, 5), None],
    }
)


def _values(frame: pl.DataFrame, text: str) -> list:
    return frame.select(compile_expr(text, frame.schema).alias("out"))["out"].to_list()


def _formula(frame: pl.DataFrame, value: str) -> list:
    config = {"columns": [{"name": "out", "value": value}]}
    return run_tool(REGISTRY.get("formula"), Ports({"rows": frame}), config)["rows"]["out"].to_list()


def _refused(text: str, schema: dict | None = None) -> str:
    with pytest.raises(ExpressionError) as raised:
        compile_expr(text, FRAME.schema if schema is None else schema)
    return str(raised.value)


class TestWhatEachPartWrites:
    @pytest.mark.parametrize(
        ("format_", "expected"),
        [
            ("%Y%m%d", "20261130"),
            ("%B", "November"),
            ("%b", "Nov"),
            ("%A", "Monday"),
            ("%a", "Mon"),
            ("%j", "334"),
            ("%y", "26"),
            ("%d/%m/%Y", "30/11/2026"),
            ("Bundle_%Y%m%d", "Bundle_20261130"),
            ("%m%%", "11%"),
        ],
    )
    def test_on_a_date(self, format_: str, expected: str) -> None:
        assert _values(FRAME, f"format_date([d], '{format_}')") == [expected, None]

    def test_on_a_timestamp_with_its_time_of_day(self) -> None:
        assert _values(FRAME, "format_date([t], '%Y-%m-%d %H:%M:%S %B')") == ["2026-12-01 13:04:05 December", None]

    def test_the_answer_is_text_even_on_an_empty_frame(self) -> None:
        answer = FRAME.head(0).select(compile_expr("format_date([d], '%B')", FRAME.schema).alias("out"))["out"]
        assert answer.dtype == pl.String and answer.to_list() == []

    def test_every_month_and_day_has_its_english_name(self) -> None:
        firsts = pl.DataFrame({"d": [date(2026, month, 1) for month in range(1, 13)]})
        assert _values(firsts, "format_date([d], '%B')") == MONTHS
        assert _values(firsts, "format_date([d], '%b')") == [name[:3] for name in MONTHS]
        week = pl.DataFrame({"d": [date(2026, 11, day) for day in range(24, 31)]})  # 24 November 2026 is a Tuesday
        assert _values(week, "format_date([d], '%A')") == DAYS[1:] + DAYS[:1]
        assert _values(week, "format_date([d], '%a')") == [name[:3] for name in DAYS[1:] + DAYS[:1]]

    def test_parse_date_reads_back_what_format_date_writes(self) -> None:
        assert _values(FRAME, "parse_date(format_date([d], '%Y%m%d'), '%Y%m%d')") == [date(2026, 11, 30), None]

    def test_a_timestamp_in_a_time_zone_is_written_in_its_own_zone(self) -> None:
        zoned = pl.DataFrame({"t": [datetime(2026, 11, 30, 20, 0)]}).with_columns(
            pl.col("t").dt.replace_time_zone("UTC").dt.convert_time_zone("Asia/Tokyo")
        )
        assert _values(zoned, "format_date([t], '%Y%m%d %H')") == ["20261201 05"]

    def test_it_works_in_a_step(self) -> None:
        assert _formula(FRAME, "format_date([d], '%b %Y')") == ["Nov 2026", None]


class TestEnglishWhateverTheLanguageSettings:
    """Month and day names do not follow the computer's language settings.

    polars writes dates with the Rust library chrono, which is built without its locale feature:
    it carries English names only and never reads the C library's locale or LANG, LC_ALL or LC_TIME.
    The first test sets another locale in this process where the computer has one installed (many
    Linux images have none, so it may be skipped); the second always runs, with the settings given
    to a fresh interpreter, which reads them at start.
    """

    def test_with_another_locale_set_in_this_process(self) -> None:
        import locale

        before = locale.setlocale(locale.LC_ALL)
        for candidate in ("de_DE.UTF-8", "de_DE.utf8", "fr_FR.UTF-8", "fr_FR.utf8", "es_ES.UTF-8", "de-DE", "German_Germany.1252", "fr-FR"):
            try:
                locale.setlocale(locale.LC_ALL, candidate)
            except locale.Error:
                continue
            try:
                # Some systems accept a locale name and keep English names; such a locale proves nothing.
                if date(2026, 11, 30).strftime("%B") == "November":
                    continue
                assert _values(FRAME, "format_date([d], '%B %b %A %a')") == ["November Nov Monday Mon", None]
            finally:
                locale.setlocale(locale.LC_ALL, before)
            return
        pytest.skip("no locale that changes month names is installed on this computer; the next test covers the settings a run is started with")

    def test_with_other_language_settings_given_to_a_new_run(self) -> None:
        source = str(Path(dantron_etl.__file__).parents[1])
        script = (
            "import locale, datetime\n"
            "try:\n    locale.setlocale(locale.LC_ALL, '')\nexcept locale.Error:\n    pass\n"
            "import polars as pl\n"
            "from dantron_etl.expr import compile_expr\n"
            "frame = pl.DataFrame({'d': [datetime.date(2026, 11, 30)]})\n"
            "print(frame.select(compile_expr(\"format_date([d], '%B %b %A %a')\", frame.schema))[0, 0])\n"
        )
        settings = {"LANG": "de_DE.UTF-8", "LC_ALL": "de_DE.UTF-8", "LC_TIME": "de_DE.UTF-8", "PYTHONPATH": source}
        done = subprocess.run([sys.executable, "-c", script], env={**os.environ, **settings}, capture_output=True, text=True, check=True)
        assert done.stdout.strip() == "November Nov Monday Mon", done.stderr


class TestTheFormat:
    @pytest.mark.parametrize("part", sorted(DATE_PARTS))
    def test_every_part_on_the_list_is_taken(self, part: str) -> None:
        # A timestamp, so the parts of a time of day are taken too; '%%' beside a part of a date.
        compile_expr(f"format_date([t], '%Y %{part}')", FRAME.schema)

    @pytest.mark.parametrize(
        ("format_", "shown", "said"),
        [
            ("%c", "'%c'", "language settings"),
            ("%x", "'%x'", "language settings"),
            ("%X", "'%X'", "language settings"),
            ("%p", "'%p'", "language settings"),
            ("%P", "'%P'", "language settings"),
            ("%r", "'%r'", "language settings"),
            ("%-d", "'%-d'", "some computers"),
            ("%_m", "'%_m'", "some computers"),
            ("%#d", "'%#d'", "some computers"),
            ("%^B", "'%^B'", "some computers"),
            ("%Y%", "a '%' at the end", "'%%'"),
            ("%e", "'%e'", "not one of the parts"),
            ("%Q", "'%Q'", "not one of the parts"),
            ("%f", "'%f'", "not one of the parts"),
            ("%Z", "'%Z'", "not one of the parts"),
            ("%U", "'%U'", "not one of the parts"),
        ],
    )
    def test_a_part_off_the_list_is_refused_naming_it(self, format_: str, shown: str, said: str) -> None:
        message = _refused(f"format_date([t], '%Y {format_}')")
        assert shown in message and said in message and "'%Y'" in message, message

    def test_a_refused_part_after_a_percent_sign_is_still_found(self) -> None:
        assert "'%c'" in _refused("format_date([d], '%%%c')")
        assert _values(FRAME, "format_date([d], '%%c%d')") == ["%c30", None]

    @pytest.mark.parametrize("format_", ["", "report", "%%"])
    def test_a_format_with_no_part_of_a_date_is_refused(self, format_: str) -> None:
        assert "no part of a date" in _refused(f"format_date([d], '{format_}')")

    def test_the_format_is_quoted_text_never_a_column(self) -> None:
        schema = {**FRAME.schema, "f": pl.String()}
        assert "quoted format" in _refused("format_date([d], [f])", schema)
        assert "quoted format" in _refused("format_date([d], null)")

    def test_it_is_refused_with_no_schema_too(self) -> None:
        with pytest.raises(ExpressionError, match="'%c'"):
            compile_expr("format_date([d], '%c')")


class TestATimeOfDayOnADate:
    @pytest.mark.parametrize("part", ["H", "M", "S"])
    def test_is_refused_on_a_date_and_written_on_a_timestamp(self, part: str) -> None:
        message = _refused(f"format_date([d], '%Y %{part}')")
        assert f"'%{part}'" in message and "a date has no time" in message, message
        assert _values(FRAME, f"format_date([t], '%{part}')") == [{"H": "13", "M": "04", "S": "05"}[part], None]

    @pytest.mark.parametrize("rows", [0, 2])
    def test_is_refused_by_a_step_with_rows_or_without(self, rows: int) -> None:
        with pytest.raises(ToolError, match="a date has no time"):
            _formula(FRAME.head(rows), "format_date([d], '%Y %H')")

    def test_a_date_part_on_a_timestamp_is_not_refused(self) -> None:
        assert _values(FRAME, "format_date([t], '%B')") == ["December", None]


class TestTheFirstArgument:
    @pytest.mark.parametrize("dtype", [pl.String(), pl.Int64(), pl.Float64(), pl.Boolean()])
    def test_text_a_number_or_a_true_false_is_refused(self, dtype: pl.DataType) -> None:
        assert "format_date() writes a date as text" in _refused("format_date([v], '%Y')", {"v": dtype})

    def test_a_time_of_day_alone_is_refused(self) -> None:
        message = _refused("format_date([v], '%H')", {"v": pl.Time()})
        assert "date or a timestamp" in message and "Time" in message

    def test_a_date_and_a_timestamp_of_any_unit_are_taken(self) -> None:
        for dtype in (pl.Date(), pl.Datetime("ms"), pl.Datetime("us"), pl.Datetime("ns")):
            compile_expr("format_date([v], '%Y')", {"v": dtype})

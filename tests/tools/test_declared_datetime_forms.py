"""A declared Datetime or Time with no format reads the forms people write, the same way everywhere.

The rules pinned here, each with its mirror:

- With no 'format', read_csv's column_types reads a Datetime written as a bare date (its midnight),
  or the date, then 'T' or one space, then HH:MM, HH:MM:SS or HH:MM:SS.fraction. The fraction is cut
  to six digits, never rounded. Mirror: a time zone ('Z', '+02:00'), a single-digit part, a comma
  fraction, a lone point, a second of 60, an hour of 24, a day the month lacks, a lower-case 't', two
  spaces and a space at either end are refused, naming the column and the value.
- A Time reads HH:MM, HH:MM:SS or HH:MM:SS.fraction. Mirror: a bare hour, a zone, a single-digit
  part, and text polars would read as a count of nanoseconds ('100000') are refused.
- read_csv and cast_columns read the same list of text, valid and invalid, to identical results:
  the same value, or both refused.
- read_json reads the same forms (it shares the reader with get_api).
- A given 'format' keeps working exactly as before: it reads what it says, and a value not in it is
  refused even when the default forms would read it.
- cast_columns with 'on_invalid: set_null' empties a value it cannot read and marks the row, and
  leaves the values it can read.
"""

import datetime as dt
import json
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import DataError, Ports, run_tool
from dantron_etl.registry import get_tool

DATETIME_TEXT: list[tuple[str, dt.datetime | None]] = [
    ("2026-11-01", dt.datetime(2026, 11, 1)),
    ("2026-11-01T10:05:09", dt.datetime(2026, 11, 1, 10, 5, 9)),
    ("2026-11-01 10:05:09", dt.datetime(2026, 11, 1, 10, 5, 9)),
    ("2026-11-01T10:05", dt.datetime(2026, 11, 1, 10, 5)),
    ("2026-11-01 10:05", dt.datetime(2026, 11, 1, 10, 5)),
    ("2026-11-01T10:05:09.5", dt.datetime(2026, 11, 1, 10, 5, 9, 500000)),
    ("2026-11-01 10:05:09.25", dt.datetime(2026, 11, 1, 10, 5, 9, 250000)),
    ("2026-11-01T10:05:09.123456789", dt.datetime(2026, 11, 1, 10, 5, 9, 123456)),
    ("2026-11-01T23:59:59.9999999", dt.datetime(2026, 11, 1, 23, 59, 59, 999999)),
    ("2024-02-29T00:00", dt.datetime(2024, 2, 29)),
    ("0001-01-01", dt.datetime(1, 1, 1)),
    ("9999-12-31T23:59:59.999999", dt.datetime(9999, 12, 31, 23, 59, 59, 999999)),
    ("2026-11-01T10:05:09Z", None),
    ("2026-11-01T10:05:09+02:00", None),
    ("2026-11-01T10:05:09.5-05:00", None),
    ("2026-11-01T10:05Z", None),
    ("2026-11-01T10:05:09 +02:00", None),
    ("2026-11-01T10:05:09,5", None),
    ("2026-11-01T10:05:09.", None),
    ("2026-11-01T10", None),
    ("2026-11-01 10", None),
    ("2026-11-01T", None),
    ("2026-11-01t10:05:09", None),
    ("2026-11-01  10:05:09", None),
    (" 2026-11-01", None),
    ("2026-11-01 ", None),
    ("2026-1-01T10:05:09", None),
    ("2026-11-1", None),
    ("2026-11-01T1:05:09", None),
    ("2026-11-01T10:5:09", None),
    ("2026-11-01T10:05:9", None),
    ("2026-11-01T24:00:00", None),
    ("2026-11-01T10:60:00", None),
    ("2026-11-01T10:05:60", None),
    ("2026-13-01", None),
    ("2026-02-29", None),
    ("0000-01-01", None),
    ("2026/11/01", None),
    ("20261101", None),
    ("01/11/2026", None),
    ("+2026-11-01", None),
    ("２０２６-11-01", None),
    ("noon", None),
]

TIME_TEXT: list[tuple[str, dt.time | None]] = [
    ("10:05:09", dt.time(10, 5, 9)),
    ("10:05", dt.time(10, 5)),
    ("00:00", dt.time(0, 0)),
    ("10:05:09.5", dt.time(10, 5, 9, 500000)),
    ("10:05:09.123456789", dt.time(10, 5, 9, 123456)),
    ("23:59:59.999999", dt.time(23, 59, 59, 999999)),
    ("10", None),
    ("100000", None),
    ("1000", None),
    ("9:00", None),
    ("10:5", None),
    ("10:05:9", None),
    ("24:00", None),
    ("10:60", None),
    ("10:05:60", None),
    ("10:05:09Z", None),
    ("10:05:09+02:00", None),
    ("10:05:09.", None),
    ("10:05:09,5", None),
    (" 10:05", None),
    ("T10:05:09", None),
    ("2026-11-01T10:05:09", None),
]


def _read_csv(tmp_path: Path, value: str, declared: str, **entry: Any) -> Any:
    """The one value read_csv reads back, or the refusal's type."""
    path = tmp_path / "in.csv"
    path.write_bytes(f"key,at\nr1,{value}\n".encode("utf8"))
    config = {"path": str(path), "column_types": [{"column": "at", "type": declared, **entry}]}
    try:
        return run_tool(get_tool("read_csv"), Ports({}), config)["rows"]["at"].to_list()[0]
    except DataError:
        return DataError


def _cast(value: str, declared: str) -> Any:
    """The one value cast_columns reads, or the refusal's type."""
    frame = pl.DataFrame({"at": [value]}, schema={"at": pl.String})
    try:
        return run_tool(get_tool("cast_columns"), Ports({"rows": frame}), {"columns": [{"column": "at", "type": declared}]})["rows"]["at"].to_list()[0]
    except DataError:
        return DataError


class TestTheFormsRead:
    @pytest.mark.parametrize(("text", "expected"), DATETIME_TEXT, ids=[text for text, _ in DATETIME_TEXT])
    def test_a_datetime(self, tmp_path: Path, text: str, expected: dt.datetime | None) -> None:
        assert _read_csv(tmp_path, text, "Datetime") == (DataError if expected is None else expected)

    @pytest.mark.parametrize(("text", "expected"), TIME_TEXT, ids=[text for text, _ in TIME_TEXT])
    def test_a_time(self, tmp_path: Path, text: str, expected: dt.time | None) -> None:
        assert _read_csv(tmp_path, text, "Time") == (DataError if expected is None else expected)

    def test_a_column_mixing_the_forms_reads_in_one_go_and_a_blank_is_null(self, tmp_path: Path) -> None:
        path = tmp_path / "in.csv"
        path.write_bytes(b"at,clock\n2026-11-01,10:05\n2026-11-02 08:30,10:05:09.5\n,\n2026-11-03T08:30:01.25,23:59:59\n")
        config = {"path": str(path), "column_types": [{"column": "at", "type": "Datetime"}, {"column": "clock", "type": "Time"}]}

        rows = run_tool(get_tool("read_csv"), Ports({}), config)["rows"]

        assert rows.schema["at"] == pl.Datetime("us") and rows.schema["clock"] == pl.Time
        assert rows["at"].to_list() == [
            dt.datetime(2026, 11, 1), dt.datetime(2026, 11, 2, 8, 30), None, dt.datetime(2026, 11, 3, 8, 30, 1, 250000)
        ]
        assert rows["clock"].to_list() == [dt.time(10, 5), dt.time(10, 5, 9, 500000), None, dt.time(23, 59, 59)]

    def test_a_refusal_names_the_column_the_value_and_the_forms(self, tmp_path: Path) -> None:
        path = tmp_path / "in.csv"
        path.write_bytes(b"at\n2026-11-01\n2026-11-01T10:05:09Z\n")
        with pytest.raises(DataError) as raised:
            run_tool(get_tool("read_csv"), Ports({}), {"path": str(path), "column_types": [{"column": "at", "type": "Datetime"}]})

        message = str(raised.value)
        assert "'at'" in message and "2026-11-30 14:05" in message and "time zone" in message
        assert raised.value.offending_rows == 1 and raised.value.examples == ({"at": "2026-11-01T10:05:09Z"},)

    def test_read_json_reads_the_same_forms(self, tmp_path: Path) -> None:
        path = tmp_path / "in.json"
        path.write_bytes(json.dumps([{"at": "2026-11-01", "clock": "10:05"}, {"at": "2026-11-01 10:05:09", "clock": "10:05:09"}]).encode())
        config = {"path": str(path), "column_types": [{"column": "at", "type": "Datetime"}, {"column": "clock", "type": "Time"}]}

        rows = run_tool(get_tool("read_json"), Ports({}), config)["rows"]

        assert rows["at"].to_list() == [dt.datetime(2026, 11, 1), dt.datetime(2026, 11, 1, 10, 5, 9)]
        assert rows["clock"].to_list() == [dt.time(10, 5), dt.time(10, 5, 9)]


class TestReadCsvAndCastColumnsAgree:
    @pytest.mark.parametrize(
        ("declared", "text"),
        [("Datetime", text) for text, _ in DATETIME_TEXT] + [("Time", text) for text, _ in TIME_TEXT],
        ids=[f"Datetime:{text}" for text, _ in DATETIME_TEXT] + [f"Time:{text}" for text, _ in TIME_TEXT],
    )
    def test_the_same_text_reads_the_same_way(self, tmp_path: Path, declared: str, text: str) -> None:
        assert _read_csv(tmp_path, text, declared) == _cast(text, declared)

    def test_set_null_empties_and_marks_only_what_does_not_read(self) -> None:
        frame = pl.DataFrame({"at": ["2026-11-01", "2026-11-01T10:05Z", None, "2026-11-01 10:05"]})
        result = run_tool(
            get_tool("cast_columns"), Ports({"rows": frame}), {"columns": [{"column": "at", "type": "Datetime"}], "on_invalid": "set_null"}
        )

        assert result["rows"]["at"].to_list() == [dt.datetime(2026, 11, 1), None, None, dt.datetime(2026, 11, 1, 10, 5)]
        assert result.status is not None
        assert result.status["rows"]["level"].to_list() == ["ok", "warning", "ok", "ok"]
        assert any("1 of 4" in note for note in result.notes)

    def test_cast_columns_refusal_names_the_value_and_the_rows(self) -> None:
        frame = pl.DataFrame({"key": ["r1", "r2"], "clock": ["10:05", "10"]})
        with pytest.raises(DataError) as raised:
            run_tool(get_tool("cast_columns"), Ports({"rows": frame}), {"columns": [{"column": "clock", "type": "Time"}]})

        assert "'10'" in str(raised.value) and "does not read as Time" in str(raised.value)
        assert raised.value.offending_rows == 1 and raised.value.examples == ({"key": "r2", "clock": "10"},)


class TestAGivenFormat:
    @pytest.mark.parametrize(
        ("declared", "fmt", "text", "expected"),
        [
            ("Datetime", "%d/%m/%Y %H:%M", "05/01/2026 10:30", dt.datetime(2026, 1, 5, 10, 30)),
            ("Datetime", "%Y-%m-%dT%H:%M:%S.%f", "2026-01-05T10:30:00.123456789", dt.datetime(2026, 1, 5, 10, 30, 0, 123456)),
            ("Datetime", "%Y-%m-%dT%H:%M:%S.%f", "2026-01-05T10:30:00", DataError),
            ("Datetime", "%d/%m/%Y %H:%M", "2026-01-05", DataError),
            ("Time", "%H.%M", "10.30", dt.time(10, 30)),
            ("Time", "%H:%M:%S.%f", "10:30:00", DataError),
            ("Time", "%H.%M", "10:30", DataError),
        ],
    )
    def test_reads_what_it_says_and_nothing_else(self, tmp_path: Path, declared: str, fmt: str, text: str, expected: Any) -> None:
        assert _read_csv(tmp_path, text, declared, format=fmt) == expected

"""Delimited text read into one frame, shared by read_csv and get_api.

What is here: decoding the bytes strictly, dropping a byte order mark, skipping lines, splitting
records with quoting handled, checking the header, and working out each column's type from every
value, or converting it as 'column_types' declares. Every refusal names the tool that read the text.

Why: docs/design/tools.md#read_csv
"""

import csv
import io
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, DataError
from ._declared_types import declared_series
from ._picked_columns import COLUMNS, MISSING_COLUMNS, REFUSE, check_has_columns

# A number written with a zero in front of another digit, which reading it as a number would drop.
_LEADING_ZERO: Final[str] = r"^[-+]?0\d"
_LEADING_ZERO_PATTERN: Final[re.Pattern[str]] = re.compile(_LEADING_ZERO)
_WHOLE_NUMBER: Final[str] = r"^[-+]?\d+$"

# A byte order mark, which spreadsheets write; dropped so it does not join the first column's name.
_BOM: Final[str] = "﻿"

_QUOTE: Final[str] = '"'


def csv_frame(tool: str, data: bytes, path: str, config: Mapping[str, Any]) -> pl.DataFrame:
    """One file's bytes read as the settings say. ``path`` is how the file is named in a refusal.

    ``config`` holds read_csv's settings: delimiter, encoding, has_header, skip_rows and column_types,
    and, for read_csv, 'columns' and 'missing_columns'. With 'columns', a listed column the file
    lacks is refused unless 'missing_columns' is 'fill_blank', and only the listed columns are
    typed: the others come back as text, for the caller to drop with ``kept``. ``tool`` names the
    step's tool in every refusal.
    """
    wanted = config.get(COLUMNS)
    delimiter = config["delimiter"]
    encoding = config["encoding"]
    has_header = config["has_header"]
    skip_rows = config["skip_rows"]
    column_types = config["column_types"] or []

    text = _decode(tool, data, encoding, path)
    text = strip_bom(text)
    text = normalise_newlines(text)
    remainder = skip_lines(text, skip_rows)

    records = parse_records(remainder, delimiter, skip_rows)
    if not records:
        raise ConfigError(f"{tool} found nothing to read in '{path}' after skipping {skip_rows} row(s)")

    header_fields = records[0][1]
    expected_fields = len(header_fields)
    for line_number, fields in records[1:]:
        if len(fields) != expected_fields:
            raise DataError(
                f"{tool} refuses line {line_number}: found {len(fields)} field(s), the header "
                f"has {expected_fields}",
                offending=pl.DataFrame({"line": [line_number], "fields_found": [len(fields)]}),
                total=len(records) - 1,
            )

    if has_header:
        _validate_header(tool, header_fields)
        columns = list(header_fields)
        data_records = records[1:]
    else:
        columns = [f"column_{index + 1}" for index in range(expected_fields)]
        data_records = records

    check_has_columns(tool, f"'{path}'", wanted, columns, config.get(MISSING_COLUMNS, REFUSE))
    declared_by_column = {entry["column"]: entry for entry in column_types}
    # A listed column this file lacks is filled later, with the type the other files give it.
    unknown = [name for name in declared_by_column if name not in columns and (wanted is None or name not in wanted)]
    if unknown:
        raise ConfigError(
            f"{tool} declares column_types for column(s) {', '.join(unknown)} not present in the "
            f"header; the header has: {', '.join(columns)}"
        )

    grid: dict[str, list[str | None]] = {name: [] for name in columns}
    for _, fields in data_records:
        for name, raw in zip(columns, fields):
            grid[name].append(raw if raw != "" else None)

    line_numbers = [line_number for line_number, _ in data_records]
    series = [
        # A column 'columns' leaves out is not typed, so nothing in it can stop the run; the caller drops it.
        pl.Series(name, grid[name], dtype=pl.String)
        if wanted is not None and name not in wanted
        else declared_series(tool, name, grid[name], declared_by_column[name])
        if name in declared_by_column
        else _infer_series(tool, name, grid[name], line_numbers)
        for name in columns
    ]

    return pl.DataFrame(series)


def _validate_header(tool: str, fields: Sequence[str]) -> None:
    """Refuse a header that repeats or omits a name, rather than repair it in this reader's own words."""
    seen: set[str] = set()
    for index, value in enumerate(fields, start=1):
        if value.strip() == "":
            raise ConfigError(
                f"{tool} refuses a header with a blank heading at position {index}; a header cannot be guessed"
            )
        if value in seen:
            raise ConfigError(
                f"{tool} refuses a header naming {value!r} more than once; a duplicate cannot be "
                "told apart by guessing"
            )
        seen.add(value)


def _decode(tool: str, raw: bytes, encoding: str, path: str) -> str:
    """Decode ``raw`` strictly as ``encoding``, refusing rather than reading a bad byte lossily."""
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError as error:
        raise ConfigError(f"{tool} could not decode '{path}' as {encoding!r}: {error}") from error


def strip_bom(text: str) -> str:
    return text[1:] if text.startswith(_BOM) else text


def normalise_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def skip_lines(text: str, skip_rows: int) -> str:
    """``text`` with its first ``skip_rows`` physical lines removed, wherever quoting sits after them."""
    if skip_rows == 0:
        return text
    index = 0
    for _ in range(skip_rows):
        position = text.find("\n", index)
        if position == -1:
            return ""
        index = position + 1
    return text[index:]


def parse_records(remainder: str, delimiter: str, skip_rows: int) -> list[tuple[int, list[str]]]:
    """Every record as `(line number, fields)`, with quoting handled.

    A plain split when the file has no quote character; Python's csv reader otherwise, since only it gets a
    quoted field spanning two lines right.
    """
    if _QUOTE not in remainder:
        return _parse_records_fast(remainder, delimiter, skip_rows)
    return _parse_records_quoted(remainder, delimiter, skip_rows)


def _parse_records_fast(remainder: str, delimiter: str, skip_rows: int) -> list[tuple[int, list[str]]]:
    lines = remainder.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [(skip_rows + offset + 1, line.split(delimiter)) for offset, line in enumerate(lines)]


def _parse_records_quoted(remainder: str, delimiter: str, skip_rows: int) -> list[tuple[int, list[str]]]:
    reader = csv.reader(io.StringIO(remainder), delimiter=delimiter, quotechar=_QUOTE, doublequote=True)
    records: list[tuple[int, list[str]]] = []
    for row in reader:
        fields = row if row else [""]
        records.append((skip_rows + reader.line_num, fields))
    return records


def _infer_series(tool: str, name: str, values: list[str | None], line_numbers: list[int]) -> pl.Series:
    """`values` typed as a whole number, else a decimal, else true/false, else text.

    An all-null column stays text: there is no value to infer from.
    """
    series = pl.Series(name, values, dtype=pl.String)
    non_null = series.drop_nulls()
    if non_null.is_empty():
        return series

    for dtype in (pl.Int64, pl.Float64):
        try:
            typed = series.cast(dtype, strict=True)
        except pl.exceptions.PolarsError:
            continue
        _refuse_a_lossy_number(tool, series, line_numbers)
        return typed

    if non_null.is_in(["true", "false"]).all():
        frame = series.to_frame()
        column = pl.col(name)
        mapped = frame.select(pl.when(column == "true").then(True).when(column == "false").then(False).alias(name))
        return mapped[name]

    return series


def _refuse_a_lossy_number(tool: str, series: pl.Series, line_numbers: list[int]) -> None:
    """Refuse a column of numbers when reading it as numbers would change a value.

    Two cases. A leading zero (``02134``) is dropped by a number. A whole number too big for 64 bits
    can only be read as a figure, which rounds it. The author settles either one in column_types:
    String keeps the value as written, and a number type accepts the change.
    """
    name = series.name
    frame = pl.DataFrame({"line": line_numbers, name: series})
    value = pl.col(name)
    leading_zero = value.str.contains(_LEADING_ZERO)
    too_big = value.str.contains(_WHOLE_NUMBER) & value.cast(pl.Int64, strict=False).is_null()
    offending = frame.filter(leading_zero | too_big)
    if offending.is_empty():
        return
    line, written = offending.row(0)
    if _LEADING_ZERO_PATTERN.match(written):
        why = f"read as a number, {written!r} on line {line} would lose its leading zero"
    else:
        why = f"{written!r} on line {line} is a whole number too big for Int64, and read as a figure it would be rounded"
    raise DataError(
        f"{tool} cannot guess the type of column {name!r}: {why}. Say what the column is in "
        f"column_types: type String keeps every value as written, and a number type reads it as a "
        f"number anyway",
        offending=offending,
        total=series.len(),
    )

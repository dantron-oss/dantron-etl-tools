"""JSON records turned into a table, shared by get_api and read_json.

What is here: reading JSON text with every decimal kept exactly as written, finding a value by a
dotted path, and turning a list of records into one table. A nested object's keys become columns
named with dots ('rate.v'). A list is kept as its JSON text. A column's type is worked out from every
value, or set by 'column_types', where a Decimal is built from the number's own digits. With
'fields', only the keys named are read from each record, in that order.

Why: docs/design/tools.md#get_api
"""

import decimal
import json
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField, DataError
from ..column_types import declared_dtype
from ._declared_types import declared_series

_INT64_MIN: Final[int] = -(2**63)
_INT64_MAX: Final[int] = 2**63 - 1


class RepeatedKey(ValueError):
    """One JSON object names the same key twice, so reading it would keep only the last."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def parse(text: str | bytes, *, unique_keys: bool = False) -> Any:
    """``text`` read as JSON, every decimal as an exact ``Decimal``. NaN and Infinity are refused.

    With ``unique_keys``, an object naming one key twice raises ``RepeatedKey`` instead of keeping
    the last. Bad JSON raises ``json.JSONDecodeError``, which says the line and column.
    """
    hook = _unique_pairs if unique_keys else None
    return json.loads(text, parse_float=decimal.Decimal, parse_constant=_refuse_constant, object_pairs_hook=hook)


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise RepeatedKey(key)
        found[key] = value
    return found


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a number JSON allows")


def found_at(document: Any, path: str) -> tuple[bool, Any]:
    """Whether ``path`` is in ``document``, and what it holds. A key holding dots is read whole when present."""
    current, remaining = document, path
    while True:
        if not isinstance(current, dict):
            return False, None
        if remaining in current:
            return True, current[remaining]
        head, dot, rest = remaining.partition(".")
        if not dot or head not in current:
            return False, None
        current, remaining = current[head], rest


def check_column_name_settings(tool: str, config: Mapping[str, Any]) -> None:
    """Refuse 'column_name_key' without 'column_names_at', and 'column_names_at' without 'records_at'."""
    if config["column_name_key"] is not None and config["column_names_at"] is None:
        raise ConfigError(
            f"{tool} takes 'column_name_key' only with 'column_names_at', the list whose objects it reads names from"
        )
    if config["column_names_at"] is not None and config["records_at"] is None:
        raise ConfigError(
            f"{tool} with 'column_names_at' needs 'records_at', where the rows sit; the names and the rows are "
            "two parts of one answer"
        )


def column_names(
    document: Any, names_at: str, name_key: str | None, where: str, refuse: Callable[[str], Exception]
) -> list[str]:
    """The column names an answer or file holds at ``names_at``, in order, each checked.

    The list holds text, or objects whose ``name_key`` holds the name. ``where`` names the answer or
    file in a refusal. ``refuse`` turns a message into the error to raise.
    """
    found, names = found_at(document, names_at)
    if not found:
        has = ", ".join(document) if isinstance(document, dict) else kind_of(document)
        raise refuse(f"found no {names_at!r} (column_names_at) on {where}; it has: {has}")
    place = f"column_names_at {names_at!r} on {where}"
    if not isinstance(names, list):
        raise refuse(f"got {kind_of(names)} at {place}, not a list of column names")
    if not names:
        raise refuse(f"got an empty list at {place}; there are no column names to read the rows by")
    found_names: list[str] = []
    for number, item in enumerate(names, start=1):
        if name_key is None:
            if isinstance(item, dict):
                raise refuse(
                    f"got an object as column {number} at {place} (keys: {', '.join(item)}). Name the key that "
                    "holds each name in column_name_key, such as column_name_key: name"
                )
            name = item
        else:
            if not isinstance(item, dict):
                raise refuse(
                    f"got {kind_of(item)} as column {number} at {place}, not an object; column_name_key "
                    f"{name_key!r} reads each name from an object. For a list of names as text, leave "
                    "column_name_key out"
                )
            if name_key not in item:
                raise refuse(
                    f"found no {name_key!r} (column_name_key) in column {number} at {place}; it has: {', '.join(item)}"
                )
            name = item[name_key]
        if not isinstance(name, str):
            raise refuse(f"got {kind_of(name)} as the name of column {number} at {place}; a column name is text")
        if not name.strip():
            raise refuse(f"got a blank name for column {number} at {place}; every column needs a name")
        if name in found_names:
            raise refuse(
                f"got column name {name!r} twice at {place}, as columns {found_names.index(name) + 1} and {number}; "
                "each column needs its own name"
            )
        found_names.append(name)
    return found_names


def named_rows(
    rows: Any, names: Sequence[str], place: str, refuse: Callable[[str], Exception]
) -> list[dict[str, Any]]:
    """Each row, a list of values, as a record keyed by ``names`` in order.

    A value is then read exactly as a value in an object record is. ``place`` says where the rows
    are in a refusal.
    """
    if not isinstance(rows, list):
        raise refuse(
            f"got {kind_of(rows)} at {place}, not a list of rows; with column_names_at each row is a list of values"
        )
    for number, row in enumerate(rows, start=1):
        if not isinstance(row, list):
            raise refuse(
                f"found {kind_of(row)} as row {number} at {place}; with column_names_at each row must be a list "
                "of values, one per column name"
            )
        if len(row) != len(names):
            raise refuse(
                f"found {len(row)} value(s) in row {number} at {place}, and column_names_at names {len(names)} "
                f"column(s) ({', '.join(names)}); each row needs one value per name"
            )
    return [dict(zip(names, row)) for row in rows]


def fields_setting(source: str) -> ConfigField:
    """The 'fields' setting get_api and read_json share. ``source`` is 'answer' or 'file'."""
    return ConfigField(
        type="array",
        description="Only these keys of each record, in this order, each a column named as written, such as "
        f"[id, owner.name]. Left out, every key is read. With it, one object in the {source} is one record "
        "whatever its other keys hold.",
        items=ConfigField(type="string", description="One key, with dots for a nested key.", non_empty=True),
        non_empty=True,
    )


#: What the help says of 'fields', the same for both tools.
FIELDS_FIELD_HELP: Final[str] = (
    "For example [id, database_id], to read {\"id\": 7, \"database_id\": 2, \"parameters\": []} as one row "
    "with those two columns."
)

#: The note on 'fields', the same for both tools.
FIELDS_NOTE: Final[str] = (
    "fields: [id, owner.name] reads only those keys of each record: one column each, in that order, "
    "named as written. A dotted name reaches into a nested object; a key holding dots is read whole "
    "when the record has it. The other keys are not read at all, so one object that holds lists of "
    "objects, such as {\"id\": 7, \"database_id\": 2, \"result_metadata\": [{\"name\": \"a\"}]}, is one "
    "record with fields: [id, database_id]. A field missing from a record is refused, naming the "
    "record and the keys it has, never read as null. A field holding an object is refused (name its "
    "keys instead), and so is one holding a list with an object in it. A list of plain values is kept "
    "as its JSON text. 'column_types' may name only fields, and with allow_empty must name every "
    "field. 'fields' with column_names_at is refused."
)


def check_fields(tool: str, config: Mapping[str, Any], source: str) -> None:
    """Refuse 'fields' naming a key twice, with 'column_names_at', or disagreeing with 'column_types'.

    ``source`` is 'answer' or 'file', as a refusal names an empty one.
    """
    fields = config["fields"]
    if fields is None:
        return
    for index, name in enumerate(fields):
        if name in fields[:index]:
            raise ConfigError(
                f"config field 'fields' names {name!r} twice, as entries {fields.index(name) + 1} and {index + 1}; "
                "each key is read once"
            )
    if config.get("column_names_at") is not None:
        raise ConfigError(
            f"{tool} takes 'fields' or 'column_names_at', not both: with column_names_at each record is a list of "
            "values, with no keys to pick. Keep the columns you need with select_columns after this step"
        )
    declared = [entry["column"] for entry in config["column_types"] or []]
    unknown = [column for column in declared if column not in fields]
    if unknown:
        raise ConfigError(
            f"{tool} declares column_types for column(s) {', '.join(unknown)} that 'fields' does not name; "
            f"fields: {', '.join(fields)}"
        )
    if config.get("allow_empty"):
        undeclared = [name for name in fields if name not in declared]
        if undeclared:
            raise ConfigError(
                f"{tool} with allow_empty: true needs every field in column_types, so an empty {source} gives the "
                f"same columns with the same types; not listed: {', '.join(undeclared)}"
            )


def picked_fields(
    records: Sequence[Mapping[str, Any]],
    fields: Sequence[str],
    place: str,
    refuse: Callable[[str], Exception],
    *,
    one_object_at: str | None = None,
    fill_blank: bool = False,
    found: set[str] | None = None,
    lists_of_objects: bool = False,
) -> list[dict[str, Any]]:
    """Each record cut down to ``fields``, in that order, each found as 'records_at' finds a path.

    Refused, naming the field and the record: a field the record does not have, one holding an
    object, and one holding a list with an object in it. A list of plain values is kept. ``place``
    says where the records are in a refusal. ``one_object_at`` is the path of the one object read
    as one record ('' for the whole answer or file), so a refusal can name the list's full path.
    With ``fill_blank`` (read_json's 'missing_columns: fill_blank'), a field a record does not have
    is null in its row instead. Each field some record has is added to ``found``. With
    ``lists_of_objects`` (json_to_rows, whose next step can read such a list), a list holding
    objects is kept as its JSON text too.
    """
    picked: list[dict[str, Any]] = []
    for number, record in enumerate(records, start=1):
        row: dict[str, Any] = {}
        for name in fields:
            present, value = found_at(record, name)
            if found is not None and present:
                found.add(name)
            if not present and fill_blank:
                row[name] = None
                continue
            if not present:
                raise refuse(
                    f"found no {name!r} (fields) in record {number} at {place}; the record has: "
                    f"{', '.join(record) or 'no keys'}"
                )
            if isinstance(value, dict):
                such_as = f", such as {name}.{next(iter(value))}" if value else ""
                raise refuse(
                    f"found an object in field {name!r} of record {number} at {place} (keys: "
                    f"{', '.join(value) or 'none'}); a column holds one value. Name the keys you need in fields"
                    f"{such_as}"
                )
            if not lists_of_objects and isinstance(value, list) and any(isinstance(item, dict) for item in value):
                if one_object_at is None:
                    advice = "Leave it out of fields, or read those records in a step of their own"
                else:
                    path = f"{one_object_at}.{name}" if one_object_at else name
                    advice = f"Read those records in a step of their own with records_at: {path}"
                raise refuse(
                    f"found a list holding objects in field {name!r} of record {number} at {place}; they look like "
                    f"records of their own, and one cell cannot hold them. {advice}"
                )
            row[name] = value
        picked.append(row)
    return picked


#: Why an object cannot be one record: it has no keys.
EMPTY_OBJECT: Final[str] = "empty"
#: Why an object cannot be one record: every value is an object, so it is a record per key.
OBJECT_OF_OBJECTS: Final[str] = "object of objects"
#: Why an object cannot be one record: somewhere in it a list holds objects, or is empty.
HOLDS_RECORDS: Final[str] = "holds records"


def not_one_record(found: Mapping[str, Any], *, records_at: str | None) -> tuple[str, list[str]] | None:
    """Why the object ``found`` cannot be read as one record, with the paths concerned; None when it can.

    An object is one record, one row, unless it has no keys, or every value is an object (a record
    per key, read with a key column), or it holds a list, at any depth, that is empty or holds an
    object. Such a list most likely is, or would be, the records. A list of plain values does not
    stop it. Each such list's path is given as 'records_at' would name it; ``records_at`` is where
    ``found`` sits.
    """
    if not found:
        return EMPTY_OBJECT, []
    if all(isinstance(value, dict) for value in found.values()):
        return OBJECT_OF_OBJECTS, []
    paths: list[str] = []
    _lists_of_records(found, records_at or "", paths)
    return (HOLDS_RECORDS, paths) if paths else None


def _lists_of_records(found: Mapping[str, Any], prefix: str, paths: list[str]) -> None:
    """Add the path of each list in ``found``, at any depth of objects, that is empty or holds an object."""
    for key, value in found.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            _lists_of_records(value, path, paths)
        elif isinstance(value, list) and (not value or any(isinstance(item, dict) for item in value)):
            paths.append(path)


def records_hint(paths: Sequence[str]) -> str:
    """What a refusal says of the lists that look like records: where they are, and what to put in 'records_at'."""
    if len(paths) == 1:
        found = f"the list at {paths[0]!r} is empty or holds objects, so it looks like the records"
    else:
        found = f"the lists at {', '.join(map(repr, paths))} are empty or hold objects, so they look like the records"
    return f"{found}. Name where the records are in records_at, such as records_at: {paths[0]}"


def kind_of(value: Any) -> str:
    """What a JSON value is, in the words a refusal uses: 'an object', 'a list', 'text' and so on."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true/false"
    if isinstance(value, dict):
        return "an object"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, str):
        return "text"
    if isinstance(value, int):
        return "a whole number"
    return "a decimal"


def json_text(value: Any) -> str:
    """``value`` written back as JSON text, keeping each number exactly as it was read."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(json_text(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(key, ensure_ascii=False)}: {json_text(item)}" for key, item in value.items()) + "}"
    return str(value)


def flattened(tool: str, record: Mapping[str, Any], number: int) -> dict[str, Any]:
    """One record's keys as columns, a nested object's keys joined to its own with a dot."""
    into, twice = flattened_or_clash(record)
    if twice is not None:
        raise DataError(
            f"{tool} found column {twice!r} twice in record {number}: once as a key holding a dot and "
            "once as a nested key",
            offending=None,
            total=number,
        )
    return into


def flattened_or_clash(record: Mapping[str, Any]) -> tuple[dict[str, Any], str | None]:
    """One record's keys as columns, and the first column it gives twice (a key holding a dot and a nested key), or None."""
    into: dict[str, Any] = {}
    return into, _flatten(record, "", into)


def _flatten(record: Mapping[str, Any], prefix: str, into: dict[str, Any]) -> str | None:
    for key, value in record.items():
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            twice = _flatten(value, name, into)
            if twice is not None:
                return twice
            continue
        if name in into:
            return name
        into[name] = value
    return None


def _columns(tool: str, records: Sequence[Mapping[str, Any]]) -> dict[str, list[Any]]:
    """Each column's values across every record, in the order the columns first appear; null where missing."""
    columns: dict[str, list[Any]] = {}
    for index, record in enumerate(records):
        flat = flattened(tool, record, index + 1)
        for name, value in flat.items():
            if name not in columns:
                columns[name] = [None] * index
            columns[name].append(value)
        for values in columns.values():
            if len(values) == index:
                values.append(None)
    for name in list(columns):
        nested = [other for other in columns if other.startswith(name + ".")]
        if not nested:
            continue
        if any(value is not None for value in columns[name]):
            raise DataError(
                f"{tool} found key {name!r} holding a value in some records and an object (giving "
                f"{nested[0]!r}) in others; one column cannot be both",
                offending=None,
                total=len(records),
            )
        del columns[name]  # null where the others have an object: its columns are null there
    return columns


def records_frame(
    tool: str,
    records: Sequence[Mapping[str, Any]],
    column_types: Sequence[Mapping[str, Any]],
    allow_empty: bool,
    *,
    source: str,
    names: Sequence[str] | None = None,
    fields: Sequence[str] | None = None,
) -> pl.DataFrame:
    """The records as a table, each column typed as declared, or worked out from every value.

    ``source`` is what the records came from, as a refusal names it: 'response' or 'file'. ``names``
    are the column names the answer gave beside its rows (column_names_at), so that no rows still
    has known columns: each must then match column_types. ``fields`` are the keys 'fields' picked
    (see ``picked_fields``), which are then the columns, in that order, with records or without.
    """
    declared = {entry["column"]: entry for entry in column_types}
    if fields is not None:
        return _picked_frame(tool, records, fields, declared, source)
    if not records:
        if names is not None:
            _match_names(tool, names, declared, source)
        return pl.DataFrame(
            [pl.Series(name, [], dtype=declared_dtype(entry["type"], entry.get("places"))) for name, entry in declared.items()]
        )
    columns = _columns(tool, records)
    unknown = [name for name in declared if name not in columns]
    if unknown:
        raise ConfigError(
            f"{tool} declares column_types for column(s) {', '.join(unknown)} that no record has; the records "
            f"have: {', '.join(columns)}"
        )
    order = list(columns)
    if allow_empty:
        undeclared = [name for name in columns if name not in declared]
        if undeclared:
            raise ConfigError(
                f"{tool} with allow_empty: true needs every column in column_types, so an empty {source} gives "
                f"the same columns; not listed: {', '.join(undeclared)}"
            )
        order = list(declared)
    return pl.DataFrame(
        [
            declared_series(tool, name, [_as_text(value) for value in columns[name]], declared[name], source=source)
            if name in declared
            else _worked_out(tool, name, columns[name])
            for name in order
        ]
    )


def _picked_frame(
    tool: str,
    records: Sequence[Mapping[str, Any]],
    fields: Sequence[str],
    declared: Mapping[str, Mapping[str, Any]],
    source: str,
) -> pl.DataFrame:
    """Records cut down by 'fields' as a table: one column per field, in its order, named as written.

    The values are taken as they are, never flattened again, so a field 'a.b' stays one column even
    beside a field 'a'. 'check_fields' has already matched column_types to the fields.
    """
    series: list[pl.Series] = []
    for name in fields:
        values = [record[name] for record in records]
        entry = declared.get(name)
        if entry is None:
            series.append(_worked_out(tool, name, values))
        elif not records:
            series.append(pl.Series(name, [], dtype=declared_dtype(entry["type"], entry.get("places"))))
        else:
            series.append(declared_series(tool, name, [_as_text(value) for value in values], entry, source=source))
    return pl.DataFrame(series)


def _match_names(tool: str, names: Sequence[str], declared: Mapping[str, Any], source: str) -> None:
    """Refuse column names and column_types that disagree when there are no rows to read the columns from.

    A declared 'rate.v' matches the name 'rate', since a row's object there would give that column.
    """
    unknown = [column for column in declared if not any(column == name or column.startswith(name + ".") for name in names)]
    if unknown:
        raise ConfigError(
            f"{tool} declares column_types for column(s) {', '.join(unknown)} that the column names do not "
            f"have; the {source} names: {', '.join(names)}"
        )
    undeclared = [name for name in names if not any(column == name or column.startswith(name + ".") for column in declared)]
    if undeclared:
        raise ConfigError(
            f"{tool} with allow_empty: true needs every column in column_types, so an empty {source} gives the "
            f"same columns; not listed: {', '.join(undeclared)}"
        )


def _as_text(value: Any) -> str | None:
    """A value as the text a declared type is read from: a number exactly as written, a list as JSON."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    if isinstance(value, int):
        return str(value)
    return json_text(value)


def _worked_out(tool: str, name: str, values: list[Any]) -> pl.Series:
    """A column's type worked out from every value: whole numbers, decimals, true/false, text, or lists as text."""
    kinds = {kind_of(value) for value in values if value is not None}
    if not kinds or kinds == {"text"}:
        return pl.Series(name, values, dtype=pl.String)
    if kinds == {"true/false"}:
        return pl.Series(name, values, dtype=pl.Boolean)
    if kinds == {"a list"}:
        return pl.Series(name, [None if value is None else json_text(value) for value in values], dtype=pl.String)
    if kinds == {"a whole number"}:
        too_big = [value for value in values if value is not None and not _INT64_MIN <= value <= _INT64_MAX]
        if too_big:
            raise DataError(
                f"{tool} cannot read column {name!r} as whole numbers: a value is too big for Int64. Say what "
                "the column is in column_types: Decimal or String keeps it exactly, Float64 rounds it",
                offending=pl.DataFrame({name: [str(value) for value in too_big]}),
                total=len(values),
            )
        return pl.Series(name, values, dtype=pl.Int64)
    if kinds <= {"a whole number", "a decimal"}:
        figures = [None if value is None else float(value) for value in values]
        if any(value is not None and not math.isfinite(value) for value in figures):
            raise DataError(
                f"{tool} cannot read column {name!r} as Float64: a value is too big. Declare it Decimal or String "
                "in column_types",
                offending=None,
                total=len(values),
            )
        return pl.Series(name, figures, dtype=pl.Float64)
    raise DataError(
        f"{tool} cannot work out the type of column {name!r}: it holds {', '.join(sorted(kinds))}. Say what "
        "the column is in column_types: type String keeps every value as written",
        offending=pl.DataFrame({name: [_as_text(value) for value in values if value is not None][:5]}),
        total=len(values),
    )

"""ReadJson: read a JSON file into one table, one row per record.

The records are a list of objects, or one object read as one record, or, with 'key_column', an object
of objects with each key kept in a column. 'records_at' says where they sit in the file. Nested
objects become columns named with dots and lists stay as their JSON text, as in get_api, whose code
this shares.

Why: docs/design/tools.md#read_json
"""

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..column_types import DECLARED_TYPES
from ..authoring import (
    REGISTRY,
    SCRATCH_TOKEN,
    ConfigError,
    ConfigField,
    FileRead,
    Ports,
    ToolHelp,
    WorkedExample,
    check_output_column,
    scratch_path,
)
from ._archives import archive_note, check_archive_settings, entry_bytes, entry_size, in_archive, matching_entries
from ._declared_types import validate_column_types
from ._files import (
    check_source_fields,
    file_read,
    matching_files,
    require_file_to_read,
    stacked_files,
)
from ._reads_under import READS_UNDER, READS_UNDER_FIELD_HELP, check_reads_under_setting, reads_under_field, reads_under_note
from ._paths_from import (
    PATHS_FROM,
    PATHS_FROM_FIELD_HELP,
    check_listed_files,
    listed_paths,
    no_files_note,
    path_bytes,
    paths_from_field,
    paths_from_notes,
    paths_from_port,
)
from ._picked_columns import (
    FILL_BLANK,
    MISSING_COLUMNS,
    MISSING_EVERYWHERE,
    check_fill_blank_has_a_list,
    check_missing_everywhere,
    missing_columns_field,
    missing_everywhere_field,
    missing_everywhere_note,
)
from ._json_records import (
    FIELDS_FIELD_HELP,
    FIELDS_NOTE,
    HOLDS_RECORDS,
    OBJECT_OF_OBJECTS,
    RepeatedKey,
    check_column_name_settings,
    check_fields,
    column_names,
    fields_setting,
    flattened,
    found_at,
    kind_of,
    named_rows,
    not_one_record,
    parse,
    picked_fields,
    records_frame,
    records_hint,
)
from ._storage import (
    STORAGE_NOTES,
    check_addresses,
    is_remote,
    matching_objects,
    object_address,
    read_bytes,
    require_object,
    storage_field_help,
    storage_settings,
)

_TOOL: Final[str] = "read_json"
_ACCEPTED_EXTENSIONS: Final[tuple[str, ...]] = (".json",)

_EXAMPLE_LIST_PATH: Final[str] = f"{SCRATCH_TOKEN}/invoices.json"
_EXAMPLE_MANIFEST_PATH: Final[str] = f"{SCRATCH_TOKEN}/manifest.json"
_EXAMPLE_REPORT_PATH: Final[str] = f"{SCRATCH_TOKEN}/report.json"
_EXAMPLE_LANDED_PATH: Final[str] = f"{SCRATCH_TOKEN}/landed.json"


class ReadJson:
    """Read one JSON file, or every file a pattern matches, onto the `rows` port."""

    name = _TOOL
    description = "Read a JSON file into a table, one row per record."
    category = "input"
    # Empty: with 'paths_from' the port holding the paths is named in the settings, through input_ports_for.
    input_ports = ()
    output_ports = ("rows",)

    def input_ports_for(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        """The port 'paths_from' names, or none."""
        return paths_from_port(config)

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "path": ConfigField(
                type="string",
                description="The file to read. It must end in .json. Give this, 'paths_matching' or 'paths_from'.",
                required=False,
                default=None,
                non_empty=True,
                file_path=True,
            ),
            "paths_matching": ConfigField(
                type="string",
                description="A pattern instead of one file, such as 'in/orders_*.json': every file it matches "
                "is read, in name order, and the rows are stacked.",
                required=False,
                default=None,
                non_empty=True,
                file_path=True,
            ),
            PATHS_FROM: paths_from_field(),
            READS_UNDER: reads_under_field(PATHS_FROM),
            "file_column": ConfigField(
                type="string",
                description="With 'paths_matching' or 'paths_from': the name of a column saying which file each row "
                "came from.",
                required=False,
                default=None,
            ),
            "records_at": ConfigField(
                type="string",
                description="Where the records sit in the file, as keys joined with dots, such as 'data.items'. "
                "Left out, the whole file is the records.",
                non_empty=True,
            ),
            "column_names_at": ConfigField(
                type="string",
                description="Where the file holds the list of column names, in order, when each record at "
                "'records_at' is a list of values rather than an object, such as 'data.cols'.",
                non_empty=True,
            ),
            "column_name_key": ConfigField(
                type="string",
                description="With 'column_names_at': when that list holds objects, the key of each that holds its "
                "name, such as 'name'. Left out, the list holds the names as text.",
                non_empty=True,
            ),
            "fields": fields_setting("file"),
            MISSING_COLUMNS: missing_columns_field("fields"),
            MISSING_EVERYWHERE: missing_everywhere_field("fields"),
            "key_column": ConfigField(
                type="string",
                description="When the records are an object of objects: the column each record's key goes in. "
                "Each inner object becomes a row.",
                non_empty=True,
            ),
            "column_types": ConfigField(
                type="array",
                description="Columns whose worked-out type is wrong, with the type they should be.",
                items=ConfigField(
                    type="object",
                    description="One column: its name, its type, and for dates how it is written.",
                    fields={
                        "column": ConfigField(
                            type="string",
                            description="The column name, with dots for a nested key, such as 'rate.v'.",
                            required=True,
                            non_empty=True,
                        ),
                        "type": ConfigField(
                            type="string",
                            description="The type, such as 'String', 'Int64', 'Float64', 'Decimal' or 'Date'.",
                            required=True,
                            enum=DECLARED_TYPES,
                        ),
                        "places": ConfigField(
                            type="integer",
                            description="Only with type 'Decimal', and required there: the digits after the "
                            "point, from 0 to 38, such as 2.",
                        ),
                        "format": ConfigField(
                            type="string",
                            description="For a date or time: how it is written, such as '%d/%m/%Y'. Left out, a Date reads "
                            "2026-11-30; a Datetime 2026-11-30, 2026-11-30 14:05 or 2026-11-30T14:05:09.5; a Time "
                            "14:05 or 14:05:09.5.",
                            non_empty=True,
                        ),
                    },
                ),
            ),
            "allow_empty": ConfigField(
                type="boolean",
                description="true: no records is a correct answer, giving a table with no rows. 'column_types' "
                "must then list every column.",
                default=False,
            ),
            **storage_settings(writes=False),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use read_json to start a flow from a .json file. 'records_at' says where the records sit. "
                "Each record becomes a row and each key a column; a nested object's keys become columns "
                "named with dots, such as 'rate.v'. The records are a list of objects, or one object, "
                "which is one row, or, with 'key_column', an object of objects, each key kept in that "
                "column. The rows go to `rows`."
            ),
            examples=(_list_example(), _manifest_example(), _fields_example(), _keyed_fields_example()),
            notes=(
                "The file must end in .json and hold UTF-8 text. A byte order mark is accepted and dropped.",
                "Text that is not valid JSON stops the run, naming the file, the line and the column. So "
                "does an object that names one key twice, because reading it would keep only the last.",
                "'records_at' steps into each key in turn, such as 'data.items'. A key that holds dots "
                "itself is read whole when the object has it. Left out, the whole file is the records. A "
                "path the file does not have is refused, naming the keys it has.",
                "The records are a list of objects, one row each. A record that is not an object is "
                "refused, naming its place.",
                "One object is one record, one row, such as {\"landed_at\": \"2026-01-02\", \"rows\": 3}. "
                "The rule: an object whose values are all objects is a record per key and needs "
                "'key_column'; any other object is one record. An empty object is refused.",
                "An object holding a list that is empty or holds objects, at any depth, is refused, at "
                "'records_at' or as the whole file, such as {\"status\": \"ok\", \"result\": {\"items\": []}}. "
                "That list is most likely the records, so the refusal names its path for 'records_at', "
                "such as 'result.items'. A list of plain values, such as [\"a\", \"b\"], does not stop "
                "one record; it is kept as its JSON text.",
                "An object of objects, such as {\"a.csv\": {\"rows\": 3}, \"b.csv\": {\"rows\": 5}}, is "
                "read with 'key_column': each inner object becomes a row, its key in that column, in the "
                "file's order. Without 'key_column' it is refused, saying to name one.",
                "Some files give each record as a list of values and the column names once, elsewhere, such "
                "as a saved query answer {\"data\": {\"cols\": [{\"name\": \"region\"}], \"rows\": "
                "[[\"North\"]]}}. Set records_at: data.rows and column_names_at: data.cols, and "
                "column_name_key: name when the names are objects, as get_api reads the same answer. Each "
                "list becomes a row, its values in the names' order. A row with too few or too many values, "
                "a record that is not a list, and a name that is missing, not text, blank or given twice are "
                "refused, naming the row. No rows with names present is an empty table with those columns, "
                "under allow_empty.",
                FIELDS_NOTE,
                "fields is read_json's way to keep only some columns from every file; read_csv and read_excel call "
                "it 'columns'. With missing_columns: fill_blank, a field a record lacks is null in its row instead "
                "of refused. A field no record of any file has is still refused, as a typo, unless missing_everywhere: "
                "fill_blank.",
                missing_everywhere_note("file", "fields"),
                "fields works with key_column as well: the key column comes first, then only those keys of each "
                "inner object. With missing_columns: fill_blank, a key an inner object lacks is null in its row, as "
                "for a list of records. So objects of objects whose entries carry different keys, such as manifests "
                "from several runs stacked by paths_matching, read as one table. 'fields' naming the key_column is "
                "refused.",
                "'key_column' with a list of records is refused, because a list has no keys. Without 'fields', a "
                "'key_column' that is also a field of a record is refused, naming the record.",
                "Types are worked out from every record: whole numbers, decimals (Float64), true/false or "
                "text. A column holding numbers in some records and text in others is refused; say what "
                "it is in 'column_types'. A list is kept as its JSON text, such as '[\"a\", \"b\"]'; "
                "json_to_rows turns it into rows, one per item.",
                "'column_types' corrects a column's type, as in read_csv. Text such as '2026-01-31' "
                "converts to a date. A Decimal is built from the number exactly as the file wrote it, "
                "never through a float. A value with more places than declared is refused, never rounded.",
                "A key missing from a record is null in that row. A column named in 'column_types' that "
                "no record has is refused.",
                "No records at all is refused, because it usually means the wrong file or 'records_at'. "
                "When none is a correct answer, set allow_empty: true and list every column in "
                "'column_types', so the empty table still has its columns.",
                "paths_matching reads every file a pattern matches, such as 'in/orders_*.json', in name "
                "order, each with the same settings. A pattern that matches no file is refused. Every file "
                "must give the same columns; a file that differs is refused, naming it.",
                "file_column holds each file's name from the pattern's folder. The saved run records each "
                "file read: its name, its rows and the SHA-256 of its bytes.",
                *paths_from_notes("file", allow_empty=True),
                reads_under_note(PATHS_FROM, "paths"),
                archive_note(".json"),
                *STORAGE_NOTES,
            ),
            field_help={
                "path": "For example 'data/orders.json' or 's3://example-bucket/in/orders.json'. It must end "
                "in .json.",
                "paths_matching": "For example 'inbox/orders_*.json'. It must end in .json.",
                PATHS_FROM: PATHS_FROM_FIELD_HELP,
                READS_UNDER: READS_UNDER_FIELD_HELP,
                "file_column": "For example 'file'. It is added after the other columns.",
                MISSING_COLUMNS: "For example fill_blank, when a file made by hand may lack a key the others have.",
                MISSING_EVERYWHERE: "For example fill_blank, when every file read may predate a key added later.",
                "records_at": "For example 'data', or 'data.items', or 'card.csv' for the one object "
                "under that key.",
                "column_names_at": "For example 'data.cols', for {\"data\": {\"cols\": [\"region\", \"amount\"], "
                "\"rows\": [[\"North\", 1234.56]]}} with records_at: data.rows.",
                "column_name_key": "For example 'name', for cols holding [{\"name\": \"region\"}, {\"name\": "
                "\"amount\"}]. Required when the names are objects; refused when they are text.",
                "fields": FIELDS_FIELD_HELP,
                "key_column": "For example 'file', for {\"a.csv\": {...}, \"b.csv\": {...}}. It is the first "
                "column.",
                "column_types": "For example [{column: invoiced_on, type: Date}, {column: amount, type: "
                "Decimal, places: 2}].",
                **storage_field_help(writes=False),
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse the wrong extension, a key column clashing with the file column, and bad column_types."""
        # A path on the port may be an address, so a sign-in setting is not refused as unused there.
        check_addresses(_TOOL, config, ("path", "paths_matching"), any_address=config.get(PATHS_FROM) is not None)
        check_archive_settings(_TOOL, config, reads=("path", "paths_matching"))
        check_reads_under_setting(_TOOL, config, PATHS_FROM, config.get(PATHS_FROM) is not None)
        if check_source_fields(_TOOL, config, _ACCEPTED_EXTENSIONS) == "path":
            path = config["path"]
            if not path.lower().endswith(_ACCEPTED_EXTENSIONS):
                raise ConfigError(f"{_TOOL} only reads .json files; got path '{path}'")
        check_column_name_settings(_TOOL, config)
        key_column = config["key_column"]
        if key_column is not None and config["column_names_at"] is not None:
            raise ConfigError(
                f"{_TOOL} takes 'key_column' or 'column_names_at', not both: key_column reads an object of objects, "
                "column_names_at a list of rows that are lists"
            )
        if key_column is not None and key_column in (config["fields"] or []):
            raise ConfigError(
                f"config field 'fields' names {key_column!r}, which config field 'key_column' also names; one "
                "column cannot hold both. Rename one of them"
            )
        if key_column is not None:
            check_output_column(pl.DataFrame(), key_column, "key_column", replace=None)
            if key_column == config.get("file_column"):
                raise ConfigError(
                    f"config fields 'key_column' and 'file_column' both name {key_column!r}; one column "
                    "cannot hold both the record's key and the file's name"
                )
        column_types = config["column_types"] or []
        validate_column_types(_TOOL, column_types)
        if config["allow_empty"] and not column_types:
            raise ConfigError(
                f"{_TOOL} with allow_empty: true needs 'column_types' listing every column, so a file with no "
                "records still gives the table its columns"
            )
        check_fields(_TOOL, config, "file")
        check_fill_blank_has_a_list(_TOOL, config, "fields")
        check_missing_everywhere(_TOOL, config)

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Refuse a file that is missing or empty, or a pattern matching none, before the run starts."""
        if config.get(PATHS_FROM) is not None:
            paths = listed_paths(_TOOL, inputs, config, _ACCEPTED_EXTENSIONS, allow_empty=config["allow_empty"])
            check_listed_files(_TOOL, paths, config, refuse_empty=True)
            return
        pattern = config.get("paths_matching")
        if in_archive(pattern):
            for one in matching_entries(_TOOL, "paths_matching", pattern, config):
                if one.size == 0:
                    raise ConfigError(f"{_TOOL} found no bytes in '{one.shown}', matched by '{pattern}'")
            return
        if in_archive(config.get("path")):
            if entry_size(_TOOL, "path", config["path"], config) == 0:
                raise ConfigError(f"{_TOOL} found no bytes in '{config['path']}'")
            return
        if is_remote(pattern):
            for name, found in matching_objects(_TOOL, "paths_matching", pattern, config):
                if found.size == 0:
                    raise ConfigError(f"{_TOOL} found no bytes in '{name}', matched by '{pattern}'")
            return
        if is_remote(config.get("path")):
            if require_object(_TOOL, "path", config["path"], config) == 0:
                raise ConfigError(f"{_TOOL} found no bytes in '{config['path']}'")
            return
        if pattern is not None:
            for name, path in matching_files(_TOOL, "paths_matching", pattern):
                if path.stat().st_size == 0:
                    raise ConfigError(f"{_TOOL} found no bytes in '{name}', matched by '{pattern}'")
            return
        require_file_to_read(_TOOL, config["path"])
        if Path(config["path"]).stat().st_size == 0:
            raise ConfigError(f"{_TOOL} found no bytes in '{config['path']}'")

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        found: set[str] = set()
        if config.get("path") is not None:
            path = config["path"]
            if in_archive(path):
                data = entry_bytes(_TOOL, "path", path, config)
            else:
                data = read_bytes(_TOOL, "path", path, config) if is_remote(path) else Path(path).read_bytes()
            frame = _read_file(data, path, config, found)
            _refuse_fields_no_file_has(config, found, [(path, frame)])
            return Ports({"rows": frame}, files_read=[file_read(path, data, frame.height)])
        frames: list[tuple[str, pl.DataFrame]] = []
        files: list[FileRead] = []
        for name, source in _sources(inputs, config):
            data = source()
            frame = _read_file(data, name, config, found)
            check_output_column(frame, config["file_column"], "file_column", replace=None)
            frames.append((name, frame))
            files.append(file_read(name, data, frame.height))
        if not frames:
            # Only 'paths_from' under allow_empty reads no file: its port had no rows.
            return Ports({"rows": _no_files(config)}, notes=[no_files_note(config)])
        _refuse_fields_no_file_has(config, found, frames)
        return Ports({"rows": stacked_files(_TOOL, frames, config["file_column"])}, files_read=files)


def _no_files(config: Mapping[str, Any]) -> pl.DataFrame:
    """The table when no file is read: no rows, with the columns and types an empty file gives, then file_column."""
    frame = _frame([], config)
    check_output_column(frame, config["file_column"], "file_column", replace=None)
    return frame.with_columns(pl.lit(None, dtype=pl.String).alias(config["file_column"]))


def _refuse_fields_no_file_has(config: Mapping[str, Any], found: set[str], frames: Sequence[tuple[str, pl.DataFrame]]) -> None:
    """Refuse a field that no record of any file has, under 'missing_columns: fill_blank'. It is most likely a typo.

    Only when some record was read: with none, no field can be told missing. Not with
    'missing_everywhere: fill_blank', which reads such a field as blank on every row.
    """
    fields = config["fields"]
    if fields is None or config[MISSING_COLUMNS] != FILL_BLANK or not any(frame.height for _, frame in frames):
        return
    if config[MISSING_EVERYWHERE] == FILL_BLANK:
        # Each such field is already blank on every row, typed as column_types declares it, or as text.
        return
    nowhere = [name for name in fields if name not in found]
    if nowhere:
        names = ", ".join(repr(name) for name, _ in frames[:5])
        more = f", and {len(frames) - 5} more" if len(frames) > 5 else ""
        raise ConfigError(
            f"{_TOOL} found no {', '.join(map(repr, nowhere))} (fields) in any record of the {len(frames)} file(s) "
            f"read ({names}{more}). A field no record has is most likely a typo, so it is refused even with "
            f"'{MISSING_COLUMNS}: {FILL_BLANK}'. Set '{MISSING_EVERYWHERE}: {FILL_BLANK}' when no file having it is right"
        )


def _sources(inputs: Ports, config: Mapping[str, Any]) -> list[tuple[str, Callable[[], bytes]]]:
    """Each file to read, by the name it is shown by, with a way to read its bytes.

    The files the pattern in 'paths_matching' matches, in name order, or the files 'paths_from' names,
    in row order, each shown by its path as the row wrote it.
    """
    if config.get(PATHS_FROM) is not None:
        return [
            (path, lambda path=path: path_bytes(_TOOL, path, config))
            for path in listed_paths(_TOOL, inputs, config, _ACCEPTED_EXTENSIONS, allow_empty=config["allow_empty"])
        ]
    pattern = config["paths_matching"]
    if in_archive(pattern):
        return [(one.shown, one.read) for one in matching_entries(_TOOL, "paths_matching", pattern, config)]
    if is_remote(pattern):
        found = matching_objects(_TOOL, "paths_matching", pattern, config)
        return [
            (name, lambda key=one.key: read_bytes(_TOOL, "paths_matching", object_address(pattern, key), config))
            for name, one in found
        ]
    return [(name, path.read_bytes) for name, path in matching_files(_TOOL, "paths_matching", pattern)]


def _read_file(data: bytes, name: str, config: Mapping[str, Any], found: set[str] | None = None) -> pl.DataFrame:
    """One file's bytes read as the settings say. ``name`` is how the file is named in a refusal.

    Each field of 'fields' that some record has is added to ``found``.
    """
    document = _document(data, name)
    names = None
    if config["column_names_at"] is not None:
        names = column_names(document, config["column_names_at"], config["column_name_key"], f"'{name}'", _refusal)
        records_at = config["records_at"]
        present, rows = found_at(document, records_at)
        if not present:
            has = ", ".join(document) if isinstance(document, dict) else kind_of(document)
            raise ConfigError(f"{_TOOL} found no {records_at!r} (records_at) in '{name}'; the file has: {has}")
        records = named_rows(rows, names, f"records_at {records_at!r} in '{name}'", _refusal)
    else:
        records = _records(
            document,
            config["records_at"],
            config["key_column"],
            name,
            config["fields"],
            fill_blank=config[MISSING_COLUMNS] == FILL_BLANK,
            seen=found,
        )
    if not records and not config["allow_empty"]:
        raise ConfigError(
            f"{_TOOL} found no records in '{name}'. If none is a correct answer, set allow_empty: true and list "
            "every column in column_types"
        )
    return _frame(records, config, names)


def _frame(records: Sequence[Mapping[str, Any]], config: Mapping[str, Any], names: Sequence[str] | None = None) -> pl.DataFrame:
    """The records as a table, typed as the settings say. With 'fields' and 'key_column', the key column is first, as text."""
    frame = records_frame(
        _TOOL,
        records,
        config["column_types"] or [],
        config["allow_empty"],
        source="file",
        names=names,
        fields=config["fields"],
    )
    key_column = config["key_column"]
    if config["fields"] is None or key_column is None:
        return frame
    return frame.insert_column(0, pl.Series(key_column, [record[key_column] for record in records], dtype=pl.String))


def _refusal(text: str) -> ConfigError:
    """A refusal of ``text``, naming this tool."""
    return ConfigError(f"{_TOOL} {text}")


def _document(data: bytes, name: str) -> Any:
    """The file read as JSON, or a refusal naming the file and what is wrong, with the line and column."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ConfigError(
            f"{_TOOL} cannot read '{name}': it is not UTF-8 text (byte {error.start} is not valid). Save the "
            "file as UTF-8"
        ) from None
    try:
        return parse(text, unique_keys=True)
    except json.JSONDecodeError as error:
        raise ConfigError(
            f"{_TOOL} cannot read '{name}': it is not valid JSON. {error.msg} at line {error.lineno}, column "
            f"{error.colno}"
        ) from None
    except RepeatedKey as error:
        raise ConfigError(
            f"{_TOOL} cannot read '{name}': one object names the key {error.key!r} twice, and reading it would "
            "keep only the last. Correct the file so each key appears once"
        ) from None
    except ValueError as error:
        raise ConfigError(f"{_TOOL} cannot read '{name}': {error}") from None
    except RecursionError:
        raise ConfigError(f"{_TOOL} cannot read '{name}': it is nested too deeply to read") from None


def _records(
    document: Any,
    records_at: str | None,
    key_column: str | None,
    name: str,
    fields: Sequence[str] | None = None,
    *,
    fill_blank: bool = False,
    seen: set[str] | None = None,
) -> list[Any]:
    """The records in one file: a list of objects, or an object of objects read with ``key_column``.

    With ``fields``, one object is always one record, and each record keeps only those keys; with
    ``fill_blank``, a key a record lacks is null. Each field some record has is added to ``seen``.
    """
    if records_at is None:
        found, place = document, f"'{name}'"
    else:
        present, found = found_at(document, records_at)
        if not present:
            has = ", ".join(document) if isinstance(document, dict) else kind_of(document)
            raise ConfigError(f"{_TOOL} found no {records_at!r} (records_at) in '{name}'; the file has: {has}")
        place = f"records_at {records_at!r} in '{name}'"
    if isinstance(found, list):
        if key_column is not None:
            raise ConfigError(
                f"{_TOOL} has key_column {key_column!r}, but the records at {place} are a list, which has no "
                "keys. Leave key_column out"
            )
        for index, record in enumerate(found):
            if not isinstance(record, dict):
                raise ConfigError(
                    f"{_TOOL} found {kind_of(record)} as record {index + 1} at {place}; each record must be an object"
                )
        if fields is None:
            return found
        return picked_fields(found, fields, place, _refusal, fill_blank=fill_blank, found=seen)
    if isinstance(found, dict) and key_column is not None:
        return _keyed_records(found, key_column, place, fields, fill_blank=fill_blank, seen=seen)
    if isinstance(found, dict) and fields is not None:
        return picked_fields([found], fields, place, _refusal, fill_blank=fill_blank, found=seen)
    if isinstance(found, dict):
        problem = not_one_record(found, records_at=records_at)
        if problem is None:
            return [found]
        reason, paths = problem
        keys = ", ".join(found)
        if reason == OBJECT_OF_OBJECTS:
            raise ConfigError(
                f"{_TOOL} found an object of objects at {place} (keys: {keys}), not a list of records or one "
                "record. To read each inner object as a row, name the column its key goes in with key_column"
                + ("; or name where the list is in records_at" if records_at is None else "")
            )
        if reason == HOLDS_RECORDS:
            raise ConfigError(
                f"{_TOOL} found an object at {place} that cannot be one record: {records_hint(paths)}. The object "
                f"has keys: {keys}"
            )
        raise ConfigError(f"{_TOOL} found an empty object at {place}, with no fields to make a row")
    raise ConfigError(f"{_TOOL} found {kind_of(found)} at {place}, not a list of records or one record")


def _keyed_records(
    found: Mapping[str, Any],
    key_column: str,
    place: str,
    fields: Sequence[str] | None = None,
    *,
    fill_blank: bool = False,
    seen: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Each inner object as a record, with its key first under ``key_column``, in the file's order.

    With ``fields``, each inner object keeps only those keys, as for a list of records; its other keys
    are not read, so they cannot clash with the key column.
    """
    if fields is not None:
        for key, inner in found.items():
            _refuse_not_an_object(key, inner, place)
        picked = picked_fields(list(found.values()), fields, place, _refusal, fill_blank=fill_blank, found=seen)
        return [{key_column: key, **row} for key, row in zip(found, picked)]
    records: list[dict[str, Any]] = []
    for number, (key, inner) in enumerate(found.items(), start=1):
        _refuse_not_an_object(key, inner, place)
        for field in flattened(_TOOL, inner, number):
            if field == key_column or field.startswith(key_column + ".") or key_column.startswith(field + "."):
                raise ConfigError(
                    f"{_TOOL} key_column {key_column!r} clashes with field {field!r} of record {key!r} at {place}; "
                    "name the key column something no record has"
                )
        records.append({key_column: key, **inner})
    return records


def _refuse_not_an_object(key: str, inner: Any, place: str) -> None:
    """Refuse a value of an object of objects that is not itself an object, one record."""
    if not isinstance(inner, dict):
        raise ConfigError(
            f"{_TOOL} found {kind_of(inner)} under key {key!r} at {place}; with key_column each value must "
            "be an object, one record"
        )


@contextmanager
def _write_example(target: str, data: bytes) -> Iterator[None]:
    """Write the file an example reads into the example's scratch folder."""
    scratch_path(target).write_bytes(data)
    yield


_INVOICES: Final[bytes] = (
    b'{"data": [\n'
    b'  {"invoice": "INV-1", "partner": {"name": "Partner A"}, "amount": 1234.56},\n'
    b'  {"invoice": "INV-2", "partner": {"name": "Partner B"}, "amount": 100.1}\n'
    b"]}\n"
)

_MANIFEST: Final[bytes] = (
    b"{\n"
    b'  "prior.xlsx": {"source": "Report_v27.xlsx", "sha256": "ab12"},\n'
    b'  "current.xlsx": {"source": "Report_v28.xlsx", "sha256": "cd34"}\n'
    b"}\n"
)


def _list_example() -> WorkedExample:
    return WorkedExample(
        scenario="read a list of records",
        configuration={
            "path": _EXAMPLE_LIST_PATH,
            "records_at": "data",
            "column_types": [{"column": "amount", "type": "Decimal", "places": 2}],
        },
        explanation="The records sit under 'data'. The nested name becomes the column 'partner.name', and the "
        "amount is read as an exact Decimal from the digits the file wrote.",
        inputs=Ports({}),
        outputs=Ports(
            {
                "rows": pl.DataFrame(
                    {
                        "invoice": ["INV-1", "INV-2"],
                        "partner.name": ["Partner A", "Partner B"],
                        "amount": pl.Series([Decimal("1234.56"), Decimal("100.10")], dtype=pl.Decimal(38, 2)),
                    }
                )
            }
        ),
        check_row_order=True,
        setup=lambda: _write_example(_EXAMPLE_LIST_PATH, _INVOICES),
    )


def _manifest_example() -> WorkedExample:
    return WorkedExample(
        scenario="read an object of objects, keyed by file name",
        configuration={"path": _EXAMPLE_MANIFEST_PATH, "key_column": "file"},
        explanation="Each inner object becomes a row, in the file's order. Its key, the file name, goes in the "
        "column 'file', named by key_column.",
        inputs=Ports({}),
        outputs=Ports(
            {
                "rows": pl.DataFrame(
                    {
                        "file": ["prior.xlsx", "current.xlsx"],
                        "source": ["Report_v27.xlsx", "Report_v28.xlsx"],
                        "sha256": ["ab12", "cd34"],
                    }
                )
            }
        ),
        check_row_order=True,
        setup=lambda: _write_example(_EXAMPLE_MANIFEST_PATH, _MANIFEST),
    )


_REPORT: Final[bytes] = (
    b'{"id": 7, "name": "Invoices by region", "database_id": 2, "parameters": [],\n'
    b' "result_metadata": [{"name": "region"}, {"name": "amount"}]}\n'
)


def _fields_example() -> WorkedExample:
    return WorkedExample(
        scenario="read only some keys of one object",
        configuration={"path": _EXAMPLE_REPORT_PATH, "fields": ["id", "database_id"]},
        explanation="The file is one object describing a saved report. Its lists of objects would stop it "
        "being read as one record, but fields names only 'id' and 'database_id', so it is one row with those "
        "two columns, in that order.",
        inputs=Ports({}),
        outputs=Ports({"rows": pl.DataFrame({"id": [7], "database_id": [2]})}),
        check_row_order=True,
        setup=lambda: _write_example(_EXAMPLE_REPORT_PATH, _REPORT),
    )


_LANDED: Final[bytes] = (
    b"{\n"
    b'  "page-0001.json": {"request": "4000", "status": 200, "rows": 3},\n'
    b'  "failed: 1000": {"request": "1000", "status": 404, "error": "HTTP 404 Not Found"}\n'
    b"}\n"
)


def _keyed_fields_example() -> WorkedExample:
    return WorkedExample(
        scenario="read chosen keys of an object of objects whose entries differ",
        configuration={
            "path": _EXAMPLE_LANDED_PATH,
            "key_column": "file",
            "fields": ["request", "status", "rows", "error"],
            "missing_columns": "fill_blank",
        },
        explanation="The first entry has no 'error' and the second no 'rows'. fields picks the same four keys from "
        "each, after the key column, and fill_blank makes a key an entry lacks null in its row.",
        inputs=Ports({}),
        outputs=Ports(
            {
                "rows": pl.DataFrame(
                    {
                        "file": ["page-0001.json", "failed: 1000"],
                        "request": ["4000", "1000"],
                        "status": [200, 404],
                        "rows": [3, None],
                        "error": [None, "HTTP 404 Not Found"],
                    }
                )
            }
        ),
        check_row_order=True,
        setup=lambda: _write_example(_EXAMPLE_LANDED_PATH, _LANDED),
    )


REGISTRY.register(ReadJson())

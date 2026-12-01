"""ListFiles: make a table of the files a pattern matches, one row each, without reading them.

It starts a table, like read_csv, but from a folder listing: each file's path, name, folder, size
and when it was last changed. A later step can check the list, pick from it, or name the files.
"""

import glob
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import (
    REGISTRY,
    ConfigError,
    ConfigField,
    Ports,
    ToolHelp,
    WorkedExample,
    scratch_path,
)
from ._files import matching_files

_SCHEMA: Final[dict[str, pl.DataType]] = {
    "path": pl.String(),
    "name": pl.String(),
    "folder": pl.String(),
    "bytes": pl.Int64(),
    "modified": pl.Datetime("us", "UTC"),
}
_WILDCARDS: Final[str] = "*?["


class ListFiles:
    """Make the `rows` port from the files `paths_matching` matches: one row per file, in name order."""

    name = "list_files"
    description = "Make a table of the files a pattern matches: path, name, folder, size and when each changed."
    # It starts a table, like the read tools.
    category = "input"
    input_ports = ()
    output_ports = ("rows",)

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "paths_matching": ConfigField(
                type="string",
                description="The files to list, as a pattern where '*' stands for any characters, such as "
                "'out/2026-11/*.xlsx' or 'inbox/*/statement.pdf'.",
                required=True,
                non_empty=True,
            ),
            "allow_empty": ConfigField(
                type="boolean",
                description="Set true to give no rows when nothing matches. Left out, that stops the run.",
                default=False,
            ),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use list_files to see which files are in a folder before a step relies on them: to check "
                "that every partner's statement was made, to count them, or to feed their paths to "
                "package_files. `rows` has one row per file the pattern matches, in name order: 'path' "
                "(the pattern's folder as written, then the file), 'name', 'folder' (the folder under the "
                "pattern's own, or empty for a file directly in it), 'bytes' and 'modified'. No file is "
                "read."
            ),
            examples=(_listing_example(),),
            notes=(
                "A pattern that matches nothing stops the run unless allow_empty: true, because an empty "
                "list looks like a quiet month even when a step upstream failed.",
                "Folders are not listed, only files. The order is by name, character by character, so it "
                "is the same on every computer.",
                "'modified' is when the file last changed, in UTC, to the second. It comes from the disk, "
                "not the data, so the same flow run twice can list different times. Compare it, or leave "
                "it out with select_columns before a report.",
                "A spreadsheet's lock file ('~$' and a name) beside the files stops the run, as it does "
                "for a read: the workbook may be open and half-edited.",
                "Only '*', '?' and '[...]' are wildcards. '*' does not cross into other folders; write "
                "'in/*/report.csv' to look one folder down.",
            ),
            field_help={
                "paths_matching": "For example 'out/${rules.period}/*.pdf' for this period's documents.",
                "allow_empty": "Set true where no file is a normal outcome, such as an inbox with nothing new.",
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        return None

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        _listing(config)

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        return Ports({"rows": _listing(config)})


def _listing(config: Mapping[str, Any]) -> pl.DataFrame:
    """One row per file the pattern matches, in name order, or a refusal when none does."""
    pattern = config["paths_matching"]
    if config["allow_empty"] and not any(Path(hit).is_file() for hit in glob.glob(pattern)):
        return pl.DataFrame(schema=_SCHEMA)
    found = matching_files("list_files", "paths_matching", pattern)
    prefix = _fixed_folder(pattern)
    rows = []
    for shown, path in found:
        status = path.stat()
        folder = str(Path(shown).parent.as_posix())
        rows.append(
            {
                "path": f"{prefix}/{shown}" if prefix else shown,
                "name": path.name,
                "folder": None if folder == "." else folder,
                "bytes": status.st_size,
                "modified": datetime.fromtimestamp(int(status.st_mtime), tz=timezone.utc),
            }
        )
    return pl.DataFrame(rows, schema=_SCHEMA, orient="row") if rows else pl.DataFrame(schema=_SCHEMA)


def _fixed_folder(pattern: str) -> str:
    """The pattern's folder as written, up to the separator before its first wildcard; '' if it has none.

    Kept as written, not as the computer spells it, so a listing reads the same on every system.
    """
    first = min((pattern.find(mark) for mark in _WILDCARDS if mark in pattern), default=len(pattern))
    cut = max(pattern.rfind("/", 0, first), pattern.rfind("\\", 0, first))
    if cut < 0:
        return ""
    if cut == 0:
        raise ConfigError(f"list_files refuses 'paths_matching' {pattern!r}, which lists the top of the disk; name a folder")
    return pattern[:cut]


_EXAMPLE_FILES: Final[tuple[tuple[str, bytes], ...]] = (
    ("statements/A/2026-11.pdf", b"%PDF-1.4 a"),
    ("statements/B/2026-11.pdf", b"%PDF-1.4 bb"),
    ("statements/B/notes.txt", b"not a statement"),
)
#: 2026-12-01 09:30:00 UTC, as seconds since 1970.
_EXAMPLE_TIME: Final[int] = 1796117400


@contextmanager
def _example_files() -> Iterator[None]:
    """Write the example's files into its scratch folder, each marked as changed at one fixed time."""
    for name, data in _EXAMPLE_FILES:
        target = scratch_path(f"{{scratch}}/{name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        os.utime(target, (_EXAMPLE_TIME, _EXAMPLE_TIME))
    yield


def _listing_example() -> WorkedExample:
    when = datetime.fromtimestamp(_EXAMPLE_TIME, tz=timezone.utc)
    outputs = Ports(
        {
            "rows": pl.DataFrame(
                {
                    "path": ["{scratch}/statements/A/2026-11.pdf", "{scratch}/statements/B/2026-11.pdf"],
                    "name": ["2026-11.pdf", "2026-11.pdf"],
                    "folder": ["A", "B"],
                    "bytes": [10, 11],
                    "modified": [when, when],
                },
                schema=_SCHEMA,
            )
        }
    )
    return WorkedExample(
        scenario="list this month's statement in each partner's folder",
        configuration={"paths_matching": "{scratch}/statements/*/2026-11.pdf"},
        explanation="Each partner has a folder, and the '*' takes in each one. The notes file does not match the "
        "pattern, so it is not listed. 'folder' names the partner's folder.",
        inputs=Ports({}),
        outputs=outputs,
        check_row_order=True,
        setup=_example_files,
    )


REGISTRY.register(ListFiles())

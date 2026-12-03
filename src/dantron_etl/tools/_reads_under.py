"""The folders a step's files must lie under, when its patterns or paths come in rows: the 'reads_under' setting.

list_files with 'patterns_from', and a reader with 'paths_from', learn what they read only when the
flow runs. 'reads_under: [inbox/, s3://bucket/archive/]' says where those files can be. Before
anything is listed or read, every pattern or path in the rows must lie under one of the folders;
one that does not stops the run, naming its row. A chain then takes the step to read only the
files under those folders, not every file.

A folder on this computer is read from the folder the run started in, as the patterns and paths
are, or is written in full. An 's3://' folder is the start of an address.
"""

import os
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, ConfigField, DataError
from ._archives import archive_of
from ._storage import is_remote

READS_UNDER: Final[str] = "reads_under"
_WILDCARDS: Final[str] = "*?["
_SCHEME: Final[re.Pattern[str]] = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]+)://")


def reads_under_field(setting: str) -> ConfigField:
    """The 'reads_under' setting, for a step whose patterns or paths ``setting`` gives in rows."""
    return ConfigField(
        type="array",
        description=f"With '{setting}': the folders its files can be in. A row naming a file anywhere else stops "
        "the run before anything is read. In a chain, the step then counts as reading only the files under "
        "these folders, not every file.",
        required=False,
        default=None,
        non_empty=True,
        items=ConfigField(
            type="string",
            description="One folder, such as 'inbox/' or 's3://example-bucket/archive/'.",
            non_empty=True,
        ),
    )


#: What a tool's help says of 'reads_under'.
READS_UNDER_FIELD_HELP: Final[str] = "For example [inbox/, s3://example-bucket/archive/]."


def reads_under_note(setting: str, what: str) -> str:
    """The help note on 'reads_under', for a step whose ``what`` ('patterns' or 'paths') come in ``setting``."""
    return (
        f"reads_under: [inbox/] says where the {what} in '{setting}' may point. Every one must lie under one of "
        f"the folders, or the run stops before anything is read, naming the row. A folder here is read from the "
        f"folder the run started in, like the {what}. '..' that climbs out of a folder, a folder whose name only "
        f"starts the same ('inbox2/' is not under 'inbox/'), and a pattern with no folder, such as '*.csv', are "
        f"outside. For a file inside a zip archive, the archive is what must lie under a folder. In a chain, the "
        f"step counts as reading every file under those folders, so it waits only for the pipelines writing there."
    )


def check_reads_under_setting(tool: str, config: Mapping[str, Any], setting: str, given: bool) -> None:
    """Refuse 'reads_under' without ``setting`` (``given`` says whether it is set), and a folder that is a pattern."""
    folders = config.get(READS_UNDER)
    if folders is None:
        return
    if not given:
        raise ConfigError(
            f"{tool} config field '{READS_UNDER}' is set, but it is only used with '{setting}'; a step that names "
            f"its files in its own settings already says where they are. Leave '{READS_UNDER}' out"
        )
    for index, folder in enumerate(folders, start=1):
        if any(mark in folder for mark in _WILDCARDS):
            raise ConfigError(
                f"{tool} config field '{READS_UNDER}' entry {index} is {folder!r}, which holds a wildcard; name a "
                f"folder, such as 'inbox/'"
            )
        if is_remote(folder):
            scheme = _SCHEME.match(folder)
            assert scheme is not None
            bucket = folder[scheme.end() :].partition("/")[0]
            if not bucket:
                raise ConfigError(
                    f"{tool} config field '{READS_UNDER}' entry {index} is {folder!r}, which names no bucket; write "
                    f"it as '{scheme.group(1).lower()}://bucket/folder/'"
                )


def check_reads_under(tool: str, config: Mapping[str, Any], setting: str, values: Sequence[str], port: str) -> None:
    """Refuse a pattern or path in ``values`` that lies under none of 'reads_under's folders, naming its row.

    ``values`` are the rows' patterns or paths, in row order, from ``port``; ``setting`` is the setting
    that names the port. Nothing to check without 'reads_under', or with no rows.
    """
    folders = config.get(READS_UNDER)
    if folders is None:
        return
    outside = [number for number, value in enumerate(values, start=1) if not any(_under(value, one) for one in folders)]
    if not outside:
        return
    first = outside[0]
    raise DataError(
        f"{tool} config field '{setting}' names port {port!r}, whose row {first} holds {values[first - 1]!r}, which "
        f"is not under any folder config field '{READS_UNDER}' lists: {', '.join(map(repr, folders))}. Nothing was "
        f"read. Correct the row, or add its folder to '{READS_UNDER}'",
        offending=pl.DataFrame({"row": outside, "value": [values[number - 1] for number in outside]}),
        total=len(values),
    )


def _under(value: str, folder: str) -> bool:
    """Whether every file ``value`` can name lies under ``folder``: the archive, for a file inside one."""
    value = archive_of(value)
    fixed, rest = _split_at_wildcard(value)
    if any(part == ".." for part in re.split(r"[/\\]", rest)):
        # '..' after a wildcard can climb out of any folder the fixed part is in.
        return False
    if is_remote(value) or is_remote(folder):
        if not (is_remote(value) and is_remote(folder)):
            return False
        if any(part == ".." for part in re.split(r"[/\\]", fixed)):
            return False
        return _lower_scheme(fixed).startswith(_lower_scheme(folder.rstrip("/") + "/"))
    try:
        found, within = _local(fixed), _local(folder)
        return os.path.commonpath([found, within]) == within
    except ValueError:
        # Two drives on Windows: never one under the other.
        return False


def _split_at_wildcard(value: str) -> tuple[str, str]:
    """The part of ``value`` up to the separator before its first wildcard, and the rest.

    A value with no wildcard is all fixed. A pattern with no folder before its wildcard, such as
    '*.csv', has a fixed part of '' (the folder the run started in).
    """
    first = min((value.find(mark) for mark in _WILDCARDS if mark in value), default=-1)
    if first < 0:
        return value, ""
    cut = max(value.rfind("/", 0, first), value.rfind("\\", 0, first))
    if cut < 0:
        return "", value
    return value[: cut + 1], value[cut + 1 :]


def _local(path: str) -> str:
    """A path on this computer in full, with '.' and '..' worked out, as this computer compares them."""
    return os.path.normcase(os.path.abspath(path or os.curdir))


def _lower_scheme(address: str) -> str:
    """An address with its scheme in small letters, as 's3://' and 'S3://' are the same."""
    scheme = _SCHEME.match(address)
    return address if scheme is None else scheme.group(0).lower() + address[scheme.end() :]

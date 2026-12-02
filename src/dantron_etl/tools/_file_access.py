"""Who may open a file a writer makes: everyone the folder lets in, or only the account that ran the flow.

A writer with 'permissions: owner_only' opens each file for its owner alone before writing a byte,
so the figures are never readable by anyone else, even for a moment. Windows has no such setting
for a file, so there the setting is refused rather than ignored.
"""

import os
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, Final

from ..authoring import ConfigError, ConfigField
from ._files import make_output_folder
from ._storage import is_remote, upload

PERMISSIONS: Final[str] = "permissions"
OWNER_ONLY: Final[str] = "owner_only"
_OWNER_READ_WRITE: Final[int] = 0o600
_OWNER_FOLDER: Final[int] = 0o700


def permissions_field(what: str) -> ConfigField:
    """The 'permissions' setting of a writer that makes `what`, such as 'each workbook'."""
    return ConfigField(
        type="string",
        description=f"'owner_only' lets only the account that ran the flow open {what}. Linux and macOS only. "
        "Left out, the file gets the folder's usual permissions.",
        enum=(OWNER_ONLY,),
    )


OWNER_ONLY_NOTE: Final[str] = (
    "permissions: owner_only lets only the account that ran the flow open the file, from the moment it "
    "is made. It is refused on Windows, which has no such setting; run the flow on Linux or macOS."
)


def refuse_owner_only_on_windows(tool: str, config: Mapping[str, Any]) -> None:
    """Refuse 'owner_only' where it cannot be kept, before anything is written."""
    if config.get(PERMISSIONS) == OWNER_ONLY and os.name == "nt":
        raise ConfigError(
            f"{tool} cannot set 'permissions: owner_only' on Windows, which has no owner-only setting for a "
            f"file; run the flow on Linux or macOS, or leave 'permissions' out"
        )


@contextmanager
def opened_for_writing(path: str, config: Mapping[str, Any], tool: str = "the step") -> Iterator[IO[bytes]]:
    """`path` opened to write from the start, for its owner alone when the step says 'owner_only'.

    A file already there is emptied, then made the owner's alone, before a byte is written to it.
    An address in storage, such as 's3://bucket/key', is written to a temporary file first, the same
    bytes a local write gives, and uploaded once the whole file is written. With 'make_folders', the
    folder is made here, just before the first byte, so nothing refused earlier leaves a folder behind.
    """
    make_output_folder(path, config)
    if is_remote(path):
        # Up to 64 MB stays in memory; a larger file spills to a temporary file.
        with tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024) as out:
            yield out
            upload(tool, path, out, config)
        return
    if config.get(PERMISSIONS) != OWNER_ONLY:
        with open(path, "wb") as out:
            yield out
        return
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _OWNER_READ_WRITE)
    with os.fdopen(descriptor, "wb") as out:
        # A file that was already there keeps its old permissions through os.open; set them here.
        os.fchmod(out.fileno(), _OWNER_READ_WRITE)
        yield out


def made_folder(folder: Path, config: Mapping[str, Any]) -> None:
    """Make ``folder`` if it is not there, for its owner alone when the step says 'owner_only'.

    Only a folder this step makes is changed. A folder already there keeps its permissions, as a
    writer leaves the folder it writes into: the files written in it are what 'owner_only' protects.
    """
    if folder.is_dir():
        return
    folder.mkdir(mode=_OWNER_FOLDER if config.get(PERMISSIONS) == OWNER_ONLY else 0o777)
    if config.get(PERMISSIONS) == OWNER_ONLY:
        # mkdir's mode passes through the umask, which could take the owner's own access away.
        folder.chmod(_OWNER_FOLDER)


def write_file(path: str, data: bytes, config: Mapping[str, Any], tool: str = "the step") -> None:
    """Write `data` to `path`, for its owner alone when the step says 'owner_only'."""
    with opened_for_writing(path, config, tool) as out:
        out.write(data)

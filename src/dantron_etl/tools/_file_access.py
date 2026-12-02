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
from ._files import MAKE_FOLDERS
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
    "is made. Every folder the step makes, with make_folders too, is the owner's alone as well; a folder "
    "already there keeps its permissions. It is refused on Windows, which has no such setting; run the flow "
    "on Linux or macOS."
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
    if config.get(MAKE_FOLDERS) and not is_remote(path):
        made_folders(Path(path).parent, config)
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


def made_folders(folder: Path, config: Mapping[str, Any], *, above: bool = True) -> list[Path]:
    """Make ``folder``, and with ``above`` every missing folder above it; return the folders made, top first.

    With 'permissions: owner_only' each folder made is its owner's alone (0700). A folder already
    there, or one something else makes meanwhile, keeps its permissions: the step never changes a
    folder it did not make.
    """
    owner_only = config.get(PERMISSIONS) == OWNER_ONLY
    missing: list[Path] = []
    place = folder
    while not place.is_dir() and (above or not missing):
        missing.append(place)
        if place.parent == place:
            break
        place = place.parent
    made: list[Path] = []
    for place in reversed(missing):
        try:
            place.mkdir(mode=_OWNER_FOLDER if owner_only else 0o777)
        except FileExistsError:
            if place.is_dir():
                continue
            raise
        if owner_only:
            # Set after making it: mkdir's mode passes through the umask, which could take the owner's own access
            # away, and a folder's default access list could add to it.
            place.chmod(_OWNER_FOLDER)
        made.append(place)
    return made


def write_file(path: str, data: bytes, config: Mapping[str, Any], tool: str = "the step") -> None:
    """Write `data` to `path`, for its owner alone when the step says 'owner_only'."""
    with opened_for_writing(path, config, tool) as out:
        out.write(data)

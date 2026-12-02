"""Files kept in cloud storage, named by an address such as 's3://bucket/folder/file.csv'.

A file tool's path can be a file on this computer or an address in a storage service. The part
before '://' says which service, and each service is a backend. Only Amazon S3 ('s3://') is built;
any other scheme is refused, naming the ones that are.

Reading fetches the object's bytes and hands them to the same code that reads a local file.
Writing builds the file exactly as a local write does, then uploads it. Every check that comes
before a local write comes before an upload. The tools call the functions here, never a backend's
own library.

Why: docs/design/tools.md#files-in-cloud-storage
"""

import fnmatch
import posixpath
import re
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Final, Protocol

from ..authoring import ConfigError, ConfigField
from ._s3 import S3

#: A scheme of two letters or more, then '://'. One letter is a Windows drive, as in 'C://data'.
_SCHEME: Final[re.Pattern[str]] = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]+)://")
_WILDCARDS: Final[str] = "*?["
#: The start of the lock file a spreadsheet program leaves beside a workbook someone has open.
_LOCK_FILE_START: Final[str] = "~$"


@dataclass(frozen=True)
class Address:
    """One object's address, split: the scheme, the bucket (or container), and the key within it."""

    text: str
    scheme: str
    bucket: str
    key: str


@dataclass(frozen=True)
class StoredObject:
    """One object a listing found: its key, its size in bytes, and when it last changed, in UTC."""

    key: str
    size: int
    modified: datetime


class Backend(Protocol):
    """What a storage service must do for the file tools. Each method refuses an error by name."""

    #: The scheme before '://', such as 's3'.
    scheme: str
    #: How the service is named in a refusal, such as 'Amazon S3'.
    title: str

    def settings(self, writes: bool) -> Mapping[str, ConfigField]:
        """The step settings this service reads, such as the profile to sign in with."""
        ...

    def notes(self, writes: bool) -> tuple[str, ...]:
        """The lines a tool's help gives about this service: how to name a file there and sign in."""
        ...

    def field_help(self, writes: bool) -> Mapping[str, str]:
        """An example for each of this service's settings."""
        ...

    def check_settings(self, tool: str, config: Mapping[str, Any], used: bool) -> None:
        """Refuse settings that do not fit together, or that are given when no address uses them."""
        ...

    def size(self, tool: str, field: str, address: Address, config: Mapping[str, Any]) -> int | None:
        """The object's size in bytes, or None when there is no object at the address."""
        ...

    def fetch(self, tool: str, field: str, address: Address, config: Mapping[str, Any]) -> bytes:
        """The object's bytes."""
        ...

    def listing(self, tool: str, field: str, bucket: str, prefix: str, config: Mapping[str, Any]) -> list[StoredObject]:
        """Every object in the bucket whose key starts with ``prefix``."""
        ...

    def upload(self, tool: str, address: Address, source: IO[bytes], config: Mapping[str, Any]) -> None:
        """Store what ``source`` holds, from its start, at the address."""
        ...

    def delete(self, tool: str, bucket: str, keys: Sequence[str], config: Mapping[str, Any]) -> None:
        """Remove the objects with these keys."""
        ...


#: Each storage service, by its scheme. A new one is added here, and every file tool takes its addresses.
_BACKENDS: Final[dict[str, Backend]] = {backend.scheme: backend for backend in (S3(),)}


def _backends() -> dict[str, Backend]:
    return _BACKENDS


def supported() -> str:
    """The addresses a step may name, as a refusal lists them."""
    return ", ".join(f"'{scheme}://' ({backend.title})" for scheme, backend in _backends().items())


def is_remote(path: Any) -> bool:
    """Whether ``path`` is an address in a storage service, such as 's3://bucket/key', rather than a file here."""
    return isinstance(path, str) and _SCHEME.match(path) is not None


def address(tool: str, field: str, path: str) -> Address:
    """``path`` split into its scheme, bucket and key, or a refusal saying what is wrong with it."""
    scheme = _SCHEME.match(path)
    assert scheme is not None, "address() is called only on a path is_remote() accepts"
    name = scheme.group(1).lower()
    if name not in _backends():
        raise ConfigError(
            f"{tool} config field '{field}' is '{path}', an address in '{scheme.group(1)}://' storage, which is not "
            f"supported yet. The addresses supported are {supported()}; any other path is a file on this computer"
        )
    bucket, _, key = path[scheme.end():].partition("/")
    if not bucket or any(mark in bucket for mark in _WILDCARDS):
        raise ConfigError(
            f"{tool} config field '{field}' is '{path}', which names no bucket after '{name}://'. Write it as "
            f"'{name}://bucket/folder/file', with no wildcard in the bucket's name"
        )
    if not key or key.endswith("/"):
        raise ConfigError(
            f"{tool} config field '{field}' is '{path}', which names a bucket or folder, not a file. Write the "
            f"file's name after the bucket, as in '{name}://{bucket}/folder/file'"
        )
    return Address(path, name, bucket, key)


def backend(found: Address) -> Backend:
    """The backend that serves this address."""
    return _backends()[found.scheme]


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _notes(writes: bool) -> tuple[str, ...]:
    found = [line for service in _BACKENDS.values() for line in service.notes(writes)]
    found.append(
        "Other storage, such as 'az://' or 'gs://', is refused for now, naming the addresses that are supported."
    )
    return tuple(found)


#: The help lines a reading tool gives about files in storage.
STORAGE_NOTES: Final[tuple[str, ...]] = _notes(writes=False)
#: The help lines a writing tool gives about files in storage.
STORAGE_WRITE_NOTES: Final[tuple[str, ...]] = _notes(writes=True)


def storage_field_help(*, writes: bool) -> dict[str, str]:
    """An example for each setting storage_settings adds."""
    found: dict[str, str] = {}
    for service in _BACKENDS.values():
        found.update(service.field_help(writes))
    return found


def storage_settings(*, writes: bool) -> dict[str, ConfigField]:
    """The settings every backend adds to a file tool, such as 'aws_profile'. ``writes`` adds the upload settings."""
    found: dict[str, ConfigField] = {}
    for service in _backends().values():
        found.update(service.settings(writes))
    return found


def check_addresses(
    tool: str, config: Mapping[str, Any], fields: Sequence[str], *, written: Sequence[str] = (), any_address: bool = False
) -> None:
    """Refuse an address that cannot be served, and a service setting nothing in the step uses.

    ``fields`` are the settings that may hold an address; ``written`` are those the step writes to.
    ``any_address`` says an address may come from the rows, so a setting is not refused as unused.
    Called from validate_config: it reads the settings only, never the network.
    """
    found = [address(tool, field, config[field]) for field in fields if is_remote(config.get(field))]
    if config.get("permissions") == "owner_only":
        uploaded = [one.text for one in found if any(config.get(field) == one.text for field in written)]
        if uploaded:
            raise ConfigError(
                f"{tool} cannot set 'permissions: owner_only' on '{uploaded[0]}': who may open an object in a "
                f"bucket is set by the bucket's own policy, not by the step. Leave 'permissions' out"
            )
    used = {one.scheme for one in found}
    for scheme, service in _backends().items():
        service.check_settings(tool, config, any_address or scheme in used)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def stored_size(tool: str, field: str, path: str, config: Mapping[str, Any]) -> int | None:
    """The size of the object at ``path``, or None when there is none. A missing bucket is refused."""
    found = address(tool, field, path)
    return backend(found).size(tool, field, found, config)


def require_object(tool: str, field: str, path: str, config: Mapping[str, Any]) -> int:
    """The size of the object at ``path``, refusing an address with nothing there, in the words used for a file."""
    found = address(tool, field, path)
    size = backend(found).size(tool, field, found, config)
    if size is None:
        raise ConfigError(f"{tool} found no file at '{path}'")
    return size


def read_bytes(tool: str, field: str, path: str, config: Mapping[str, Any]) -> bytes:
    """The bytes of the object at ``path``."""
    found = address(tool, field, path)
    return backend(found).fetch(tool, field, found, config)


@contextmanager
def local_copy(tool: str, field: str, path: str, config: Mapping[str, Any]) -> Iterator[str]:
    """The object at ``path`` saved to a temporary file of the same name, for code that reads a file by its path.

    The file is removed when the block ends.
    """
    data = read_bytes(tool, field, path, config)
    with tempfile.TemporaryDirectory(prefix="fetched_") as folder:
        copy = Path(folder) / posixpath.basename(address(tool, field, path).key)
        copy.write_bytes(data)
        yield str(copy)


def _fixed_parts(pattern_key: str) -> int:
    """How many folders at the start of a key pattern hold no wildcard."""
    parts = pattern_key.split("/")
    return next((index for index, part in enumerate(parts) if any(mark in part for mark in _WILDCARDS)), len(parts) - 1)


def _segments_match(parts: Sequence[str], segments: Sequence[str], recursive: bool) -> bool:
    """Whether a key's folders and name fit the pattern's, as a local pattern fits a file's.

    '*' and '?' stay within one part. With ``recursive``, a part that is '**' takes in any number of
    folders, none included. A wildcard does not match a name starting with a full stop, as on disk.
    """
    if not parts:
        return not segments
    head = parts[0]
    if head == "**" and recursive:
        for taken in range(len(segments) + 1):
            if taken and segments[taken - 1].startswith("."):
                break
            if _segments_match(parts[1:], segments[taken:], recursive):
                return True
        return False
    if not segments:
        return False
    if segments[0].startswith(".") and not head.startswith("."):
        return False
    return fnmatch.fnmatchcase(segments[0], head) and _segments_match(parts[1:], segments[1:], recursive)


def objects_matching(
    tool: str, field: str, pattern: str, config: Mapping[str, Any], *, recursive: bool = False
) -> list[tuple[str, StoredObject]]:
    """The objects ``pattern`` matches, each with the name it is shown by, in name order. None is not refused.

    The name is the key from the pattern's fixed folder, as for a file: 's3://b/in/*.csv' shows
    'june.csv'. A spreadsheet's lock file among or beside them is refused, as it is on disk.
    """
    found_at = address(tool, field, pattern)
    parts = found_at.key.split("/")
    fixed = _fixed_parts(found_at.key)
    prefix = "/".join(parts[:fixed]) + "/" if fixed else ""
    listed = backend(found_at).listing(tool, field, found_at.bucket, prefix, config)
    keys = {one.key for one in listed}
    matched = sorted(
        (("/".join(one.key.split("/")[fixed:]) if fixed else one.key), one)
        for one in listed
        if not one.key.endswith("/") and _segments_match(parts, one.key.split("/"), recursive)
    )
    locked: list[str] = [name for name, one in matched if posixpath.basename(one.key).startswith(_LOCK_FILE_START)]
    for _, one in matched:
        folder, name = posixpath.split(one.key)
        for lock in (_LOCK_FILE_START + name, _LOCK_FILE_START + name[2:]):
            if posixpath.join(folder, lock) in keys and lock not in locked:
                locked.append(lock)
    if locked:
        raise ConfigError(
            f"{tool} found {', '.join(repr(name) for name in locked)} beside the files '{pattern}' matches. A name "
            f"starting '{_LOCK_FILE_START}' is the lock file a spreadsheet program leaves while someone has the "
            f"workbook open. Close the workbook and run again"
        )
    return matched


def matching_objects(
    tool: str, field: str, pattern: str, config: Mapping[str, Any], *, recursive: bool = False
) -> list[tuple[str, StoredObject]]:
    """The objects ``pattern`` matches, as objects_matching gives them, refusing none in the words used for files."""
    matched = objects_matching(tool, field, pattern, config, recursive=recursive)
    if not matched:
        raise ConfigError(
            f"{tool} found no file matching config field '{field}' pattern '{pattern}'. A pattern that "
            f"matches nothing is refused, never read as no rows"
        )
    return matched


def object_address(pattern: str, key: str) -> str:
    """The address of an object a pattern found: the pattern's scheme and bucket, then the key."""
    found = _SCHEME.match(pattern)
    assert found is not None
    bucket = pattern[found.end():].partition("/")[0]
    return f"{pattern[:found.end()]}{bucket}/{key}"


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def refuse_to_overwrite_object(tool: str, path: str, field: str, allowed: bool, config: Mapping[str, Any]) -> None:
    """Refuse an object already at ``path`` unless ``field`` allows it, in the words used for a file.

    Asking also proves the bucket is there and the sign-in works, before anything is written.
    """
    found = address(tool, "path", path)
    if backend(found).size(tool, "path", found, config) is not None and not allowed:
        raise ConfigError(
            f"{tool} refuses to overwrite the file already at '{path}'. A flow that runs again "
            f"writes the same file again, so to replace it on every run, add '{field}: true' to "
            f"this step's config"
        )


def objects_in_folder(tool: str, path: str, config: Mapping[str, Any]) -> list[StoredObject]:
    """Every object directly in the folder of ``path``: not in a folder below it."""
    found = address(tool, "path", path)
    folder = posixpath.dirname(found.key)
    prefix = f"{folder}/" if folder else ""
    listed = backend(found).listing(tool, "path", found.bucket, prefix, config)
    return [one for one in listed if "/" not in one.key[len(prefix):] and one.key[len(prefix):]]


def delete_objects(tool: str, path: str, keys: Sequence[str], config: Mapping[str, Any]) -> None:
    """Remove the objects with these keys from the bucket of ``path``."""
    if keys:
        found = address(tool, "path", path)
        backend(found).delete(tool, found.bucket, keys, config)


def remove_if_there(tool: str, path: str, config: Mapping[str, Any]) -> None:
    """Remove the object at ``path``, if there is one."""
    found = address(tool, "path", path)
    service = backend(found)
    if service.size(tool, "path", found, config) is not None:
        service.delete(tool, found.bucket, [found.key], config)


def upload(tool: str, path: str, source: IO[bytes], config: Mapping[str, Any]) -> None:
    """Store what ``source`` holds at the address ``path``. Its checks were made before the file was built."""
    found = address(tool, "path", path)
    source.seek(0)
    backend(found).upload(tool, found, source, config)

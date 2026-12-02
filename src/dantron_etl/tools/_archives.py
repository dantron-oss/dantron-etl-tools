"""Files inside a zip archive, named '<archive>.zip!<path inside>', read without unpacking it.

'sent/2026-03.zip!reports/ledger.xlsx' names the file 'reports/ledger.xlsx' inside the archive
'sent/2026-03.zip'. The path is split at its first '.zip!', in any capitals. The part inside uses
'/' between folders. A reader takes the file's bytes from the archive in memory: nothing is
unpacked to disk. The archive may be a file on this computer or an object in storage, such as
's3://bucket/sent/2026-03.zip!ledger.xlsx'.

Only reading. A step that writes is refused such a path: nothing is ever written into an archive.
"""

import glob
import io
import posixpath
import zipfile
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from ..authoring import ConfigError
from ._files import LOCK_FILE_START, is_pattern, matching_files
from ._storage import is_remote, object_address, objects_matching, read_bytes, segments_match, stored_size

#: What ends an archive's name and starts the path inside it.
MARK: Final[str] = ".zip!"
#: How many of an archive's files a refusal lists when the one asked for is not there.
_LISTED: Final[int] = 5
#: The bit of an entry's flags that says it is encrypted.
_ENCRYPTED: Final[int] = 0x1


def archive_note(ending: str) -> str:
    """The help line a reader gives about files inside an archive, its files ending in ``ending``."""
    return (
        f"A file inside a zip archive is read where it sits, never unpacked: 'sent/2026-03.zip!reports/ledger{ending}'. "
        f"A pattern may match archives and files: 'sent/*.zip!*{ending}'. A missing archive or file, a damaged or "
        f"encrypted one, and a zip inside a zip are refused, naming them."
    )


def split_archive(path: Any) -> tuple[str, str] | None:
    """The archive and the path inside it, split at the first '.zip!', or None for any other path."""
    if not isinstance(path, str):
        return None
    at = path.lower().find(MARK)
    if at < 0:
        return None
    return path[: at + len(MARK) - 1], path[at + len(MARK):]


def in_archive(path: Any) -> bool:
    """Whether ``path`` names a file inside a zip archive."""
    return split_archive(path) is not None


def archive_of(path: str) -> str:
    """The file a path touches on disk or in storage: the archive, for a file inside one."""
    found = split_archive(path)
    return path if found is None else found[0]


def shown_name(path: str) -> str:
    """How a note names a file: its own name, or the archive's name, '!', and the path inside it."""
    archive, entry = split_archive(path) or (path, None)
    name = archive.replace("\\", "/").rsplit("/", 1)[-1]
    return name if entry is None else f"{name}!{entry}"


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def check_archive_path(tool: str, field: str, path: str) -> None:
    """Refuse a path inside an archive that cannot name one file in it, before anything is read."""
    found = split_archive(path)
    if found is None:
        return
    archive, entry = found
    said = f"{tool} config field '{field}' is '{path}'"
    if not entry:
        raise ConfigError(
            f"{said}, which names the archive '{archive}' but no file inside it. Write the file after the '!', "
            f"as in '{archive}!ledger.xlsx'"
        )
    inner = split_archive(entry)
    if inner is not None:
        raise ConfigError(
            f"{said}: that is a zip inside a zip ('{inner[0]}' inside '{archive}'), which is not read. A file is read "
            f"from one archive deep only; have the inner archive delivered on its own"
        )
    if "\\" in entry:
        raise ConfigError(f"{said}: the part inside the archive '{archive}' uses '/' between folders, never '\\'")
    if entry.startswith("/"):
        raise ConfigError(
            f"{said}: the part inside the archive '{archive}' starts at the archive's top, with no '/' before it"
        )
    if entry.endswith("/"):
        raise ConfigError(f"{said}, which names a folder inside the archive '{archive}', not a file")


def check_archive_settings(
    tool: str,
    config: Mapping[str, Any],
    *,
    reads: Sequence[str] = (),
    writes: Sequence[str] = (),
    other: Sequence[str] = (),
) -> None:
    """Refuse a path inside an archive where the step cannot use one, and a bad one where it can.

    ``reads`` are the settings that may name a file inside an archive. ``writes`` are settings the
    step writes to: nothing is written into an archive. ``other`` are settings that read a file, such
    as a template, where only a file on its own is taken.
    """
    for field in reads:
        if isinstance(config.get(field), str):
            check_archive_path(tool, field, config[field])
    for field in (*writes, *other):
        found = split_archive(config.get(field))
        if found is None:
            continue
        if field in writes:
            raise ConfigError(
                f"{tool} config field '{field}' is '{config[field]}', a file inside the zip archive '{found[0]}'. A "
                f"step never writes into an archive: write the file beside it, or bundle files with package_files"
            )
        raise ConfigError(
            f"{tool} config field '{field}' is '{config[field]}', a file inside the zip archive '{found[0]}'. Only "
            f"the readers and list_files look inside an archive; name a file on its own here"
        )


# ---------------------------------------------------------------------------
# One file
# ---------------------------------------------------------------------------


@contextmanager
def _opened(tool: str, field: str, archive: str, named: str, config: Mapping[str, Any], data: bytes | None = None) -> Iterator[zipfile.ZipFile]:
    """The archive, open to read, or a refusal naming it: not there, or not a zip file.

    ``named`` is the path or pattern the step gave. ``data`` is the archive's bytes when they were
    fetched already; an archive in storage is otherwise fetched whole, into memory.
    """
    source: Any = data
    if source is None and is_remote(archive):
        source = read_bytes(tool, field, archive, config)
    if source is None:
        if not Path(archive).is_file():
            what = "a folder" if Path(archive).is_dir() else "nothing"
            raise ConfigError(
                f"{tool} found no archive at '{archive}' ({what} is there), for config field '{field}' '{named}'"
            )
        source = archive
    try:
        opened = zipfile.ZipFile(io.BytesIO(source) if isinstance(source, bytes) else source)
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError, ValueError) as error:
        raise ConfigError(
            f"{tool} cannot open '{archive}' as a zip archive, for config field '{field}' '{named}': it is not a zip "
            f"file, or it is damaged ({error})"
        ) from error
    with opened:
        yield opened


def _entry(tool: str, field: str, archive_file: zipfile.ZipFile, archive: str, entry: str) -> zipfile.ZipInfo:
    """The file ``entry`` in the archive, or a refusal: not there, a folder, or encrypted."""
    try:
        info = archive_file.getinfo(entry)
    except KeyError:
        names = archive_file.namelist()
        if entry + "/" in names:
            raise ConfigError(
                f"{tool} config field '{field}' names '{entry}' inside the archive '{archive}', which is a folder there, "
                f"not a file"
            ) from None
        files = sorted(name for name in names if not name.endswith("/"))
        listed = ", ".join(repr(name) for name in files[:_LISTED])
        more = f", and {len(files) - _LISTED} more" if len(files) > _LISTED else ""
        holds = f"It holds {listed}{more}" if files else "It holds no file"
        raise ConfigError(
            f"{tool} found no file '{entry}' inside the archive '{archive}' (config field '{field}'). {holds}. A name "
            f"inside an archive must match exactly, capitals and folders included"
        ) from None
    if info.is_dir():
        raise ConfigError(
            f"{tool} config field '{field}' names '{entry}' inside the archive '{archive}', which is a folder there, not a file"
        )
    _refuse_encrypted(tool, info, archive)
    return info


def _refuse_encrypted(tool: str, info: zipfile.ZipInfo, archive: str) -> None:
    if info.flag_bits & _ENCRYPTED:
        raise ConfigError(
            f"{tool} cannot read '{info.filename}' inside the archive '{archive}': it is encrypted, and a step holds no "
            f"password. Have it delivered without one"
        )


def _read(tool: str, archive_file: zipfile.ZipFile, info: zipfile.ZipInfo, archive: str) -> bytes:
    """The bytes of one file in the archive, or a refusal when the archive is damaged."""
    try:
        return archive_file.read(info)
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError, NotImplementedError, RuntimeError) as error:
        raise ConfigError(
            f"{tool} cannot read '{info.filename}' inside the archive '{archive}': the archive is damaged, or packed in a "
            f"way that cannot be unpacked here ({error})"
        ) from error


def entry_size(tool: str, field: str, path: str, config: Mapping[str, Any]) -> int:
    """The size of the file inside an archive that ``path`` names, refusing what cannot be read."""
    archive, entry = _split(path)
    with _opened(tool, field, archive, path, config) as archive_file:
        return _entry(tool, field, archive_file, archive, entry).file_size


def entry_bytes(tool: str, field: str, path: str, config: Mapping[str, Any]) -> bytes:
    """The bytes of the file inside an archive that ``path`` names, read in memory."""
    archive, entry = _split(path)
    with _opened(tool, field, archive, path, config) as archive_file:
        return _read(tool, archive_file, _entry(tool, field, archive_file, archive, entry), archive)


def _split(path: str) -> tuple[str, str]:
    found = split_archive(path)
    assert found is not None, "called only on a path in_archive() accepts"
    return found


# ---------------------------------------------------------------------------
# Several files, by a pattern
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    """One file inside an archive that a pattern matched.

    ``shown`` is its name from the pattern's folder: the archive as a matched file is shown, '!', and
    the whole path inside, as in '2026-03.zip!reports/ledger.xlsx'. ``path`` is the same with the
    archive's full path. ``modified`` is the date the archive stores for it, read as UTC.
    """

    shown: str
    path: str
    name: str
    size: int
    modified: datetime | None
    read: Callable[[], bytes]


def entries_matching(
    tool: str, field: str, pattern: str, config: Mapping[str, Any], *, recursive: bool = False
) -> list[Entry]:
    """The files inside archives that ``pattern`` matches, in name order. None is not refused.

    The part before '!' matches archives as any pattern matches files; the part after matches the
    files inside each, by the same rules: '*' stays within one folder, and with ``recursive`` a part
    that is '**' crosses folders. Folders inside an archive are not listed. A matched archive that is
    not a zip file, and a matched file that is encrypted, are refused.
    """
    return _entries(tool, field, pattern, config, recursive)[0]


def matching_entries(
    tool: str, field: str, pattern: str, config: Mapping[str, Any], *, recursive: bool = False
) -> list[Entry]:
    """The files inside archives that ``pattern`` matches, refusing none, and saying whether an archive matched."""
    found, archives = _entries(tool, field, pattern, config, recursive)
    if found:
        return found
    archive, entry = _split(pattern)
    if not archives:
        what = f"at '{archive}'" if not is_pattern(archive) else f"matching '{archive}'"
        raise ConfigError(
            f"{tool} found no archive {what}, for config field '{field}' pattern '{pattern}'. A pattern that matches "
            f"nothing is refused, never read as no rows"
        )
    listed = ", ".join(repr(one) for one in archives[:_LISTED])
    raise ConfigError(
        f"{tool} found no file matching '{entry}' inside the archive(s) config field '{field}' pattern '{pattern}' "
        f"matches ({listed}). A pattern that matches nothing is refused, never read as no rows"
    )


def _entries(
    tool: str, field: str, pattern: str, config: Mapping[str, Any], recursive: bool
) -> tuple[list[Entry], list[str]]:
    """The files matched, and the archives matched, by their shown names."""
    check_archive_path(tool, field, pattern)
    archive_pattern, entry_pattern = _split(pattern)
    wanted = entry_pattern.split("/")
    found: list[Entry] = []
    archives = _archives(tool, field, archive_pattern, config, recursive)
    for archive_shown, archive in archives:
        data = read_bytes(tool, field, archive, config) if is_remote(archive) else None
        with _opened(tool, field, archive, pattern, config, data) as archive_file:
            files = [info for info in archive_file.infolist() if not info.is_dir()]
            matched = sorted(
                (info for info in files if segments_match(wanted, info.filename.split("/"), recursive)),
                key=lambda info: info.filename,
            )
            _refuse_lock_files(tool, pattern, archive, matched, {info.filename for info in files})
            for info in matched:
                _refuse_encrypted(tool, info, archive)
                found.append(
                    Entry(
                        shown=f"{archive_shown}!{info.filename}",
                        path=f"{archive}!{info.filename}",
                        name=posixpath.basename(info.filename),
                        size=info.file_size,
                        modified=_modified(info),
                        read=_reader(tool, field, archive, pattern, info.filename, config, data),
                    )
                )
    return found, [shown for shown, _ in archives]


def _archives(tool: str, field: str, pattern: str, config: Mapping[str, Any], recursive: bool) -> list[tuple[str, str]]:
    """The archives the part before '!' matches, each with the name it is shown by. None is not refused."""
    if not is_pattern(pattern):
        there = stored_size(tool, field, pattern, config) is not None if is_remote(pattern) else Path(pattern).is_file()
        return [(posixpath.basename(pattern.replace("\\", "/")), pattern)] if there else []
    if is_remote(pattern):
        return [
            (shown, object_address(pattern, one.key))
            for shown, one in objects_matching(tool, field, pattern, config, recursive=recursive)
        ]
    if not any(Path(hit).is_file() for hit in glob.glob(pattern, recursive=recursive)):
        return []
    return [(shown, str(path)) for shown, path in matching_files(tool, field, pattern, recursive=recursive)]


def _reader(
    tool: str, field: str, archive: str, pattern: str, entry: str, config: Mapping[str, Any], data: bytes | None
) -> Callable[[], bytes]:
    """A way to read one matched file later: the archive is opened again, or its fetched bytes reused."""

    def read() -> bytes:
        with _opened(tool, field, archive, pattern, config, data) as archive_file:
            return _read(tool, archive_file, _entry(tool, field, archive_file, archive, entry), archive)

    return read


def _modified(info: zipfile.ZipInfo) -> datetime | None:
    """The date and time the archive stores for a file, read as UTC; an archive stores no time zone."""
    try:
        return datetime(*info.date_time, tzinfo=timezone.utc)
    except ValueError:
        return None


def _refuse_lock_files(tool: str, pattern: str, archive: str, matched: Sequence[zipfile.ZipInfo], names: set[str]) -> None:
    """Refuse a spreadsheet's lock file among or beside the matched files, as on disk."""
    locked = [info.filename for info in matched if posixpath.basename(info.filename).startswith(LOCK_FILE_START)]
    for info in matched:
        folder, name = posixpath.split(info.filename)
        for lock in (LOCK_FILE_START + name, LOCK_FILE_START + name[2:]):
            where = posixpath.join(folder, lock)
            if where in names and where not in locked:
                locked.append(where)
    if locked:
        raise ConfigError(
            f"{tool} found {', '.join(repr(name) for name in locked)} inside the archive '{archive}', beside the files "
            f"'{pattern}' matches. A name starting '{LOCK_FILE_START}' is the lock file a spreadsheet program leaves "
            f"while someone has the workbook open, so it may have been packed half-edited. Ask for the archive again"
        )

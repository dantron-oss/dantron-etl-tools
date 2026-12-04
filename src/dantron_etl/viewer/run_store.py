"""Runs kept in storage that lasts, such as 's3://bucket/etl-runs', and opened from any computer.

A project whose ``runs_folder`` is an address saves each run on this computer first, exactly as it
saves one to a folder, then uploads every file, then uploads ``complete.json`` last. A run is shown
only once its ``complete.json`` is there, so a run whose upload stopped half way is never shown.

In storage each run has a folder of its own, ``<address>/<pipeline>/<run id>/``, and is never
written again. A run id starts with the moment it was saved, in UTC, so the newest sorts last.
Expiring old runs is left to the storage's own rules, such as an S3 lifecycle rule.

Opening a run reads its ``complete.json`` only. Each other file is fetched the first time the page
asks for it and kept in a cache on this computer, outside the project, keyed by the run's address and
the file's name. A run in storage never changes, so a file in the cache is never out of date. The
cache drops a run not opened for 14 days, and the runs opened longest ago once it holds more than
2 GB.

Why: docs/design/run-storage.md
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import posixpath
import secrets
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from ..cli import COMMAND
from ..errors import ConfigError
from ..storage import STORAGE_SCHEME, Address, Backend, backend_for, supported_addresses

__all__ = [
    "CACHE_ENV",
    "CACHE_MAX_AGE_DAYS",
    "CACHE_MAX_BYTES",
    "COMPLETE_FILE",
    "RUNS_TOOL",
    "cache_root",
    "chain_run_address",
    "fetcher",
    "new_run_id",
    "read_marker",
    "run_address",
    "stored_chain_runs",
    "stored_runs",
    "sweep_cache",
    "upload_file",
    "upload_run",
]

#: The file uploaded last, once every other file of the run is there. It holds the run's record.
COMPLETE_FILE: Final[str] = "complete.json"
#: Who a refusal names when saving or opening a run in storage.
RUNS_TOOL: Final[str] = "The runs folder"
#: Names a folder to keep the cache of fetched run files in, instead of this computer's usual one.
CACHE_ENV: Final[str] = COMMAND.split("-")[0].upper() + "_RUN_CACHE"
CACHE_MAX_AGE_DAYS: Final[int] = 14
CACHE_MAX_BYTES: Final[int] = 2 * 1024**3
#: The file in each cached run that says when it was last opened.
_USED: Final[str] = ".used"
#: How many files of a run are uploaded at once.
_UPLOADS_AT_ONCE: Final[int] = 8

#: complete.json of each run read so far, by the run's address. A run in storage never changes.
_MARKERS: dict[str, dict[str, Any]] = {}
#: A chain run's record read so far, by its address.
_CHAIN_RUNS: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()
_SWEPT: list[float] = []


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------


def _split(address: str) -> tuple[Backend, Address]:
    """The backend serving ``address`` and the address split into bucket and key. Refused when none serves it."""
    found = STORAGE_SCHEME.match(address)
    backend = backend_for(found.group(1)) if found else None
    if found is None or backend is None:
        raise ConfigError(
            f"{RUNS_TOOL} cannot use {address!r}: it is not an address in storage this library can reach. The "
            f"addresses supported are {supported_addresses()}"
        )
    bucket, _, key = address[found.end():].partition("/")
    return backend, Address(address, found.group(1).lower(), bucket, key.strip("/"))


def _joined(*parts: str) -> str:
    return "/".join(part.strip("/") for part in parts if part.strip("/"))


def new_run_id() -> str:
    """A new run's own folder name: the moment now, in UTC, then a random part. Later ones sort after."""
    return f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H-%M-%S-%fZ')}-{secrets.token_hex(3)}"


def run_address(store: str, name: str, run_id: str) -> str:
    """The address of one run's folder: ``<store>/<pipeline>/<run id>``."""
    return f"{store.rstrip('/')}/{name}/{run_id}"


def chain_run_address(store: str, folder: str, file_name: str) -> str:
    """The address of one chain run's record: ``<store>/<chain>.chain/<file name>``."""
    return f"{store.rstrip('/')}/{folder}/{file_name}"


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------


def _files(folder: Path) -> list[str]:
    """Every file under ``folder``, as a path relative to it with '/' between its parts, in name order."""
    found = []
    for parent, _, names in os.walk(folder):
        for name in names:
            found.append(Path(parent, name).relative_to(folder).as_posix())
    return sorted(found)


def upload_file(address: str, settings: Mapping[str, Any], path: Path) -> None:
    """Store the file at ``path`` at ``address``. Refused by name, as every storage failure is."""
    backend, found = _split(address)
    with open(path, "rb") as source:
        backend.upload(RUNS_TOOL, found, source, settings)


def upload_run(address: str, settings: Mapping[str, Any], folder: Path) -> None:
    """Upload every file of the run saved in ``folder`` to the run's folder at ``address``, then its complete.json.

    complete.json goes last, and only once every other file is there. It holds the run's record,
    read from the run's run.json, and the size of every file uploaded.
    """
    files = _files(folder)
    sizes = {name: (folder / name).stat().st_size for name in files}
    with ThreadPoolExecutor(max_workers=_UPLOADS_AT_ONCE) as pool:
        # Every upload is waited for; the first refusal, if any, is raised once all have ended.
        for done in [pool.submit(upload_file, f"{address}/{name}", settings, folder / name) for name in files]:
            done.result()
    record_file = folder / "run.json"
    record = json.loads(record_file.read_text(encoding="utf8")) if record_file.is_file() else {}
    marker = {"run": record, "files": sizes, "uploaded": datetime.now(timezone.utc).isoformat()}
    backend, found = _split(f"{address}/{COMPLETE_FILE}")
    backend.upload(RUNS_TOOL, found, io.BytesIO(json.dumps(marker, indent=1).encode("utf8")), settings)
    with _LOCK:
        _MARKERS[address] = marker


# ---------------------------------------------------------------------------
# Finding saved runs
# ---------------------------------------------------------------------------


def read_marker(address: str, settings: Mapping[str, Any]) -> dict[str, Any] | None:
    """The complete.json of the run at ``address``, or None when there is none: the run is not complete."""
    address = address.rstrip("/")
    with _LOCK:
        if address in _MARKERS:
            return _MARKERS[address]
    backend, found = _split(f"{address}/{COMPLETE_FILE}")
    if backend.size(RUNS_TOOL, "runs_folder", found, settings) is None:
        return None
    marker = json.loads(backend.fetch(RUNS_TOOL, "runs_folder", found, settings).decode("utf8"))
    if not isinstance(marker, dict) or not isinstance(marker.get("run"), dict) or not isinstance(marker.get("files"), dict):
        return None
    with _LOCK:
        _MARKERS[address] = marker
    return marker


def stored_runs(store: str, settings: Mapping[str, Any], name: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """Each complete run of pipeline ``name`` kept at ``store``, the newest first: its address and complete.json.

    A run with no complete.json, whose upload stopped or is still going, is passed over.
    """
    backend, found = _split(store)
    prefix = _joined(found.key, name) + "/"
    for run_id in sorted(backend.folders(RUNS_TOOL, "runs_folder", found.bucket, prefix, settings), reverse=True):
        address = run_address(store, name, run_id)
        marker = read_marker(address, settings)
        if marker is not None:
            yield address, marker


def stored_chain_runs(store: str, settings: Mapping[str, Any], folder: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """Each chain run's record kept in ``<store>/<folder>/``, the newest first: its address and what it holds.

    A chain run is one object, written whole or not at all, so it needs no complete.json of its own.
    A record that does not read back is passed over.
    """
    backend, found = _split(store)
    prefix = _joined(found.key, folder) + "/"
    listed = backend.listing(RUNS_TOOL, "runs_folder", found.bucket, prefix, settings)
    names = sorted((one.key[len(prefix):] for one in listed), reverse=True)
    for file_name in names:
        if "/" in file_name or not file_name.endswith(".json"):
            continue
        address = chain_run_address(store, folder, file_name)
        with _LOCK:
            data = _CHAIN_RUNS.get(address)
        if data is None:
            try:
                data = json.loads(backend.fetch(RUNS_TOOL, "runs_folder", _split(address)[1], settings).decode("utf8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            with _LOCK:
                _CHAIN_RUNS[address] = data
        yield address, data


# ---------------------------------------------------------------------------
# Opening a run: its files fetched as they are asked for, into a cache on this computer
# ---------------------------------------------------------------------------


def cache_root() -> Path:
    """The folder fetched run files are kept in: CACHE_ENV when set, else this computer's usual cache folder."""
    named = os.environ.get(CACHE_ENV)
    if named:
        return Path(named)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / COMMAND / "run-cache"


def cache_folder(address: str) -> Path:
    """The folder one run's fetched files are kept in: named from its address, so two runs never meet."""
    return cache_root() / hashlib.sha256(address.rstrip("/").encode("utf8")).hexdigest()[:24]


def fetcher(address: str, settings: Mapping[str, Any], *, sweep: bool = True) -> Callable[[str], bool]:
    """A function that makes one file of the run at ``address`` ready in its cache folder.

    Given a file's name, as the run's own index names it, it answers True once the file is in the cache
    folder, fetching it first if it is not there yet, and False when the run has no such file.
    """
    from .runs import _make_folder, _owner_only

    address = address.rstrip("/")
    folder = cache_folder(address)
    marker = read_marker(address, settings)
    if marker is None:
        raise ConfigError(f"{RUNS_TOOL} found no complete run at '{address}': {COMPLETE_FILE} is not there")
    if sweep:
        sweep_cache()
    _make_folder(folder)
    with contextlib.suppress(OSError):
        (folder / _USED).write_bytes(b"")

    def fetch(name: str) -> bool:
        # Only a file the run's complete.json lists, and never one that would land outside its folder.
        if name not in marker["files"] or any(part in ("", ".", "..") for part in name.split("/")):
            return False
        local = folder.joinpath(*name.split("/"))
        if local.is_file():
            return True
        backend, found = _split(f"{address}/{name}")
        data = backend.fetch(RUNS_TOOL, "runs_folder", found, settings)
        _make_folder(local.parent)
        incoming = local.with_name(f".{local.name}.{secrets.token_hex(4)}.incoming")
        incoming.write_bytes(data)
        _owner_only(incoming, 0o600)
        os.replace(incoming, local)
        return True

    return fetch


def _size(folder: Path) -> int:
    total = 0
    for parent, _, names in os.walk(folder):
        for name in names:
            with contextlib.suppress(OSError):
                total += (Path(parent) / name).stat().st_size
    return total


def _last_used(folder: Path) -> float:
    try:
        return (folder / _USED).stat().st_mtime
    except OSError:
        try:
            return folder.stat().st_mtime
        except OSError:
            return 0.0


def sweep_cache(
    *, now: float | None = None, max_age_days: int = CACHE_MAX_AGE_DAYS, max_bytes: int = CACHE_MAX_BYTES
) -> list[Path]:
    """Drop cached runs not opened for ``max_age_days``, then the ones opened longest ago until the cache
    holds at most ``max_bytes``. Returns the folders dropped. At most once an hour when called with no
    arguments; a folder in use elsewhere and not removable is left for the next sweep.
    """
    moment = time.time() if now is None else now
    if now is None and max_age_days == CACHE_MAX_AGE_DAYS and max_bytes == CACHE_MAX_BYTES:
        with _LOCK:
            if _SWEPT and moment - _SWEPT[-1] < 3600:
                return []
            _SWEPT.append(moment)
    root = cache_root()
    if not root.is_dir():
        return []
    runs = sorted((one for one in root.iterdir() if one.is_dir()), key=_last_used)
    dropped: list[Path] = []
    kept: list[tuple[Path, int]] = []
    for folder in runs:
        if moment - _last_used(folder) > max_age_days * 86400:
            shutil.rmtree(folder, ignore_errors=True)
            dropped.append(folder)
        else:
            kept.append((folder, _size(folder)))
    total = sum(size for _, size in kept)
    for folder, size in kept:
        if total <= max_bytes:
            break
        shutil.rmtree(folder, ignore_errors=True)
        dropped.append(folder)
        total -= size
    return dropped


def file_name(address: str) -> str:
    """The last part of an address: a run's id, or a file's name."""
    return posixpath.basename(address.rstrip("/"))

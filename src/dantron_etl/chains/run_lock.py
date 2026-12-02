"""One real run of a chain at a time, for one set of parameter values.

A chain run for real takes a lock file before its first pipeline starts and removes it when the run
ends, however it ends. A second run of the same chain with the same values is refused while the
lock is held, naming who holds it and since when. A lock left by a run whose process has gone, on
this computer, is cleared and the run goes on. A lock from another computer is never cleared here:
this computer cannot tell whether that run is still going.

The lock is in the chain's runs folder, ``<runs folder>/<chain>.chain/``, named from the chain and a
hash of its values, so the same chain with other values (another month, say) can run alongside.

Why: docs/design/chains.md#one-real-run-at-a-time
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import secrets
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .chain_file import ChainError

__all__ = ["ChainAlreadyRunning", "RunLock", "lock_path", "process_alive", "take_lock"]

#: Read once; a test may change it to follow the Windows path.
ON_WINDOWS = os.name == "nt"


class ChainAlreadyRunning(ChainError):
    """A real run of this chain, with these values, is already going, or its lock was left behind."""


@dataclass(frozen=True)
class RunLock:
    """A lock this process holds. ``release`` removes it, and only if it is still this one."""

    path: Path
    token: str

    def release(self) -> None:
        holder = _read(self.path)
        if holder is not None and holder.get("token") == self.token:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass


def lock_path(folder: Path, chain: str, values: Mapping[str, Any]) -> Path:
    """Where the lock for this chain and these values goes: ``<chain>-<hash of the values>.lock``."""
    text = json.dumps({key: str(value) for key, value in values.items()}, sort_keys=True, separators=(",", ":"))
    return folder / f"{chain}-{hashlib.sha256(text.encode('utf8')).hexdigest()[:12]}.lock"


def take_lock(path: Path, chain: str, say: Callable[[str], None]) -> RunLock:
    """Take the lock at ``path`` or refuse with :class:`ChainAlreadyRunning`. Nothing has run yet.

    The file is made with O_CREAT and O_EXCL, so of two runs starting together only one makes it.
    """
    token = secrets.token_hex(8)
    record = {
        "chain": chain,
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "user": _user(),
        "started": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "token": token,
    }
    for _ in range(3):
        try:
            handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            holder = _read(path)
            if _clear_if_gone(path, holder, chain, say):
                continue
            raise ChainAlreadyRunning(_held(path, holder, chain)) from None
        with os.fdopen(handle, "w", encoding="utf8") as out:
            json.dump(record, out)
        return RunLock(path, token)
    raise ChainAlreadyRunning(
        f"Chain '{chain}' could not take its lock at {path}: another run kept taking it first. Nothing was run."
    )


def _clear_if_gone(path: Path, holder: Mapping[str, Any] | None, chain: str, say: Callable[[str], None]) -> bool:
    """Remove a lock left by a process that has gone, on this computer. True when it was removed."""
    if holder is None or holder.get("host") != socket.gethostname() or not isinstance(holder.get("pid"), int):
        return False
    if process_alive(holder["pid"]) is not False:
        return False
    # Move it aside first and check it is the one judged stale, so a lock another run has just taken is not removed.
    aside = path.with_name(f".{path.name}.{secrets.token_hex(4)}.stale")
    try:
        os.replace(path, aside)
    except FileNotFoundError:
        return True
    if _read(aside) != holder:
        try:
            os.link(aside, path)
        except OSError:
            pass
        aside.unlink(missing_ok=True)
        return False
    aside.unlink(missing_ok=True)
    say(
        f"Cleared the lock left by an earlier run of chain '{chain}' (process {holder['pid']}, started "
        f"{holder.get('started')} UTC by {holder.get('user')}), which is no longer running on this computer."
    )
    return True


def _held(path: Path, holder: Mapping[str, Any] | None, chain: str) -> str:
    """Why the lock cannot be taken, and what to do."""
    if holder is None:
        return (
            f"Chain '{chain}' is already being run with these values, or its lock file at {path} is damaged: it "
            f"cannot be read. If no run of this chain is going, delete that file and run again. Nothing was run."
        )
    who = (
        f"{holder.get('user')} started it on {holder.get('host')} at {holder.get('started')} UTC "
        f"(process {holder.get('pid')})"
    )
    if holder.get("host") != socket.gethostname():
        return (
            f"Chain '{chain}' is already running with these values on another computer: {who}. This computer "
            f"cannot tell whether that run is still going. If that computer is gone or its run was stopped, "
            f"delete {path} and run again. Nothing was run."
        )
    return (
        f"Chain '{chain}' is already running with these values: {who}. Wait for it to end. If it is stuck, "
        f"stop that process; the next run then clears the lock itself. Nothing was run."
    )


def _read(path: Path) -> dict[str, Any] | None:
    """The lock's record, or None when it is gone, half-written or not a record."""
    try:
        found = json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 -- getuser raises different errors on different systems
        return "an unknown user"


def process_alive(pid: int) -> bool | None:
    """True when the process is running on this computer, False when it is not, None when it cannot be told.

    On Windows this never calls os.kill: there, signal 0 is CTRL_C_EVENT and would stop the process.
    """
    if pid <= 0:
        return None
    if ON_WINDOWS:
        return _windows_process_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it is there, run by another account
    except OSError:
        return None
    return True


def _windows_process_alive(pid: int) -> bool | None:  # pragma: no cover -- Windows only
    """Ask Windows whether the process is running, without sending it anything."""
    import ctypes

    query_limited_information, still_active = 0x1000, 259
    error_invalid_parameter, error_access_denied = 87, 5
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    handle = kernel.OpenProcess(query_limited_information, False, pid)
    if not handle:
        error = ctypes.get_last_error()  # type: ignore[attr-defined]
        if error == error_invalid_parameter:
            return False
        return True if error == error_access_denied else None
    try:
        code = ctypes.c_ulong()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        return code.value == still_active
    finally:
        kernel.CloseHandle(handle)

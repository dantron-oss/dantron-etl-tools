"""The folder a preview lands in: where a reader that saves what it read puts it during a preview.

A preview must never change anything outside the viewer. A reader such as get_api runs in a preview,
and with 'land_to' it saves every answer it read. So the viewer's preview names a folder of its own
here, inside the run it is saving, and the step lands there instead of in 'land_to'. A real run, and
code that calls the runner itself, name no folder, and the step lands in 'land_to' as written.

The runner also says which step is running, so each step lands in a folder of its own and two steps
never meet. Neither is a setting: the step's configuration, its fingerprint and what a real run
writes stay the same.

Why: docs/design/viewer.md#a-preview-lands-in-its-own-run
"""

import hashlib
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Final

from .errors import ConfigError

__all__ = ["LANDED", "landed_folder_name", "preview_lands_in", "preview_landing_folder", "running_step"]

#: The folder inside a saved preview that holds what its steps landed, one folder per step.
LANDED: Final[str] = "landed"

_preview_folder: ContextVar[Path | None] = ContextVar("preview_folder", default=None)
_running_step: ContextVar[str | None] = ContextVar("running_step", default=None)

_SAFE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]+")


@contextmanager
def preview_lands_in(folder: Path) -> Iterator[None]:
    """Make every step that lands answers inside the ``with`` block land them under ``folder``."""
    token = _preview_folder.set(Path(folder))
    try:
        yield
    finally:
        _preview_folder.reset(token)


@contextmanager
def running_step(step_id: str) -> Iterator[None]:
    """Say that step ``step_id`` is the one running inside the ``with`` block. The runner sets it."""
    token = _running_step.set(step_id)
    try:
        yield
    finally:
        _running_step.reset(token)


def landed_folder_name(step_id: str) -> str:
    """The name of the folder step ``step_id`` lands in during a preview: its id, made safe for a file system.

    An id that is not already letters, digits, '_' and '-' gets those characters and a short
    fingerprint of the whole id, so two ids never give one name.
    """
    if _SAFE.fullmatch(step_id):
        return step_id
    plain = re.sub(r"[^A-Za-z0-9_-]", "_", step_id)
    return f"{plain}-{hashlib.sha256(step_id.encode('utf-8')).hexdigest()[:8]}"


def preview_landing_folder() -> Path | None:
    """The folder the running step lands in during a preview, or None in a real run.

    Refused when a preview names a folder but no step is running: two steps would land in one place.
    """
    folder = _preview_folder.get()
    if folder is None:
        return None
    step_id = _running_step.get()
    if step_id is None:
        raise ConfigError(
            "a preview gave a folder to land answers in, but no step is running, so there is no folder of the "
            "step's own to land them in. Run the step through run_pipeline"
        )
    return folder / landed_folder_name(step_id)

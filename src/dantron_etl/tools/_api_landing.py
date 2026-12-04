"""Saving a web API's answers as they came, and reading them back later without calling it again.

What is here: the folder a step lands its answers in, on this computer or in storage; the name of
each landed file; the manifest that lists them; and the replay that reads them back, checking each
file against the SHA-256 the manifest gives for it.

A landing writes every answer first, then 'landing.json', the settings a replay must match, and
'manifest.json' last. A run that fails part way leaves no manifest, so a replay refuses the folder
rather than reading half of it. Nothing written holds a secret: an address keeps its parameter
names and loses their values, and an answer holding a secret value is refused, not saved.

Why: docs/design/tools.md#get_api
"""

import hashlib
import io
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import ConfigError, DataError
from ._archives import archive_of, in_archive
from ._file_access import made_folders, opened_for_writing
from ._files import MAKE_FOLDERS, refuse_a_file_in_the_way
from ._per_value import refuse_unsafe_file_names
from ._storage import address, is_remote, read_bytes, remove_if_there, stored_size, upload

#: The file listing every landed answer, keyed by its file name.
MANIFEST: Final[str] = "manifest.json"
#: The file holding the settings a replay must match, and each request's name and body.
SETTINGS: Final[str] = "landing.json"
#: What 'landing.json' says it is, so another folder's JSON is not read as one.
_KIND: Final[str] = "get_api landing"
_VERSION: Final[int] = 1
#: The fields of each manifest entry, in the order they are written.
ENTRY_FIELDS: Final[tuple[str, ...]] = ("request", "source", "method", "status", "received_at", "bytes", "sha256", "rows", "page")
#: The settings 'landing.json' holds only when a step sets them, so a landing without them is unchanged.
OPTIONAL_SETTINGS: Final[tuple[str, ...]] = ("column_names_at", "column_name_key", "total_at")
#: The settings a replay must share with the landing, because they decide what each answer gives.
MATCHED_SETTINGS: Final[tuple[str, ...]] = ("method", "format", "records_at", *OPTIONAL_SETTINGS)
#: The field a manifest entry adds when the step checks a total: the number of records the source stated.
TOTAL: Final[str] = "total"
#: A landed name that would be taken for a later page of another name, such as 'a.p0002.csv'.
_PAGE_MARK: Final[re.Pattern[str]] = re.compile(r"\.p\d+\.[^.]+$", re.IGNORECASE)
#: How the manifest names a request that failed under on_error: record, followed by the request's name.
#: The ':' keeps it from ever being taken for a file in the folder.
FAILED: Final[str] = "failed: "
#: The field a failed request's manifest entry adds: what went wrong.
ERROR: Final[str] = "error"


@dataclass(frozen=True)
class Answer:
    """One answer to land: which request and page it is, what was asked, and the body as it came.

    ``extra`` holds manifest fields written only when a step uses the setting behind them, such as
    the 'after' value keyset paging sent, so a landing without them is unchanged.
    """

    request: int
    name: str | None
    page: int
    method: str
    source: str
    status: int
    received_at: str
    body: bytes
    rows: int
    total: int | None = None
    extra: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class Failure:
    """One planned request that failed under on_error: record: nothing of it is landed, and the manifest lists it."""

    request: int
    name: str
    method: str
    source: str
    status: int | None
    received_at: str
    error: str


@dataclass(frozen=True)
class Landed:
    """One file a replay reads back: its name, which request and page it is, its bytes, and its rows."""

    file: str
    request: int
    page: int
    body: bytes
    rows: int
    total: int | None = None


def extension(file_format: str) -> str:
    """The ending a landed file takes: '.json' or '.csv'."""
    return f".{file_format}"


def joined(folder: str, name: str) -> str:
    """The path of ``name`` in ``folder``, on this computer or in storage."""
    if is_remote(folder):
        return f"{folder.rstrip('/')}/{name}"
    return str(Path(folder) / name)


def check_folder_setting(tool: str, field: str, folder: str) -> None:
    """Refuse a folder in storage that cannot be served, or one inside an archive, read from the settings alone."""
    if in_archive(folder):
        raise ConfigError(
            f"{tool} config field '{field}' is '{folder}', a folder inside the zip archive '{archive_of(folder)}'. A "
            f"landing folder is on this computer or in storage, never inside an archive"
        )
    if is_remote(folder):
        address(tool, field, joined(folder, MANIFEST))


def check_land_name(tool: str, field: str, name: str, file_format: str) -> None:
    """Refuse a landed name that cannot be a file name, has the wrong ending, or would clash with another."""
    try:
        refuse_unsafe_file_names(tool, pl.DataFrame({field: [name]}), field)
    except DataError as error:
        raise ConfigError(str(error)) from None
    _check_ending(tool, f"config field {field!r}", name, file_format)


def check_land_names(tool: str, frame: pl.DataFrame, column: str, file_format: str, port: str) -> None:
    """Refuse a column of landed names: one that cannot be a file name, the wrong ending, or two naming one file."""
    refuse_unsafe_file_names(tool, frame, column)
    for name in frame[column].to_list():
        _check_ending(tool, f"column {column!r} of port {port!r}", name, file_format)


def _check_ending(tool: str, where: str, name: str, file_format: str) -> None:
    ending = extension(file_format)
    if not name.lower().endswith(ending):
        raise ConfigError(
            f"{tool} {where} holds {name!r}, which does not end in {ending!r}; a landed {file_format} answer keeps "
            f"its ending, so read_{file_format} can open it later"
        )
    if name.lower() in (MANIFEST, SETTINGS):
        raise ConfigError(f"{tool} {where} holds {name!r}, a name the landing keeps for itself; choose another")
    if _PAGE_MARK.search(name):
        raise ConfigError(
            f"{tool} {where} holds {name!r}, which ends like a later page of another name (such as "
            f"'name.p0002{ending}'); choose a name without '.p' and digits before {ending!r}"
        )


def file_names(answers: Sequence[Answer], names: Sequence[str] | None, file_format: str) -> list[str]:
    """The file each answer lands in.

    Without names, 'page-0001.json', 'page-0002.json' and so on, counted over the whole step. With a
    name for each request, its first page takes the name and each later page the name with the page
    number before the ending: 'card.csv', 'card.p0002.csv'.
    """
    ending = extension(file_format)
    if names is None:
        return [f"page-{number:04d}{ending}" for number in range(1, len(answers) + 1)]
    found: list[str] = []
    for answer in answers:
        name = names[answer.request]
        found.append(name if answer.page == 1 else f"{name[:-len(ending)]}.p{answer.page:04d}{name[-len(ending):]}")
    return found


# ---------------------------------------------------------------------------
# Landing
# ---------------------------------------------------------------------------


def refuse_landed_folder(tool: str, folder: str, overwrite: bool, config: Mapping[str, Any]) -> None:
    """Refuse a folder that already holds a manifest unless 'overwrite' allows it, and one that cannot be made.

    The folder is made when its parent exists, or, with 'make_folders', with every folder above it.
    Called before any request, so nothing is asked of the web API when the answers could not be kept.
    """
    manifest = joined(folder, MANIFEST)
    if is_remote(folder):
        there = stored_size(tool, "land_to", manifest, config) is not None
    else:
        place = Path(folder)
        if place.exists() and not place.is_dir():
            raise ConfigError(f"{tool} cannot land answers in '{folder}': it is a file, not a folder")
        if not place.exists() and not place.parent.is_dir():
            if config.get(MAKE_FOLDERS):
                refuse_a_file_in_the_way(tool, "land_to", folder, place.parent)
            else:
                raise ConfigError(
                    f"{tool} cannot land answers in '{folder}': the folder '{place.parent}' it goes in does not exist. "
                    f"Create it first, or change config field 'land_to', or add '{MAKE_FOLDERS}: true' to make it"
                )
        there = (place / MANIFEST).exists()
    if there and not overwrite:
        raise ConfigError(
            f"{tool} refuses to land answers in '{folder}': it already holds a {MANIFEST}, the record of answers "
            "landed before, perhaps the ones a month-end was built on. Name a new folder in 'land_to', such as one "
            "per period, or set overwrite: true to replace them"
        )
    if there and not holds(tool, "land_to", folder, SETTINGS, config):
        # get_api always writes landing.json before its manifest, so a manifest without one is another step's.
        raise ConfigError(
            f"{tool} refuses to land answers in '{folder}': its {MANIFEST} has no {SETTINGS} beside it, so get_api "
            "did not write it; land_files may have landed files there. overwrite: true replaces only answers "
            "get_api landed. Name another folder in 'land_to'"
        )


def refuse_names_taken(tool: str, folder: str, names: Sequence[str], config: Mapping[str, Any]) -> None:
    """Refuse a landed name already in the folder that this step's own manifest does not list.

    A file the old manifest lists may be replaced only with 'overwrite'. Reads the folder; writes nothing.
    """
    own = set(_listed_before(tool, "land_to", folder, MANIFEST, config)) if config.get("overwrite") else set()
    taken = [name for name in names if name not in own and holds(tool, "land_to", folder, name, config)]
    if taken:
        raise ConfigError(
            f"{tool} refuses to land '{taken[0]}' in '{folder}': a file of that name is already there, and this "
            f"step's own record does not list it, so another step or a person put it there. Name another folder "
            f"in 'land_to', or another landed name"
        )


def what_a_real_landing_would_refuse(
    tool: str, folder: str, names: Sequence[str], config: Mapping[str, Any]
) -> str | None:
    """Why a real run would refuse to land ``names`` in the local ``folder``, or None when it would not.

    The same checks a real landing makes before it writes, made without writing: nothing is made,
    written or removed. Only for a folder on this computer; a folder in storage is never asked.
    """
    try:
        refuse_landed_folder(tool, folder, bool(config.get("overwrite")), config)
        if Path(folder).is_dir():
            refuse_names_taken(tool, folder, names, config)
    except ConfigError as refusal:
        return str(refusal)
    return None


def land(
    tool: str,
    folder: str,
    answers: Sequence[Answer],
    names: Sequence[str],
    settings: Mapping[str, Any],
    config: Mapping[str, Any],
    failures: Sequence[Failure] = (),
    *,
    record_failures: bool = False,
) -> None:
    """Write each answer as it came, then the settings, then the manifest, so a failure leaves no manifest.

    A file already in the folder is replaced only when 'overwrite' is set and this step's own manifest
    listed it, so another step's landed file, such as one from land_files, is never written over.
    Each of ``failures`` is listed in the manifest as 'failed: <request name>', with no file.

    Every entry carries the same keys, null where one does not apply, so manifests from several runs
    stack into one table. ``record_failures`` (on_error: record) gives every entry 'error', so a run
    where nothing failed has the same keys as one where something did.
    """
    remote = is_remote(folder)
    refuse_names_taken(tool, folder, names, config)
    bodies = dict(zip(names, (answer.body for answer in answers)))
    entries = {
        name: {
            **manifest_entry(
                request=answer.name,
                source=answer.source,
                method=answer.method,
                status=answer.status,
                received_at=answer.received_at,
                size=len(answer.body),
                sha256=hashlib.sha256(answer.body).hexdigest(),
                rows=answer.rows,
                page=answer.page,
            ),
            **({} if answer.total is None else {TOTAL: answer.total}),
            **dict(answer.extra),
        }
        for name, answer in zip(names, answers)
    }
    for failure in failures:
        entries[f"{FAILED}{failure.name}"] = {
            **manifest_entry(
                request=failure.name,
                source=failure.source,
                method=failure.method,
                status=failure.status,
                received_at=failure.received_at,
                size=None,
                sha256=None,
                rows=None,
                page=None,
            ),
            ERROR: failure.error,
        }
    write_landing(
        tool,
        "land_to",
        folder,
        list(names),
        lambda name, path: _write(tool, path, bodies[name], remote, config),
        # Failures come only under on_error: record; 'or failures' keeps their error should that change.
        same_keys(entries, error=record_failures or bool(failures)),
        config,
        settings=_json_bytes(settings),
    )


def same_keys(entries: Mapping[str, Mapping[str, Any]], *, error: bool) -> dict[str, dict[str, Any]]:
    """The entries with the same keys each, in the same order: null where an entry lacks one another has.

    The order is ENTRY_FIELDS, then the other keys as they first appear, then 'error' last when
    ``error`` says every entry carries it.
    """
    keys = list(ENTRY_FIELDS)
    for entry in entries.values():
        keys += [key for key in entry if key not in keys and key != ERROR]
    if error:
        keys.append(ERROR)
    return {name: {key: entry.get(key) for key in keys} for name, entry in entries.items()}


def manifest_entry(
    *,
    request: str | None,
    source: str,
    method: str | None,
    status: int | None,
    received_at: str,
    size: int | None,
    sha256: str | None,
    rows: int | None,
    page: int | None,
) -> dict[str, Any]:
    """One manifest entry, its fields in the order every landing writes them."""
    entry = {
        "request": request,
        "source": source,
        "method": method,
        "status": status,
        "received_at": received_at,
        "bytes": size,
        "sha256": sha256,
        "rows": rows,
        "page": page,
    }
    assert tuple(entry) == ENTRY_FIELDS
    return entry


def write_landing(
    tool: str,
    field: str,
    folder: str,
    names: Sequence[str],
    put: Callable[[str, str], None],
    entries: Mapping[str, Mapping[str, Any]],
    config: Mapping[str, Any],
    *,
    manifest: str = MANIFEST,
    settings: bytes | None = None,
    manifest_at: str | None = None,
) -> None:
    """Write a landing: each file, then the settings file if there is one, then the manifest last.

    ``put(name, path)`` writes the file ``name`` at ``path``. The manifest goes first, so no manifest
    ever lists a file being replaced. The folder is made here, just before the first file, with every
    folder above it when ``config`` says 'make_folders'. With 'permissions: owner_only' every folder
    it makes is its owner's alone, and so is every file written. With 'overwrite' in ``config``, a
    file the old manifest listed that this landing does not write goes too, so it does not linger.
    Shared by get_api and land_files.

    ``manifest_at`` is a path to write the manifest at instead of the folder. The folder then gets
    only the landed files, and nothing else in it is removed: the old manifest does not say which
    folder its files were landed in.
    """
    remote = is_remote(folder)
    manifest_path = joined(folder, manifest) if manifest_at is None else manifest_at
    old = _listed_before(tool, field, folder, manifest, config) if config.get("overwrite") and manifest_at is None else []
    _remove(tool, manifest_path, is_remote(manifest_path), config)
    for name in ([SETTINGS] if settings is not None else []) + [name for name in old if name not in names]:
        _remove(tool, joined(folder, name), remote, config)
    if not remote:
        made_folders(Path(folder), config, above=bool(config.get(MAKE_FOLDERS)))
    if manifest_at is not None and not is_remote(manifest_at) and config.get(MAKE_FOLDERS):
        made_folders(Path(manifest_at).parent, config)
    for name in names:
        put(name, joined(folder, name))
    if settings is not None:
        _write(tool, joined(folder, SETTINGS), settings, remote, config)
    _write(tool, manifest_path, _json_bytes(dict(entries)), is_remote(manifest_path), config, atomic=True)


def landing_settings(
    method: str,
    file_format: str,
    records_at: str | None,
    requests: Sequence[tuple[str | None, bytes | None]],
    optional: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """What 'landing.json' holds: the settings a replay must match, and each request's name and the SHA-256 of its body.

    ``optional`` holds OPTIONAL_SETTINGS; each is written only when set.
    """
    return {
        "kind": _KIND,
        "version": _VERSION,
        "method": method,
        "format": file_format,
        "records_at": records_at,
        **{name: value for name, value in (optional or {}).items() if name in OPTIONAL_SETTINGS and value is not None},
        "requests": [
            {"name": name, "body_sha256": None if body is None else hashlib.sha256(body).hexdigest()} for name, body in requests
        ],
    }


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _write(tool: str, path: str, data: bytes, remote: bool, config: Mapping[str, Any], *, atomic: bool = False) -> None:
    if remote:
        upload(tool, path, io.BytesIO(data), config)
        return
    # Opened for its owner alone when the step says 'permissions: owner_only'.
    if not atomic:
        with opened_for_writing(path, config, tool) as out:
            out.write(data)
        return
    # Written beside, then renamed into place: a reader sees the whole manifest or none.
    partial = Path(path).with_name(f".{Path(path).name}.partial")
    with opened_for_writing(str(partial), config, tool) as out:
        out.write(data)
    os.replace(partial, path)


def _remove(tool: str, path: str, remote: bool, config: Mapping[str, Any]) -> None:
    if remote:
        remove_if_there(tool, path, config)
    else:
        Path(path).unlink(missing_ok=True)


def _listed_before(tool: str, field: str, folder: str, manifest: str, config: Mapping[str, Any]) -> list[str]:
    """The files the manifest already in the folder lists, so a file no longer landed does not linger.

    A manifest that cannot be read lists nothing; only names that are plain file names are returned.
    """
    listed = read_landed_json(tool, field, folder, manifest, config)
    if not isinstance(listed, dict):
        return []
    return [name for name in listed if isinstance(name, str) and _plain_name(name) and name != manifest]


def read_landed_json(tool: str, field: str, folder: str, name: str, config: Mapping[str, Any]) -> Any:
    """The JSON in the folder's file ``name``, or None when it is not there or cannot be read as JSON."""
    path = joined(folder, name)
    try:
        data = read_bytes(tool, field, path, config) if is_remote(folder) else Path(path).read_bytes()
        return json.loads(data)
    except (OSError, ValueError, ConfigError):
        return None


def holds(tool: str, field: str, folder: str, name: str, config: Mapping[str, Any]) -> bool:
    """Whether the folder, on this computer or in storage, holds a file called ``name``."""
    path = joined(folder, name)
    if is_remote(folder):
        return stored_size(tool, field, path, config) is not None
    return Path(path).exists()


def put_file(tool: str, path: str, data: bytes, config: Mapping[str, Any]) -> None:
    """Write ``data`` at ``path``, on this computer or in storage."""
    _write(tool, path, data, is_remote(path), config)


def get_file(tool: str, field: str, path: str, config: Mapping[str, Any]) -> bytes:
    """The bytes at ``path``, on this computer or in storage."""
    return read_bytes(tool, field, path, config) if is_remote(path) else Path(path).read_bytes()


def remove_file(tool: str, path: str, config: Mapping[str, Any]) -> None:
    """Remove the file at ``path``, on this computer or in storage, if it is there."""
    _remove(tool, path, is_remote(path), config)


def _plain_name(name: str) -> bool:
    """Whether ``name`` names a file in the folder itself: no folder part, nothing hidden, nothing above."""
    return bool(name) and not any(mark in name for mark in "/\\:") and not name.startswith(".") and name not in (MANIFEST, SETTINGS)


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


def refuse_unlanded_folder(tool: str, folder: str, config: Mapping[str, Any]) -> None:
    """Refuse a replay folder with no manifest, before the step runs."""
    manifest = joined(folder, MANIFEST)
    there = stored_size(tool, "replay_from", manifest, config) is not None if is_remote(folder) else Path(manifest).is_file()
    if not there:
        raise ConfigError(
            f"{tool} cannot replay '{folder}': it holds no {MANIFEST}. Name a folder a run with 'land_to' finished "
            "landing in; a landing that failed part way leaves no manifest"
        )


def replayed(
    tool: str,
    folder: str,
    settings: Mapping[str, Any],
    requests: Sequence[tuple[str | None, bytes | None]],
    config: Mapping[str, Any],
) -> tuple[list[Landed], list[Failure]]:
    """Every landed answer in the folder, in request and page order, each checked against its SHA-256.

    Also the requests the manifest lists as failed under on_error: record, which landed nothing.
    ``settings`` are the step's own MATCHED_SETTINGS, and ``requests`` each request's name and body.
    A landing made with other settings, or for other requests, is refused: its answers are not what
    this step would have been given. So is a request the manifest gives no page for and does not
    list as failed: it would replay as no rows without saying why.
    """
    landing = _read_json(tool, folder, SETTINGS, config)
    manifest = _read_json(tool, folder, MANIFEST, config)
    where = f"'{joined(folder, SETTINGS)}'"
    if not isinstance(landing, dict) or landing.get("kind") != _KIND or landing.get("version") != _VERSION:
        raise ConfigError(f"{tool} cannot replay '{folder}': {where} is not a get_api landing it can read")
    for name in MATCHED_SETTINGS:
        if landing.get(name) != settings.get(name):
            raise ConfigError(
                f"{tool} cannot replay '{folder}': its answers were landed with {name} {landing.get(name)!r}, and this "
                f"step has {name} {settings.get(name)!r}. Replay with the settings the answers were landed with"
            )
    landed_requests = landing.get("requests")
    if not isinstance(landed_requests, list) or not all(isinstance(entry, dict) for entry in landed_requests):
        raise ConfigError(f"{tool} cannot replay '{folder}': {where} holds no list of requests")
    _match_requests(tool, folder, landed_requests, requests)
    if not isinstance(manifest, dict):
        raise ConfigError(f"{tool} cannot replay '{folder}': its {MANIFEST} is not an object of landed files")
    index = {entry.get("name"): number for number, entry in enumerate(landed_requests)}
    pages: dict[int, list[tuple[int, str, Mapping[str, Any]]]] = {number: [] for number in range(len(landed_requests))}
    failed: dict[int, Failure] = {}
    for file, entry in manifest.items():
        if isinstance(file, str) and file.startswith(FAILED):
            failure = _failed_entry(tool, folder, file, entry, index)
            failed[failure.request] = failure
            continue
        _check_entry(tool, folder, file, entry)
        if entry["request"] not in index:
            raise ConfigError(
                f"{tool} cannot replay '{folder}': {MANIFEST} lists '{file}' for request {entry['request']!r}, which "
                f"{SETTINGS} does not name"
            )
        pages[index[entry["request"]]].append((entry["page"], file, entry))
    found: list[Landed] = []
    for number, listed in pages.items():
        listed.sort(key=lambda item: item[0])
        named = landed_requests[number].get("name")
        if number in failed and listed:
            raise ConfigError(
                f"{tool} cannot replay '{folder}': {MANIFEST} lists request {named!r} as failed and also lists pages "
                "for it; a failed request landed nothing"
            )
        if number not in failed and not listed:
            raise ConfigError(
                f"{tool} cannot replay '{folder}': {MANIFEST} lists no page for "
                f"{'the one request' if named is None else f'request {named!r}'}, and does not list it as failed"
            )
        if [page for page, _, _ in listed] != list(range(1, len(listed) + 1)):
            shown = landed_requests[number].get("name")
            raise ConfigError(
                f"{tool} cannot replay '{folder}': {MANIFEST} does not list pages 1, 2, 3 ... for request "
                f"{shown if shown is not None else 'the one request'!r}; it lists pages "
                f"{', '.join(str(page) for page, _, _ in listed) or 'none'}"
            )
        for page, file, entry in listed:
            body = _read_file(tool, folder, file, config)
            digest = hashlib.sha256(body).hexdigest()
            if digest != entry["sha256"] or len(body) != entry["bytes"]:
                raise ConfigError(
                    f"{tool} refuses to replay '{file}' in '{folder}': it has changed since it was landed. Its SHA-256 "
                    f"is {digest} and its size {len(body)} bytes; the manifest says {entry['sha256']} and "
                    f"{entry['bytes']} bytes"
                )
            found.append(Landed(file, number, page, body, entry["rows"], entry.get(TOTAL)))
    return found, [failed[number] for number in sorted(failed)]


def _failed_entry(tool: str, folder: str, file: str, entry: Any, index: Mapping[Any, int]) -> Failure:
    """A manifest entry for a failed request, checked: a request landing.json names, a status, and the error."""
    if not isinstance(entry, dict):
        raise ConfigError(f"{tool} cannot replay '{folder}': {MANIFEST} entry '{file}' is not an object")
    name = entry.get("request")
    if not isinstance(name, str) or file != f"{FAILED}{name}" or name not in index:
        raise ConfigError(
            f"{tool} cannot replay '{folder}': {MANIFEST} entry '{file}' names request {name!r}, which {SETTINGS} does "
            "not name under that entry"
        )
    status = entry.get("status")
    if status is not None and (isinstance(status, bool) or not isinstance(status, int)):
        raise ConfigError(f"{tool} cannot replay '{folder}': {MANIFEST} entry '{file}' holds {status!r} as status")
    for field in ("source", ERROR):
        if not isinstance(entry.get(field), str):
            raise ConfigError(f"{tool} cannot replay '{folder}': {MANIFEST} entry '{file}' holds no {field} as text")
    return Failure(
        index[name], name, str(entry.get("method")), entry["source"], status, str(entry.get("received_at")), entry[ERROR]
    )


def _match_requests(
    tool: str, folder: str, landed: Sequence[Mapping[str, Any]], requests: Sequence[tuple[str | None, bytes | None]]
) -> None:
    """Refuse a landing made for other requests: a different count, name or body, in order."""
    if len(landed) != len(requests):
        raise ConfigError(
            f"{tool} cannot replay '{folder}': it holds answers to {len(landed)} request(s), and this step makes "
            f"{len(requests)}. Replay with the plan the answers were landed with"
        )
    for number, (entry, (name, body)) in enumerate(zip(landed, requests), start=1):
        if entry.get("name") != name:
            raise ConfigError(
                f"{tool} cannot replay '{folder}': request {number} was landed as {entry.get('name')!r}, and this "
                f"step names it {name!r}. Replay with the plan the answers were landed with"
            )
        digest = None if body is None else hashlib.sha256(body).hexdigest()
        if entry.get("body_sha256") != digest:
            label = f"request {name!r}" if name is not None else "the request"
            raise ConfigError(
                f"{tool} cannot replay '{folder}': {label} was landed with another body than this step sends, so its "
                "answers are to another query. Replay with the body the answers were landed with"
            )


def _check_entry(tool: str, folder: str, file: str, entry: Any) -> None:
    """Refuse a manifest entry missing a field, holding the wrong kind of value, or naming a file elsewhere."""
    if not _plain_name(file):
        raise ConfigError(
            f"{tool} cannot replay '{folder}': {MANIFEST} lists {file!r}, which is not a plain file name in the folder"
        )
    if not isinstance(entry, dict):
        raise ConfigError(f"{tool} cannot replay '{folder}': {MANIFEST} entry '{file}' is not an object")
    missing = [name for name in ENTRY_FIELDS if name not in entry]
    if missing:
        raise ConfigError(f"{tool} cannot replay '{folder}': {MANIFEST} entry '{file}' has no {', '.join(missing)}")
    for name in ("bytes", "rows", "page"):
        value = entry[name]
        if isinstance(value, bool) or not isinstance(value, int) or value < (1 if name == "page" else 0):
            raise ConfigError(
                f"{tool} cannot replay '{folder}': {MANIFEST} entry '{file}' holds {value!r} as {name}, not a count"
            )
    total = entry.get(TOTAL)
    if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0):
        raise ConfigError(
            f"{tool} cannot replay '{folder}': {MANIFEST} entry '{file}' holds {total!r} as {TOTAL}, not a count"
        )
    if not isinstance(entry["sha256"], str):
        raise ConfigError(f"{tool} cannot replay '{folder}': {MANIFEST} entry '{file}' holds no SHA-256 as text")


def _read_json(tool: str, folder: str, name: str, config: Mapping[str, Any]) -> Any:
    data = _read_file(tool, folder, name, config)
    try:
        return json.loads(data)
    except ValueError as error:
        raise ConfigError(f"{tool} cannot replay '{folder}': its {name} is not valid JSON ({error})") from None


def _read_file(tool: str, folder: str, name: str, config: Mapping[str, Any]) -> bytes:
    path = joined(folder, name)
    if is_remote(folder):
        return read_bytes(tool, "replay_from", path, config)
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        listed = "" if name in (MANIFEST, SETTINGS) else f", which its {MANIFEST} lists"
        raise ConfigError(f"{tool} cannot replay '{folder}': it holds no '{name}'{listed}") from None

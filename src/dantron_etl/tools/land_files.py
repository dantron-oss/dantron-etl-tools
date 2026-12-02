"""LandFiles: copy files byte for byte into a landing folder, with the manifest get_api's landing writes.

get_api's 'land_to' keeps a web API's answers as they came. land_files keeps the other files a run
uses, such as a spreadsheet someone sent, in the same kind of folder, so everything a run used is
landed one way and read back one way: read_json with key_column: file reads either manifest.
With 'manifest_to' the manifest is written at that path instead, so the folder gets only the files.

Every check comes before anything is copied. Each file is read twice and copied only when both reads
agree, and each copy is read back and compared with what was read. The manifest is written last, so
a run that fails part way leaves none. A folder holds one manifest per writer, and two are never merged.

Why: docs/design/tools.md#land_files
"""

import datetime as dt
import hashlib
import json
import os
import posixpath
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import polars as pl

from ..authoring import (
    REGISTRY,
    SCRATCH_TOKEN,
    ConfigError,
    ConfigField,
    DataError,
    Ports,
    ToolHelp,
    WorkedExample,
    scratch_path,
)
from ._api_landing import (
    ENTRY_FIELDS,
    MANIFEST,
    SETTINGS,
    Answer,
    check_folder_setting,
    get_file,
    holds,
    joined,
    land,
    landing_settings,
    manifest_entry,
    put_file,
    read_landed_json,
    remove_file,
    write_landing,
)
from ._archives import MARK, in_archive
from ._file_access import OWNER_ONLY_NOTE, PERMISSIONS, permissions_field, refuse_owner_only_on_windows
from ._files import MAKE_FOLDERS, make_folders_field, refuse_a_file_in_the_way
from ._per_value import name_key, refuse_unsafe_file_names
from ._s3 import S3_ENCRYPTION, S3_KMS_KEY_ID
from ._storage import (
    STORAGE_WRITE_NOTES,
    check_addresses,
    is_remote,
    read_bytes,
    storage_field_help,
    storage_settings,
    stored_size,
)

_TOOL: Final[str] = "land_files"
_PORT: Final[str] = "files"
_RECEIPT: Final[dict[str, pl.DataType]] = {"name": pl.String(), "source": pl.String(), "bytes": pl.Int64(), "sha256": pl.String()}
#: How much of a file on this computer is hashed at a time.
_CHUNK: Final[int] = 1 << 20


@dataclass(frozen=True)
class _File:
    """One file to land: the name it lands under, where it comes from, and the name the port gave, if any."""

    name: str
    source: str
    request: str | None


class LandFiles:
    """Copy each file the 'files' port lists into 'folder', byte for byte, then write the manifest."""

    name = "land_files"
    description = "Copy files byte for byte into a landing folder, with a manifest of each file's size and checksum."
    category = "output"
    input_ports = (_PORT,)
    output_ports = ("landed",)

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "folder": ConfigField(
                type="string",
                description="The folder to land the files in, such as 'landed/2026-01/files'. It is made if its "
                "parent exists. On this computer or an 's3://' address.",
                required=True,
                non_empty=True,
                file_path=True,
            ),
            "manifest": ConfigField(
                type="string",
                description="The name of the manifest file listing the landed files. Give another name, such as "
                "'files.json', to land beside answers a get_api step landed in the same folder.",
                default=MANIFEST,
                non_empty=True,
            ),
            "manifest_to": ConfigField(
                type="string",
                description="A path to write the manifest at instead of in 'folder', such as "
                "'records/landed_2026-01.json'. The folder then gets only the landed files. Left out, the "
                "manifest goes in 'folder'.",
                non_empty=True,
                file_path=True,
            ),
            "overwrite": ConfigField(
                type="boolean",
                description="Set true to replace a file already at a landed name, and the manifest this step "
                "wrote before. Left out, either stops the run.",
                default=False,
            ),
            "allow_empty": ConfigField(
                type="boolean",
                description="Set true to land nothing when 'files' lists no file. Left out, that stops the run.",
                default=False,
            ),
            MAKE_FOLDERS: make_folders_field("folder"),
            PERMISSIONS: permissions_field("the landed files and the manifest"),
            **storage_settings(writes=True),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use land_files to keep the files a run uses, such as a spreadsheet someone sent, in a "
                "landing folder: each one copied byte for byte, with a manifest listing its size and "
                "SHA-256 checksum. It makes the same kind of folder get_api's 'land_to' makes, so everything "
                "a run used is landed one way, and read_json with key_column: file reads either manifest "
                "as a table. The 'files' port lists the files, one row each: its 'path', as list_files "
                "gives it, and optionally a 'name' to land it under. Left out, a file keeps its own name. "
                "`landed` lists each file landed: its name, its source, its size in bytes and its checksum."
            ),
            examples=(_landing_example(), _beside_answers_example(), _manifest_elsewhere_example()),
            notes=(
                "Every check comes before anything is copied: each source is there and is a file; each name "
                "is a safe file name, with no folder in it; no two rows land on one name, capitals ignored; "
                "and no file is already at a landed name unless overwrite: true.",
                "The manifest lists each landed file under its name, with the fields get_api's landing "
                "uses. For a landed file, 'request' is the name the 'name' column gave, or null when the "
                "file kept its own name. 'source' is the path the 'files' port gave. 'method', 'status', "
                "'rows' and 'page' are null, because no web API was asked. 'received_at' is when the file "
                "was copied, in UTC. 'bytes' and 'sha256' are the file's size and checksum.",
                "Each file is read twice before anything is copied, and the run stops if the two reads "
                "differ: the file was changing, perhaps still being saved. Each copy is then read back and "
                "its SHA-256 compared with what was read. A copy that does not match stops the run, and the "
                "files this run copied are removed.",
                "The manifest is written last, once every file is copied and checked, so a run that fails "
                "part way leaves no manifest.",
                "One manifest per writer. land_files refuses a folder whose manifest it did not write, such "
                "as one a get_api step landed answers in, even with overwrite: true. To land files beside "
                "such answers, give the step its own manifest, such as manifest: files.json. A name the "
                "other manifest lists is then refused, so neither step replaces the other's files. A folder "
                "holding get_api's landing.json is refused unless 'manifest' names another file. Two "
                "manifests are never merged into one.",
                "A folder already holding this step's manifest is refused unless overwrite: true. "
                "overwrite: true replaces the manifest and any file at a landed name, and removes a file "
                "the old manifest listed that this run does not land, so it does not linger.",
                "manifest_to writes the manifest at another path, with the same content, so the folder gets "
                "only the landed files: one report put into a delivery folder, with nothing else added. The "
                "manifest is never left out: it is the record of what was copied. A file already in the "
                "folder is left as it is, and a landed name already there is refused unless overwrite: true. "
                "Refused before anything is copied: a manifest_to inside 'folder'; one in a zip archive; one "
                "given with 'manifest'; and one whose folder is missing, unless make_folders: true. A file "
                "already at manifest_to is refused unless overwrite: true, and refused even then when "
                "land_files did not write it. With manifest_to, overwrite never removes a file from the "
                "folder that this run does not land, because the old manifest does not say which folder its "
                "files went to.",
                "An empty 'files' port stops the run unless allow_empty: true, because an empty landing "
                "looks like a quiet month even when a step upstream failed. With it, the manifest lists "
                "nothing.",
                "A preview never lands: land_files is an output step, so a preview holds it back.",
                "The folder is made when the folder it goes in exists. With make_folders: true, every missing "
                "folder above it is made too, after every check has passed, just before the first file is copied.",
                OWNER_ONLY_NOTE,
                "With permissions: owner_only every folder land_files makes is the owner's alone too, the ones "
                "make_folders makes above it included. A folder already there keeps its permissions; the "
                "landed files and the manifest are the owner's alone either way. It is refused with an "
                "'s3://' folder or manifest_to, where the bucket's policy decides.",
                "A source may be an 's3://' address, as list_files gives one, and the folder may be one too.",
                *STORAGE_WRITE_NOTES,
            ),
            field_help={
                "folder": "For example 'landed/${rules.period}/files', one folder per period.",
                "manifest": "For example 'files.json', when a get_api step lands its answers in the same folder.",
                "manifest_to": "For example 'records/delivery_${rules.period}.json', to put a report into a "
                "delivery folder and keep the record of what was copied beside the flow.",
                "overwrite": "Set true while trying a flow out, or a second run is refused for the manifest the "
                "first one wrote.",
                "allow_empty": "Set true where no file is a normal outcome, such as an inbox with nothing new.",
                MAKE_FOLDERS: "Set it when the folder above 'folder' may be missing, such as 'landed/2026-01/' on "
                "a period's first run.",
                **storage_field_help(writes=True),
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse a manifest name that cannot be one, a folder in storage that cannot be served, and unused S3 settings."""
        refuse_owner_only_on_windows(_TOOL, config)
        folder, manifest, manifest_to = config["folder"], config["manifest"], config.get("manifest_to")
        _check_manifest_name("manifest", manifest)
        check_folder_setting(_TOOL, "folder", folder)
        if manifest_to is not None:
            _check_manifest_to(folder, manifest, manifest_to)
        for field in (S3_ENCRYPTION, S3_KMS_KEY_ID):
            if config.get(field) is not None and not (is_remote(folder) or is_remote(manifest_to)):
                raise ConfigError(
                    f"{_TOOL} was given {field!r}, which says how S3 stores a landed file, but 'folder' is not an "
                    "'s3://' address, so it would do nothing. Leave it out"
                )
        # A source on the port may be an address, so a sign-in setting is not refused as unused there.
        fields = ("folder",) if manifest_to is None else ("folder", "manifest_to")
        check_addresses(_TOOL, {**config, "folder": joined(folder, manifest)}, fields, written=fields, any_address=True)

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Check every file, every name and the folder before anything is copied."""
        _planned(inputs[_PORT], config)

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        files = _planned(inputs[_PORT], config)
        folder = config["folder"]
        contents = {file.name: _read_source(file.source, config) for file in files}
        digests = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
        for file in files:
            if _digest_source(file.source, config) != digests[file.name]:
                raise ConfigError(
                    f"{_TOOL} refuses to land '{file.source}': it changed while it was being landed. Read twice, it "
                    "gave different bytes, so it may still be being saved. Nothing was copied. Run again once the "
                    "file is saved"
                )
        entries = {
            file.name: manifest_entry(
                request=file.request,
                source=file.source,
                method=None,
                status=None,
                received_at="",
                size=len(contents[file.name]),
                sha256=digests[file.name],
                rows=None,
                page=None,
            )
            for file in files
        }
        copied: list[str] = []

        def put(name: str, path: str) -> None:
            put_file(_TOOL, path, contents[name], config)
            copied.append(path)
            entries[name]["received_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            back = hashlib.sha256(get_file(_TOOL, "folder", path, config)).hexdigest()
            if back != digests[name]:
                raise ConfigError(
                    f"{_TOOL} copied '{entries[name]['source']}' to '{path}', but the copy does not match what was "
                    f"read: its SHA-256 is {back}, and the file read was {digests[name]}. The files this run copied "
                    "were removed and no manifest was written"
                )

        try:
            write_landing(
                _TOOL,
                "folder",
                folder,
                [file.name for file in files],
                put,
                entries,
                config,
                manifest=config["manifest"],
                manifest_at=config.get("manifest_to"),
            )
        except BaseException:
            for path in copied:
                try:
                    remove_file(_TOOL, path, config)
                except Exception:  # noqa: BLE001 - the first failure is the one to report
                    pass
            raise
        receipt = [(file.name, file.source, len(contents[file.name]), digests[file.name]) for file in files]
        return Ports({"landed": pl.DataFrame(receipt, schema=_RECEIPT, orient="row")})


# ---------------------------------------------------------------------------
# Checks, all before anything is copied
# ---------------------------------------------------------------------------


def _check_manifest_name(field: str, manifest: str) -> None:
    """Refuse a manifest name that is not a safe file name ending in '.json', or is get_api's settings file."""
    try:
        refuse_unsafe_file_names(_TOOL, pl.DataFrame({field: [manifest]}), field)
    except DataError as error:
        raise ConfigError(str(error)) from None
    if not manifest.lower().endswith(".json"):
        raise ConfigError(
            f"{_TOOL} config field {field!r} is {manifest!r}, which does not end in '.json'; the manifest is JSON, "
            "read with read_json"
        )
    if manifest.casefold() == SETTINGS:
        raise ConfigError(
            f"{_TOOL} config field {field!r} is {manifest!r}, the name get_api keeps for a landing's settings; "
            "choose another, such as 'files.json'"
        )


def _check_manifest_to(folder: str, manifest: str, manifest_to: str) -> None:
    """Refuse a manifest_to given with 'manifest', inside an archive, with a name no manifest can have, or inside 'folder'."""
    if manifest != MANIFEST:
        raise ConfigError(
            f"{_TOOL} was given 'manifest' ({manifest!r}) and 'manifest_to' ('{manifest_to}'). 'manifest' names the "
            "manifest in the folder; 'manifest_to' puts it somewhere else. Give one of them"
        )
    if in_archive(manifest_to):
        raise ConfigError(
            f"{_TOOL} config field 'manifest_to' is '{manifest_to}', which holds {MARK!r}, so it names a file inside a "
            "zip archive. The manifest is written on this computer or in storage, never inside an archive"
        )
    if _inside(manifest_to, folder):
        raise ConfigError(
            f"{_TOOL} config field 'manifest_to' is '{manifest_to}', which is inside the landing folder '{folder}'. "
            "manifest_to keeps the manifest out of the folder; to keep it in the folder, leave manifest_to out"
        )
    _check_manifest_name("manifest_to", _own_name(manifest_to))


def _inside(path: str, folder: str) -> bool:
    """Whether ``path`` is ``folder`` or inside it, as written or once links are followed, capitals ignored."""
    if is_remote(path) or is_remote(folder):
        return is_remote(path) and is_remote(folder) and path.casefold().startswith(folder.rstrip("/").casefold() + "/")
    pairs = ((os.path.abspath(path), os.path.abspath(folder)), (str(Path(path).resolve()), str(Path(folder).resolve())))
    return any(Path(one.casefold()).is_relative_to(Path(other.casefold())) for one, other in pairs)


def _check_manifest_target(config: Mapping[str, Any]) -> None:
    """Refuse a manifest_to whose folder is missing, that is a folder, or that holds a manifest it may not replace."""
    manifest_to, overwrite = config["manifest_to"], config["overwrite"]
    if is_remote(manifest_to):
        there = stored_size(_TOOL, "manifest_to", manifest_to, config) is not None
    else:
        place = Path(manifest_to)
        if place.is_dir():
            raise ConfigError(f"{_TOOL} cannot write its manifest at '{manifest_to}': it is a folder, not a file")
        if not place.parent.is_dir():
            if not config.get(MAKE_FOLDERS):
                raise ConfigError(
                    f"{_TOOL} cannot write its manifest at '{manifest_to}': the folder '{place.parent}' does not "
                    f"exist. Create it first, or change config field 'manifest_to', or add '{MAKE_FOLDERS}: true' to "
                    "make it"
                )
            refuse_a_file_in_the_way(_TOOL, "manifest_to", manifest_to, place.parent)
        there = place.exists() or place.is_symlink()
    if not there:
        return
    try:
        listed = json.loads(get_file(_TOOL, "manifest_to", manifest_to, config))
    except (OSError, ValueError):
        listed = None
    if not _written_here(listed):
        raise ConfigError(
            f"{_TOOL} refuses to write its manifest at '{manifest_to}': the file already there was not written by "
            "land_files, so it is another step's record or someone's file. overwrite: true does not change this. "
            "Change config field 'manifest_to'"
        )
    if not overwrite:
        raise ConfigError(
            f"{_TOOL} refuses to write its manifest at '{manifest_to}': a manifest is already there, the record of "
            "files landed before, perhaps the ones a month-end was built on. Name a new path, such as one per "
            "period, or set overwrite: true to replace it"
        )


def _planned(files: pl.DataFrame, config: Mapping[str, Any]) -> list[_File]:
    """Each file to land, every check made: the port's columns, the names, the sources and the folder."""
    if "path" not in files.columns:
        raise ConfigError(
            f"{_TOOL} needs a column 'path' on port {_PORT!r}, naming each file to land, as list_files gives it; "
            f"the columns on {_PORT!r} are: {', '.join(files.columns) or 'none'}"
        )
    for column in ("path", "name"):
        if column in files.columns and files.schema[column] != pl.String:
            raise ConfigError(
                f"{_TOOL} needs column {column!r} on port {_PORT!r} to hold text; it holds {files.schema[column]}"
            )
    if files.height == 0 and not config["allow_empty"]:
        raise DataError(
            f"{_TOOL} was given no file to land, and an empty landing looks like a quiet month even when a step "
            "upstream failed; set allow_empty: true if that is normal",
            offending=None,
            total=0,
        )
    blank = files.filter(pl.col("path").is_null() | (pl.col("path").str.strip_chars() == ""))
    if blank.height:
        raise DataError(
            f"{_TOOL} was given a row with no 'path' on port {_PORT!r}; every row names a file to land",
            offending=blank,
            total=files.height,
        )
    sources: list[str] = files["path"].to_list()
    given: list[str | None] = files["name"].to_list() if "name" in files.columns else [None] * files.height
    names = [name if "name" in files.columns else _own_name(source) for source, name in zip(sources, given)]
    named = pl.DataFrame({"name": names, "path": sources}, schema={"name": pl.String, "path": pl.String})
    _refuse_shared_names(named)
    refuse_unsafe_file_names(_TOOL, named, "name")
    reserved = {MANIFEST, SETTINGS, config["manifest"].casefold()}
    taken = named.filter(pl.col("name").str.to_lowercase().is_in(sorted(reserved)))
    if taken.height:
        raise DataError(
            f"{_TOOL} cannot land a file as {taken['name'][0]!r}: that name is kept for a landing's manifest or "
            "settings. Give the file another 'name'",
            offending=taken,
            total=files.height,
        )
    for source in sources:
        _refuse_missing(source, named, config)
    planned = [
        _File(name, source, request if "name" in files.columns else None) for name, source, request in zip(names, sources, given)
    ]
    if config.get("manifest_to") is not None:
        _check_manifest_target(config)
    _check_folder([file.name for file in planned], named, config)
    return planned


def _own_name(source: str) -> str:
    """The file name at the end of a path, here or in storage."""
    return posixpath.basename(source) if is_remote(source) else Path(source).name


def _refuse_shared_names(named: pl.DataFrame) -> None:
    """Refuse two rows that land on one name, capitals and accent forms ignored, naming both sources."""
    seen: dict[str, tuple[str, str]] = {}
    for name, source in named.iter_rows():
        if name is None or not name.strip():
            continue
        key = name_key(name)
        if key in seen:
            first_name, first_source = seen[key]
            same = "" if first_name == name else f" and {name!r}, which differ only in capitals,"
            raise DataError(
                f"{_TOOL} would land two files on one name: '{first_source}' as {first_name!r}{same} and '{source}'. "
                "Give one of them another 'name'",
                offending=named.filter(pl.col("name").map_elements(name_key, return_dtype=pl.String) == key),
                total=named.height,
            )
        seen[key] = (name, source)


def _refuse_missing(source: str, named: pl.DataFrame, config: Mapping[str, Any]) -> None:
    """Refuse a source that is not there, or is a folder."""
    if is_remote(source):
        there = stored_size(_TOOL, "path", source, config) is not None
        reason = "there is no file at that address"
    else:
        there = Path(source).is_file()
        reason = "it is a folder, not a file" if Path(source).is_dir() else "there is no file there"
    if not there:
        raise DataError(
            f"{_TOOL} cannot land '{source}': {reason}. Was the file saved there, and is the path on port "
            f"{_PORT!r} right? Nothing was copied",
            offending=named.filter(pl.col("path") == source),
            total=named.height,
        )


def _check_folder(names: Sequence[str], named: pl.DataFrame, config: Mapping[str, Any]) -> None:
    """Refuse a folder that cannot be made, holds another writer's manifest, or holds a file at a landed name."""
    folder, manifest, overwrite = config["folder"], config["manifest"], config["overwrite"]
    elsewhere = config.get("manifest_to") is not None
    if not is_remote(folder):
        place = Path(folder)
        if place.exists() and not place.is_dir():
            raise ConfigError(f"{_TOOL} cannot land files in '{folder}': it is a file, not a folder")
        if not place.exists():
            if config.get(MAKE_FOLDERS):
                refuse_a_file_in_the_way(_TOOL, "folder", folder, place.parent)
            elif not place.parent.is_dir():
                raise ConfigError(
                    f"{_TOOL} cannot land files in '{folder}': the folder '{place.parent}' it goes in does not "
                    f"exist. Create it first, or change config field 'folder', or add '{MAKE_FOLDERS}: true' to make it"
                )
            return
    if not elsewhere and manifest.casefold() == MANIFEST and holds(_TOOL, "folder", folder, SETTINGS, config):
        raise ConfigError(
            f"{_TOOL} refuses to land files in '{folder}': it holds {SETTINGS}, so a get_api step lands answers "
            f"there, and {MANIFEST} is that step's manifest. Give this step its own, such as manifest: files.json"
        )
    if not elsewhere and holds(_TOOL, "folder", folder, manifest, config):
        if not _written_here(read_landed_json(_TOOL, "folder", folder, manifest, config)):
            raise ConfigError(
                f"{_TOOL} refuses to land files in '{folder}': its {manifest} was not written by land_files, so "
                "another step keeps its record there, and two manifests are never merged. overwrite: true does not "
                "change this. Give this step its own manifest, such as manifest: files.json, or another folder"
            )
        if not overwrite:
            raise ConfigError(
                f"{_TOOL} refuses to land files in '{folder}': it already holds {manifest}, the record of files "
                "landed before, perhaps the ones a month-end was built on. Name a new folder, such as one per "
                "period, or set overwrite: true to replace them"
            )
    # A manifest.json this step does not write is another landing's: a name it lists is never landed over.
    if (elsewhere or manifest.casefold() != MANIFEST) and holds(_TOOL, "folder", folder, MANIFEST, config):
        listed = read_landed_json(_TOOL, "folder", folder, MANIFEST, config)
        if not isinstance(listed, dict):
            raise ConfigError(
                f"{_TOOL} cannot land files in '{folder}': it holds a {MANIFEST} that cannot be read as a list of "
                "landed files, so the names it keeps cannot be told. Land in another folder"
            )
        kept = {name_key(name) for name in listed if isinstance(name, str)}
        clash = named.filter(pl.col("name").map_elements(name_key, return_dtype=pl.String).is_in(sorted(kept)))
        if clash.height:
            raise DataError(
                f"{_TOOL} cannot land a file as {clash['name'][0]!r} in '{folder}': the {MANIFEST} already there, "
                "another step's landing, lists that name, and overwrite: true never replaces another step's file. "
                "Give the file another 'name'",
                offending=clash,
                total=named.height,
            )
    if not overwrite:
        there = [name for name in names if holds(_TOOL, "folder", folder, name, config)]
        if there:
            raise DataError(
                f"{_TOOL} refuses to replace '{joined(folder, there[0])}', a file already in the folder. Set "
                "overwrite: true to replace it, or land in a new folder",
                offending=named.filter(pl.col("name").is_in(there)),
                total=named.height,
            )


def _written_here(listed: Any) -> bool:
    """Whether a manifest is one land_files wrote: every entry has get_api's fields, with no method and no status.

    get_api always records the method it used and the status it was given, so its entries never look so.
    """
    return isinstance(listed, dict) and all(
        isinstance(entry, dict) and set(entry) == set(ENTRY_FIELDS) and entry["method"] is None and entry["status"] is None
        for entry in listed.values()
    )


# ---------------------------------------------------------------------------
# Reading a source
# ---------------------------------------------------------------------------


def _read_source(source: str, config: Mapping[str, Any]) -> bytes:
    """Every byte of the file at ``source``, here or in storage."""
    return read_bytes(_TOOL, "path", source, config) if is_remote(source) else Path(source).read_bytes()


def _digest_source(source: str, config: Mapping[str, Any]) -> str:
    """The SHA-256 of the file at ``source``, read again from the start."""
    if is_remote(source):
        return hashlib.sha256(read_bytes(_TOOL, "path", source, config)).hexdigest()
    digest = hashlib.sha256()
    with Path(source).open("rb") as opened:
        while chunk := opened.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Worked examples
# ---------------------------------------------------------------------------

_RATES: Final[bytes] = b"region,rate\nNorth,1.25\nSouth,1.30\n"
_NOTES: Final[bytes] = b"Rates agreed with Partner A for 2026-01.\n"
_INBOX: Final[str] = f"{SCRATCH_TOKEN}/inbox"
_LANDED: Final[str] = f"{SCRATCH_TOKEN}/landed"


@contextmanager
def _inbox() -> Iterator[None]:
    """The files someone sent, in the example's scratch folder, and the folder the landings go in."""
    scratch_path(_INBOX).mkdir()
    scratch_path(f"{_INBOX}/rates_2026-01.csv").write_bytes(_RATES)
    scratch_path(f"{_INBOX}/notes.txt").write_bytes(_NOTES)
    scratch_path(_LANDED).mkdir()
    yield


@contextmanager
def _inbox_and_answers() -> Iterator[None]:
    """The inbox, and a folder a get_api step has already landed one answer in."""
    with _inbox():
        answer = Answer(
            request=0,
            name=None,
            page=1,
            method="GET",
            source="https://api.example.com/rates",
            status=200,
            received_at="2026-02-01T06:00:00Z",
            body=b'{"data": []}',
            rows=0,
        )
        settings = landing_settings("GET", "json", "data", [(None, None)])
        land("get_api", str(scratch_path(f"{_LANDED}/2026-01")), [answer], ["page-0001.json"], settings, {})
        yield


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _landing_example() -> WorkedExample:
    files = pl.DataFrame({"path": [f"{_INBOX}/rates_2026-01.csv", f"{_INBOX}/notes.txt"]})
    landed = pl.DataFrame(
        [
            ("rates_2026-01.csv", f"{_INBOX}/rates_2026-01.csv", len(_RATES), _sha(_RATES)),
            ("notes.txt", f"{_INBOX}/notes.txt", len(_NOTES), _sha(_NOTES)),
        ],
        schema=_RECEIPT,
        orient="row",
    )
    return WorkedExample(
        scenario="land the files a month-end uses, each under its own name",
        configuration={"folder": f"{_LANDED}/2026-01"},
        explanation="Both files are copied byte for byte into the folder, which is made, and manifest.json lists "
        "them with their sizes and SHA-256 checksums. Each keeps its own name, so 'request' is null in the "
        "manifest. 'landed' lists what was landed.",
        inputs=Ports({_PORT: files}),
        outputs=Ports({"landed": landed}),
        check_row_order=True,
        setup=_inbox,
    )


def _beside_answers_example() -> WorkedExample:
    files = pl.DataFrame({"path": [f"{_INBOX}/rates_2026-01.csv"], "name": ["partner_a_rates.csv"]})
    landed = pl.DataFrame(
        [("partner_a_rates.csv", f"{_INBOX}/rates_2026-01.csv", len(_RATES), _sha(_RATES))],
        schema=_RECEIPT,
        orient="row",
    )
    return WorkedExample(
        scenario="land a file under a new name beside answers a get_api step landed",
        configuration={"folder": f"{_LANDED}/2026-01", "manifest": "files.json"},
        explanation="A get_api step has landed its answer in the folder, with its own manifest.json. This step "
        "keeps its record in files.json, so neither manifest is touched by the other. The file lands as "
        "'partner_a_rates.csv', the name the 'name' column gives.",
        inputs=Ports({_PORT: files}),
        outputs=Ports({"landed": landed}),
        check_row_order=True,
        setup=_inbox_and_answers,
    )


@contextmanager
def _inbox_and_delivery() -> Iterator[None]:
    """The inbox, and a delivery folder that already holds a file someone put there."""
    with _inbox():
        scratch_path(_DELIVERY).mkdir()
        scratch_path(f"{_DELIVERY}/readme.txt").write_bytes(b"Reports for Partner A.\n")
        yield


_DELIVERY: Final[str] = f"{SCRATCH_TOKEN}/delivery"


def _manifest_elsewhere_example() -> WorkedExample:
    files = pl.DataFrame({"path": [f"{_INBOX}/rates_2026-01.csv"]})
    landed = pl.DataFrame(
        [("rates_2026-01.csv", f"{_INBOX}/rates_2026-01.csv", len(_RATES), _sha(_RATES))],
        schema=_RECEIPT,
        orient="row",
    )
    return WorkedExample(
        scenario="put one file into a delivery folder that already holds others, adding nothing else",
        configuration={"folder": _DELIVERY, "manifest_to": f"{_LANDED}/delivery_2026-01.json"},
        explanation="The file is copied into the delivery folder, next to the readme.txt already there, which is "
        "left as it is. The manifest goes to manifest_to, in the landed folder, with the same content it would "
        "have in the delivery folder. The delivery folder gets the one file and nothing else.",
        inputs=Ports({_PORT: files}),
        outputs=Ports({"landed": landed}),
        check_row_order=True,
        setup=_inbox_and_delivery,
    )


REGISTRY.register(LandFiles())

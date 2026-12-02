"""PackageFiles: put the files a run wrote into one deliverable folder, checked, with a README and a zip.

The `files` port lists the files, usually the `written` receipts of the steps that wrote them, so
this step runs after them. Every file is checked before anything is copied: it is there, it is not
damaged, its name holds the text it must, and no two land on one name. A bundle already there is
never deleted or overwritten: it stops the run, or the new one takes the next '_vN', or with
move_aside it is moved into a '_replaced_<time>' folder beside it. The folder is built beside its
place and moved there in one step, so a refusal or a failure leaves no half-built bundle.

Why: docs/design/tools.md#package_files
"""

import hashlib
import os
import re
import shutil
import tempfile
import zipfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final

import polars as pl

from ..authoring import (
    REGISTRY,
    SCRATCH_TOKEN,
    ConfigError,
    ConfigField,
    DataError,
    ExecutionError,
    Ports,
    ToolHelp,
    WorkedExample,
    require_columns,
    scratch_path,
)
from ._archives import check_archive_settings
from ._file_access import made_folders
from ._per_value import refuse_unsafe_file_names
from ._receipts import REMOVED, SKIPPED, WRITTEN
from ._storage import is_remote

_ON_EXISTING: Final[tuple[str, ...]] = ("refuse", "new_version", "move_aside")
#: The folder a bundle already there is moved into with on_existing: move_aside, beside it.
_REPLACED: Final[str] = "_replaced_"
_PERMISSIONS: Final[tuple[str, ...]] = ("owner_only",)
README: Final[str] = "README.txt"
#: Every part of a zip carries this time, the earliest a zip can record, so the same files give the same zip.
_FIXED_TIME: Final[tuple[int, int, int, int, int, int]] = (1980, 1, 1, 0, 0, 0)
_ZIP_BASED: Final[frozenset[str]] = frozenset({".xlsx", ".xlsm", ".docx", ".pptx", ".zip"})
_UNSAFE: Final[re.Pattern[str]] = re.compile(r'[\\<>:"|?*\x00-\x1f]')
_RECEIPT: Final[dict[str, pl.DataType]] = {"source": pl.String(), "bundled": pl.String(), "bytes": pl.Int64(), "sha256": pl.String()}


class PackageFiles:
    """Copy the listed files into a new folder, checked, with a README and optionally a zip beside it."""

    name = "package_files"
    description = "Put the files a run wrote into one deliverable folder and zip, checked, never deleting one already sent."
    category = "output"
    input_ports = ()
    output_ports = ("bundled",)

    def input_ports_for(self, config: Mapping[str, Any]) -> tuple[str, ...]:
        """'files', 'readme' when the README is asked for, and 'folder_name' when the folder is named from it."""
        ports = ["files"]
        if config.get("readme") is True:
            ports.append("readme")
        if config.get("folder_name_from") is not None:
            ports.append(FOLDER_NAME)
        return tuple(ports)

    def config_template(self) -> Mapping[str, ConfigField]:
        return {
            "folder": ConfigField(
                type="string",
                description="The folder to make, such as 'out/bundles/Monthly_2026-11'. Its parent must exist, unless "
                "make_folders is true. With folder_name_from, a '*' in its name, such as 'out/bundles/*', stands for "
                "the name.",
                required=True,
                non_empty=True,
                file_path=True,
            ),
            "folder_name_from": ConfigField(
                type="string",
                description="The column on the 'folder_name' port whose one value takes the place of the '*' in "
                "'folder', such as a name made from the report date. The port must hold exactly one row.",
                non_empty=True,
            ),
            "make_folders": ConfigField(
                type="boolean",
                description="Set true to make the folder, and the folders above it, when it is not there. It is made "
                "only once every check has passed.",
                default=False,
            ),
            "on_existing": ConfigField(
                type="string",
                description="When the folder is already there: 'refuse' stops the run; 'new_version' makes "
                "'<folder>_v2', '_v3' and so on; 'move_aside' moves the old one, and its zip, into "
                "'_replaced_<time>' beside it, then puts the new one in its place. A bundle already there is "
                "never deleted or overwritten.",
                default="refuse",
                enum=_ON_EXISTING,
            ),
            "readme": ConfigField(
                type="boolean",
                description="Set true to write README.txt from the 'readme' port's 'text' column, one line per row.",
                default=False,
            ),
            "zip": ConfigField(
                type="boolean",
                description="Set true to also write '<folder>.zip' holding the folder's files, checked by reading it back.",
                default=False,
            ),
            "permissions": ConfigField(
                type="string",
                description="'owner_only' lets only the account that ran the flow open the folder and zip. "
                "Linux and macOS only.",
                enum=_PERMISSIONS,
            ),
            "allow_empty": ConfigField(
                type="boolean",
                description="Set true to make a bundle when 'files' lists no file. Left out, that stops the run.",
                default=False,
            ),
        }

    def help(self) -> ToolHelp:
        return ToolHelp(
            detailed_description=(
                "Use package_files to put a run's deliverables into one folder, ready to send: each file "
                "copied in, a README.txt, and a zip. The 'files' port lists them, one row per file: its "
                "'path', and optionally the 'folder' inside the bundle it goes in, a new 'name', "
                "'must_contain', text its name must hold, and 'must_match', a pattern its name must match. "
                "Wire the 'written' receipts of the steps that wrote the files into it, joined with union, so this step runs after them. A row with no "
                "'path' and a 'folder' makes that folder in the bundle, empty. To name the bundle from data, "
                "write 'folder' with a '*', such as 'out/bundles/*', and name a column of the 'folder_name' "
                "port in folder_name_from."
            ),
            examples=(_bundle_example(), _empty_folder_example(), _named_folder_example()),
            notes=(
                "package_files works on this computer only, for now. A 'folder' or a file on the 'files' port "
                "that is an address in storage, such as 's3://bucket/key', is refused. Package the files "
                "locally, then write the zip where it is needed.",
                "Every file is checked before anything is copied: it is there and is a file; a workbook, "
                "document or zip opens as one; a PDF starts and ends as one; its name holds its "
                "'must_contain' text, which catches a file left from another period; it matches its "
                "'must_match' pattern; and no two files land on one name, capitals ignored.",
                "'must_contain' is text the file's name must hold, and 'must_match' a regular expression the "
                "name must match somewhere in it, such as 'November|Nov|2026-11|202611'. Both compare "
                "capitals exactly; write (?i) at the start of a pattern to ignore them. A row may have both, "
                "and then both must hold. Every pattern is checked before anything is copied.",
                "folder_name_from names the bundle from data: 'folder' holds one '*', in the folder's own "
                "name, such as 'out/bundles/Bundle_*', and the one row of the 'folder_name' port gives the "
                "text for it. No row or several rows stop the run. The text must be safe as a name on any "
                "computer: no '/', '..', characters Windows refuses, device names such as CON, or a full "
                "stop or space at the end. A '*' without folder_name_from is refused, and so is the "
                "setting without a '*'.",
                "make_folders: true makes the folder that 'folder' goes in, and the folders above it, when "
                "they are not there. They are made only after every check has passed, so a refused step "
                "leaves no folder behind. Left out, the folder 'folder' goes in must exist.",
                "A row whose 'status' is 'skipped' or 'removed', as a writer's receipt says of a file it "
                "did not write, is left out.",
                "A bundle already there is never deleted or overwritten. on_existing: new_version makes the next "
                "free '<folder>_v2', '_v3' and so on instead of stopping.",
                "on_existing: move_aside keeps the bundle's name for the new one. The old folder, and its zip "
                "when zip is true, are moved whole into '_replaced_<UTC time>' beside it, such as "
                "'out/bundles/_replaced_20261201T091500Z/Monthly_2026-11', and the new one is moved into "
                "place. If anything fails after the old one has moved, it is moved back, so the place holds "
                "the old bundle or the new one, never neither and never a mix. A '_replaced_' folder of the "
                "same second already there stops the run before anything moves. The 'bundled' port lists the "
                "new bundle only.",
                "The folder is built beside its place and moved there in one step, so a refusal or a "
                "failure leaves no half-built bundle.",
                "Files are copied byte for byte. The 'bundled' port lists each file in the bundle, "
                "README.txt included, with its size and a SHA-256 checksum, for assert_rows to check.",
                "zip: true writes '<folder>.zip' beside the folder, read back and compared with the files "
                "before the step ends. The same files always give the same zip.",
                "permissions: owner_only makes the bundle, its files and its zip the owner's alone, and every "
                "folder make_folders makes above it too. A folder already there keeps its permissions. It is "
                "refused on Windows, which has no such setting; run the flow on Linux or macOS.",
                "An empty 'files' port stops the run unless allow_empty: true, because an empty bundle "
                "looks like a quiet month even when a step upstream failed. Rows that only make a "
                "folder do not count as files here.",
                "A row whose 'path' is empty and whose 'folder' is set makes that folder in the bundle, "
                "with nothing in it, so a README can say a section is empty this month. Its 'bundled' row "
                "has no source, the folder with '/' at the end, 0 bytes and no checksum, and the zip holds "
                "it as a folder. A row with neither 'path' nor 'folder' is refused.",
                "A folder made empty must stay empty: a file, or another folder, placed inside it is "
                "refused, and so is the same folder twice. Such a row may not have a 'name', a "
                "'must_contain' or a 'must_match', which describe a file. Its 'status' may be empty; "
                "'skipped' leaves it out.",
            ),
            field_help={
                "folder": "Put the period in the name, such as 'out/bundles/Monthly_${rules.period}', so each "
                "run makes its own.",
                "readme": "The 'readme' port has a 'text' column. Build the lines in the flow.",
                "folder_name_from": "Build the one row in the flow, such as a formula giving "
                "concat('Bundle_', format_date([report_date], '%Y%m%d')), or a case_when choosing the name.",
            },
        )

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Refuse owner-only permissions on Windows, a '*' and folder_name_from apart, a folder with no parent,
        and one already there to refuse."""
        if config.get("permissions") == "owner_only" and os.name == "nt":
            raise ConfigError(
                "package_files cannot set 'permissions: owner_only' on Windows, which has no owner-only setting "
                "for a folder; run the flow on Linux or macOS, or leave 'permissions' out"
            )
        check_archive_settings("package_files", config, writes=("folder",))
        if is_remote(config["folder"]):
            raise ConfigError(
                f"package_files makes its bundle on this computer only, for now, but config field 'folder' is "
                f"'{config['folder']}', an address in storage. Name a folder in the project"
            )
        _check_star(config)
        folder = Path(config["folder"])
        if config["make_folders"]:
            _refuse_a_file_above(folder)
        elif not folder.parent.is_dir():
            raise ConfigError(
                f"package_files cannot make '{folder}': the folder '{folder.parent}' it goes in does not exist. "
                f"Create it first, set make_folders: true, or change config field 'folder'"
            )
        if config.get("folder_name_from") is not None:
            return
        if config["on_existing"] == "refuse":
            for target in (folder, _zip_of(folder)) if config["zip"] else (folder,):
                if target.exists():
                    raise ConfigError(
                        f"package_files refuses to replace '{target}', a bundle already there and perhaps already "
                        f"sent. Name a new 'folder', or set on_existing: new_version"
                    )

    def validate_inputs(self, inputs: Ports, config: Mapping[str, Any]) -> None:
        """Check every file and every name, and the folder's name, before anything is copied."""
        folder = _free_folder(_named_folder(inputs, config), config)
        _aside(folder, config, _utc_stamp())
        _planned(inputs, config)

    def execute(self, inputs: Ports, config: Mapping[str, Any]) -> Ports:
        planned = _planned(inputs, config)
        folder = _free_folder(_named_folder(inputs, config), config)
        holder, old = _aside(folder, config, _utc_stamp())
        if config["make_folders"]:
            # Every check has passed: only now is the folder it goes in made.
            # With owner_only, each folder made is the owner's alone; a folder already there keeps its permissions.
            made_folders(folder.parent, config)
        building = Path(tempfile.mkdtemp(prefix=f".{folder.name}.", dir=folder.parent))
        try:
            # A temporary folder is made for its owner only; the bundle gets the usual permissions unless asked.
            building.chmod(0o777 & ~_umask())
            rows = []
            for source, inside in planned:
                target = building / inside
                if source is None:
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
                rows.append((source, inside))
            if config["readme"]:
                lines = inputs["readme"]["text"].fill_null("").to_list()
                # Bytes, not text: Windows would end each line with a carriage return as well.
                (building / README).write_bytes(("\n".join(lines) + "\n").encode("utf8"))
                rows.append((None, README))
            if config.get("permissions") == "owner_only":
                _owner_only(building)
        except BaseException:
            shutil.rmtree(building, ignore_errors=True)
            raise
        if not old:
            try:
                building.rename(folder)
            except BaseException:
                shutil.rmtree(building, ignore_errors=True)
                raise
            return _finish(folder, rows, config)
        return _put_in_place_moving_aside(building, folder, holder, old, rows, config)


FOLDER_NAME: Final[str] = "folder_name"


def _finish(folder: Path, rows: list[tuple[str | None, str]], config: Mapping[str, Any]) -> Ports:
    """Write the zip beside the bundle in its place, and measure every file for the receipt."""
    if config["zip"]:
        _write_zip(folder, _zip_of(folder), [inside for _, inside in rows], config.get("permissions") == "owner_only")
    receipt = [(source, inside, *_measure(folder / inside)) for source, inside in rows]
    return Ports({"bundled": pl.DataFrame(receipt, schema=_RECEIPT, orient="row")})


def _utc_stamp() -> str:
    """The time now in UTC, as a folder name can hold it: '20261201T091500Z'."""
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _aside(folder: Path, config: Mapping[str, Any], stamp: str) -> tuple[Path, list[Path]]:
    """With move_aside: the folder the old bundle goes into, and what is there to move (the folder, its zip).

    Refuses a '_replaced_' folder of this second already there, before anything moves. Other settings, or
    nothing there, give nothing to move.
    """
    holder = folder.parent / f"{_REPLACED}{stamp}"
    if config["on_existing"] != "move_aside":
        return holder, []
    there = [path for path in ((folder, _zip_of(folder)) if config["zip"] else (folder,)) if os.path.lexists(path)]
    if there and os.path.lexists(holder):
        raise ConfigError(
            f"package_files would move the bundle already at '{folder}' into '{holder}', but that is already there. "
            f"Nothing was moved; run the step again in a second or two"
        )
    return holder, there


def _put_in_place_moving_aside(
    building: Path, folder: Path, holder: Path, old: list[Path], rows: list[tuple[str | None, str]], config: Mapping[str, Any]
) -> Ports:
    """Move the old bundle (and its zip) into ``holder``, move the new one into place, then zip and measure it.

    All or nothing: if any of it fails, the new bundle is taken away and each old part moved back, so the place
    holds the old bundle or the new one, never neither and never a mix. Nothing of the old bundle is deleted.
    Why: docs/design/tools.md#package_files
    """
    moved: list[tuple[Path, Path]] = []
    placed: list[Path] = []
    made: list[Path] = []
    try:
        holder.mkdir()
        made.append(holder)
        if config.get("permissions") == "owner_only":
            holder.chmod(0o700)
        for path in old:
            kept = holder / path.name
            os.replace(path, kept)
            moved.append((path, kept))
        building.rename(folder)
        placed.append(folder)
        if config["zip"]:
            _write_zip(folder, _zip_of(folder), [inside for _, inside in rows], config.get("permissions") == "owner_only")
            placed.append(_zip_of(folder))
        receipt = [(source, inside, *_measure(folder / inside)) for source, inside in rows]
    except BaseException as failure:
        _move_back(building, placed, moved, made, failure)
        raise
    return Ports({"bundled": pl.DataFrame(receipt, schema=_RECEIPT, orient="row")})


def _move_back(building: Path, placed: list[Path], moved: list[tuple[Path, Path]], made: list[Path], failure: BaseException) -> None:
    """Undo a move_aside that failed part way: take the new bundle away and put every old part back.

    The new bundle was made by this step, so it is removed. If an old part cannot be put back, the step stops
    saying where it is, so a person can move it by hand.
    """
    shutil.rmtree(building, ignore_errors=True)
    for path in placed:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    stuck = []
    for path, kept in reversed(moved):
        try:
            os.replace(kept, path)
        except OSError:
            stuck.append(f"'{kept}' belongs at '{path}'")
    if stuck:
        raise ExecutionError(
            f"package_files failed while putting the new bundle in place ({type(failure).__name__}: {failure}), and "
            f"could not put the old bundle back: {'; '.join(stuck)}. Nothing was deleted; move it back by hand"
        ) from failure
    for holder in made:
        try:
            holder.rmdir()
        except OSError:
            pass


def _check_star(config: Mapping[str, Any]) -> None:
    """Refuse a '*' in 'folder' and folder_name_from apart, more than one '*', or a '*' above the folder's own name."""
    folder, column = config["folder"], config.get("folder_name_from")
    if column is None:
        if "*" in folder:
            raise ConfigError(
                f"package_files' config field 'folder' is '{folder}', which holds a '*'. A '*' stands for a name read "
                f"from data: name its column in folder_name_from, or write the folder without a '*'"
            )
        return
    if "*" not in folder:
        raise ConfigError(
            f"package_files' config field folder_name_from names column {column!r}, but 'folder' is '{folder}', "
            f"which holds no '*' for the name to fill. Write it as 'out/bundles/*', or leave folder_name_from out"
        )
    if folder.count("*") > 1 or "*" in str(Path(folder).parent) or any(mark in folder for mark in "?["):
        raise ConfigError(
            f"with folder_name_from, package_files' config field 'folder' must hold one '*', in the folder's own "
            f"name, such as 'out/bundles/*' or 'out/bundles/Bundle_*'; got '{folder}'"
        )


def _refuse_a_file_above(folder: Path) -> None:
    """With make_folders, refuse a file where a folder above the bundle would have to be made."""
    for above in folder.parents:
        if above.exists():
            if not above.is_dir():
                raise ConfigError(
                    f"package_files cannot make the folders for '{folder}': '{above}' is a file, not a folder. "
                    f"Change config field 'folder'"
                )
            return


def _named_folder(inputs: Ports, config: Mapping[str, Any]) -> Path:
    """The folder to make: 'folder' as given, or with folder_name_from its '*' filled from the one row given.

    The name is checked as the writers check a file name made from a value: safe on any computer.
    """
    column = config.get("folder_name_from")
    if column is None:
        return Path(config["folder"])
    frame = inputs[FOLDER_NAME]
    require_columns(frame, [column], "folder_name_from", FOLDER_NAME)
    if frame.schema[column] != pl.String:
        raise ConfigError(
            f"package_files' config field folder_name_from names column {column!r} on port '{FOLDER_NAME}', which "
            f"holds {frame.schema[column]}, but a folder's name is text. Make it with a formula, for example "
            f"format_date([report_date], '%Y%m%d')"
        )
    if frame.height != 1:
        raise DataError(
            f"package_files needs exactly one row on port '{FOLDER_NAME}' to name the folder '{config['folder']}', "
            f"but it holds {frame.height}. Keep one row in a step before this one",
            offending=frame if frame.height else None,
            total=frame.height,
        )
    refuse_unsafe_file_names("package_files", frame, column)
    return Path(config["folder"].replace("*", frame[column][0]))


def _zip_of(folder: Path) -> Path:
    return folder.with_name(folder.name + ".zip")


def _free_folder(folder: Path, config: Mapping[str, Any]) -> Path:
    """The folder to make: the one named, or with new_version the first '_vN' free for it and its zip.

    With move_aside it is the one named: what is there is moved aside first.
    """
    def taken(candidate: Path) -> bool:
        return candidate.exists() or (config["zip"] and _zip_of(candidate).exists())

    if not taken(folder) or config["on_existing"] == "move_aside":
        return folder
    if config["on_existing"] == "refuse":
        raise ConfigError(f"package_files refuses to replace '{folder}', a bundle already there")
    version = 2
    while taken(folder.with_name(f"{folder.name}_v{version}")):
        version += 1
    return folder.with_name(f"{folder.name}_v{version}")


def _planned(inputs: Ports, config: Mapping[str, Any]) -> list[tuple[str | None, str]]:
    """Each file to bundle and where it goes inside the bundle, every check made. Nothing is written.

    A folder to make empty has no source, and its place ends in '/'.
    """
    files = inputs["files"]
    require_columns(files, ["path"], "files", "files")
    for name in ("path", "folder", "name", "must_contain", "must_match", "status"):
        if name in files.columns and files.schema[name] != pl.String:
            raise ConfigError(f"package_files needs column {name!r} on port 'files' to hold text; it holds {files.schema[name]}")
    # Every row's pattern, a skipped row's too, so a pattern that cannot work is found on the first run.
    patterns = _patterns(files)
    no_path = _missing("path")
    folder_row = no_path & ~_missing("folder") if "folder" in files.columns else pl.lit(False)
    if "status" in files.columns:
        # A row that only makes a folder is built in the flow, not a writer's receipt, so it may have no status.
        odd = files.filter(
            (pl.col("status").is_not_null() & ~pl.col("status").is_in([WRITTEN, SKIPPED, REMOVED]))
            | (pl.col("status").is_null() & ~folder_row)
        )
        if odd.height:
            raise DataError(
                f"package_files was given a 'status' of {odd['status'][0]!r} on port 'files'; a writer's receipt says "
                f"'{WRITTEN}', '{SKIPPED}' or '{REMOVED}'",
                offending=odd,
                total=files.height,
            )
        files = files.filter((pl.col("status") == WRITTEN) | (pl.col("status").is_null() & folder_row))
    if config["readme"]:
        readme = inputs["readme"]
        require_columns(readme, ["text"], "readme", "readme")
        if readme.schema["text"] != pl.String:
            raise ConfigError(f"package_files needs column 'text' on port 'readme' to hold text; it holds {readme.schema['text']}")
    if files.filter(~no_path).height == 0 and not config["allow_empty"]:
        raise DataError(
            "package_files was given no file to bundle, and an empty bundle looks like a quiet month even when a "
            "step upstream failed; set allow_empty: true if that is normal",
            offending=None,
            total=0,
        )
    blank = files.filter(no_path & ~folder_row)
    if blank.height:
        raise DataError(
            "package_files was given a row with no 'path' on port 'files', and no 'folder' to make empty either",
            offending=blank,
            total=files.height,
        )

    # Each file as the 'files' port names it, so the receipt reads the same on every system.
    planned: list[tuple[str | None, str]] = []
    seen: dict[str, str] = {README.casefold(): README} if config["readme"] else {}
    for row in files.iter_rows(named=True):
        if _is_blank(row["path"]):
            inside = _empty_folder(row, files)
            source_text = f"the empty folder '{inside}'"
            offending = files.filter(no_path & (pl.col("folder") == row["folder"]))
        elif is_remote(row["path"]):
            raise DataError(
                f"package_files copies files from this computer only, for now, but port 'files' names "
                f"'{row['path']}', an address in storage. Write that file to a local path for the bundle",
                offending=files.filter(pl.col("path") == row["path"]),
                total=files.height,
            )
        else:
            source = Path(row["path"])
            inside = _inside(row, source)
            _refuse_unusable(source, inside, row, files, patterns)
            source_text = row["path"]
            offending = files.filter(pl.col("path") == row["path"])
        key = inside.rstrip("/").casefold()
        if key in seen:
            # Only two files keep their old wording; a folder made empty is named as one.
            what = "two files" if not inside.endswith("/") and not seen[key].startswith("the empty folder") else "two things"
            raise DataError(
                f"package_files would put {what} at '{inside.rstrip('/')}' in the bundle ('{seen[key]}' and "
                f"'{source_text}'); give one another 'name' or 'folder'",
                offending=offending,
                total=files.height,
            )
        seen[key] = source_text
        planned.append((None if _is_blank(row["path"]) else row["path"], inside))
    _refuse_filled_folders(planned, files)
    return planned


def _missing(column: str) -> pl.Expr:
    """True where the text column is null, empty, or only spaces."""
    return pl.col(column).is_null() | (pl.col(column).str.strip_chars() == "")


def _is_blank(value: str | None) -> bool:
    return value is None or not value.strip()


def _empty_folder(row: Mapping[str, Any], files: pl.DataFrame) -> str:
    """The place of a folder to make empty, ending in '/', or a refusal of a file's setting on its row."""
    for name in ("name", "must_contain", "must_match"):
        if not _is_blank(row.get(name)):
            raise DataError(
                f"package_files was given a row with no 'path' and 'folder' {row['folder']!r}, which makes an empty "
                f"folder, but it also has {name!r} {row[name]!r}, which describes a file. Give the row a 'path', or "
                f"leave {name!r} empty",
                offending=files.filter(_missing("path") & (pl.col("folder") == row["folder"])),
                total=files.height,
            )
    inside = row["folder"].rstrip("/")
    _refuse_unsafe(inside, f"empty folder {row['folder']!r}")
    return inside + "/"


def _refuse_filled_folders(planned: list[tuple[str | None, str]], files: pl.DataFrame) -> None:
    """Refuse a file or folder placed inside a folder the 'files' port asked to be made empty."""
    for source, folder in planned:
        if source is not None:
            continue
        for _, inside in planned:
            if inside != folder and inside.casefold().startswith(folder.casefold()):
                raise DataError(
                    f"package_files was asked to make the folder '{folder}' empty, but '{inside}' goes inside it; a "
                    f"README saying it is empty would be wrong. Drop the row that makes it empty, or move '{inside}'",
                    offending=files.filter(_missing("path") & (pl.col("folder").str.strip_chars_end("/") == folder.rstrip("/"))),
                    total=files.height,
                )


def _inside(row: Mapping[str, Any], source: Path) -> str:
    """Where a file goes inside the bundle: its 'folder' and its 'name', or its own name."""
    name = row.get("name") or source.name
    folder = row.get("folder") or ""
    inside = str(PurePosixPath(folder) / name) if folder else name
    _refuse_unsafe(inside, str(source))
    return inside


def _refuse_unsafe(inside: str, source: str) -> None:
    """Refuse a place in the bundle that climbs out of it, starts from the root, or holds a refused character."""
    parts = PurePosixPath(inside).parts
    if (
        not inside
        or PurePosixPath(inside).is_absolute()
        or any(part in ("", ".", "..") for part in parts)
        or any(_UNSAFE.search(part) or part != part.strip() for part in parts)
    ):
        raise DataError(
            f"package_files cannot place a file at '{inside}' in the bundle: a 'folder' or 'name' may not climb out "
            f"of it, start from the root, or hold a character a computer refuses in a file name",
            offending=pl.DataFrame({"path": [source], "inside": [inside]}),
            total=1,
        )


def _patterns(files: pl.DataFrame) -> dict[str, re.Pattern[str]]:
    """Every row's 'must_match' compiled, before any file is looked at; a pattern that does not compile is refused.

    Python's own `re`, a row at a time: this checks a handful of file names, not a column of data.
    """
    if "must_match" not in files.columns:
        return {}
    compiled: dict[str, re.Pattern[str]] = {}
    for written in files["must_match"].drop_nulls().unique(maintain_order=True).to_list():
        if not written:
            continue
        try:
            compiled[written] = re.compile(written)
        except re.error as failure:
            raise DataError(
                f"package_files was given the 'must_match' pattern {written!r} on port 'files', which is not a "
                f"regular expression ({failure}). Correct it, or use 'must_contain' for plain text",
                offending=files.filter(pl.col("must_match") == written),
                total=files.height,
            ) from None
    return compiled


def _refuse_unusable(
    source: Path, inside: str, row: Mapping[str, Any], files: pl.DataFrame, patterns: Mapping[str, re.Pattern[str]]
) -> None:
    """Refuse a file that is not there, is damaged, or lacks the text its name must hold."""
    offending = files.filter(pl.col("path") == row["path"])

    def refuse(reason: str) -> None:
        raise DataError(f"package_files refuses '{source}': {reason}", offending=offending, total=files.height)

    if not source.is_file():
        refuse("there is no file there. Was the step that writes it run, and did it write it there?")
    must = row.get("must_contain")
    if must and must not in PurePosixPath(inside).name:
        refuse(f"its name '{PurePosixPath(inside).name}' does not hold '{must}', so it may be a file left from another run")
    pattern = row.get("must_match")
    if pattern and not patterns[pattern].search(PurePosixPath(inside).name):
        refuse(
            f"its name '{PurePosixPath(inside).name}' does not match the 'must_match' pattern '{pattern}', so it may be "
            f"a file left from another run"
        )
    suffix = source.suffix.lower()
    if suffix in _ZIP_BASED:
        try:
            with zipfile.ZipFile(source) as opened:
                if opened.testzip() is not None or (suffix != ".zip" and "[Content_Types].xml" not in opened.namelist()):
                    refuse("it does not open as the file its ending says it is; it may be damaged or half-written")
        except zipfile.BadZipFile:
            refuse("it does not open as the file its ending says it is; it may be damaged or half-written")
    if suffix == ".pdf":
        data = source.read_bytes()
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
            refuse("it does not start and end as a PDF does; it may be damaged or half-written")


def _umask() -> int:
    """The permissions the system takes away from a new file or folder, read without changing them."""
    current = os.umask(0)
    os.umask(current)
    return current


def _owner_only(folder: Path) -> None:
    """Let only the account that ran the flow open the folder and its files."""
    folder.chmod(0o700)
    for path in folder.rglob("*"):
        path.chmod(0o700 if path.is_dir() else 0o600)


def _write_zip(folder: Path, target: Path, inside: list[str], owner_only: bool) -> None:
    """Write the zip, the same files always giving the same bytes, then read it back and compare."""
    building = target.with_name(f".{target.name}.partial")
    try:
        with zipfile.ZipFile(building, "w", zipfile.ZIP_DEFLATED) as out:
            for name in sorted(inside):
                part = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
                if name.endswith("/"):
                    # An empty folder: a folder entry, with no bytes.
                    part.compress_type = zipfile.ZIP_STORED
                    part.external_attr = (0o40700 << 16) | 0x10
                    out.writestr(part, b"")
                    continue
                part.compress_type = zipfile.ZIP_DEFLATED
                part.external_attr = 0o600 << 16
                out.writestr(part, (folder / name).read_bytes())
        with zipfile.ZipFile(building) as check:
            if check.testzip() is not None or sorted(check.namelist()) != sorted(inside):
                raise DataError(f"package_files wrote '{target.name}' but it does not read back whole", offending=None, total=len(inside))
            for name in inside:
                if name.endswith("/"):
                    if not check.getinfo(name).is_dir():
                        raise DataError(f"package_files wrote '{target.name}' but folder '{name}' reads back as a file", offending=None, total=len(inside))
                    continue
                if check.read(name) != (folder / name).read_bytes():
                    raise DataError(f"package_files wrote '{target.name}' but '{name}' reads back different", offending=None, total=len(inside))
        if owner_only:
            building.chmod(0o600)
        building.rename(target)
    except BaseException:
        building.unlink(missing_ok=True)
        raise


def _measure(path: Path) -> tuple[int, str | None]:
    """A file's size and SHA-256; an empty folder's are 0 and none."""
    if path.is_dir():
        return 0, None
    data = path.read_bytes()
    return len(data), hashlib.sha256(data).hexdigest()


_BUNDLE_FOLDER: Final[str] = f"{SCRATCH_TOKEN}/Monthly_2026-11"


def _bundle_setup() -> Any:
    from contextlib import contextmanager

    @contextmanager
    def made() -> Any:
        scratch_path(f"{SCRATCH_TOKEN}/payments_2026-11.csv").write_bytes(b"partner,amount\nA,10\n")
        scratch_path(f"{SCRATCH_TOKEN}/summary_2026-11.csv").write_bytes(b"total\n10\n")
        yield

    return made()


def _bundle_example() -> WorkedExample:
    files = pl.DataFrame(
        {
            "path": [f"{SCRATCH_TOKEN}/payments_2026-11.csv", f"{SCRATCH_TOKEN}/summary_2026-11.csv", f"{SCRATCH_TOKEN}/old.csv"],
            "status": [WRITTEN, WRITTEN, SKIPPED],
            "folder": ["Partner files", None, None],
            "must_contain": ["2026-11", "2026-11", None],
        }
    )
    readme = pl.DataFrame({"text": ["Monthly bundle for 2026-11.", "Partner files holds one file per partner."]})
    bundled = pl.DataFrame(
        [
            (f"{SCRATCH_TOKEN}/payments_2026-11.csv", "Partner files/payments_2026-11.csv", 20, hashlib.sha256(b"partner,amount\nA,10\n").hexdigest()),
            (f"{SCRATCH_TOKEN}/summary_2026-11.csv", "summary_2026-11.csv", 9, hashlib.sha256(b"total\n10\n").hexdigest()),
            (None, README, 70, hashlib.sha256(b"Monthly bundle for 2026-11.\nPartner files holds one file per partner.\n").hexdigest()),
        ],
        schema=_RECEIPT,
        orient="row",
    )
    return WorkedExample(
        scenario="bundle the month's files into one folder with a README",
        configuration={"folder": _BUNDLE_FOLDER, "readme": True},
        explanation="The payments file goes into a 'Partner files' folder and the summary at the top, and README.txt "
        "holds the two lines of 'readme'. The row a writer skipped is left out. Both names hold '2026-11', so "
        "neither is a file from another month. 'bundled' lists the three files with their sizes and checksums.",
        inputs=Ports({"files": files, "readme": readme}),
        outputs=Ports({"bundled": bundled}),
        check_row_order=True,
        setup=_bundle_setup,
    )


def _empty_folder_example() -> WorkedExample:
    files = pl.DataFrame({"path": [f"{SCRATCH_TOKEN}/summary_2026-11.csv", None], "folder": [None, "Late notices"]})
    text = "Late notices is empty: none were sent in 2026-11."
    bundled = pl.DataFrame(
        [
            (f"{SCRATCH_TOKEN}/summary_2026-11.csv", "summary_2026-11.csv", 9, hashlib.sha256(b"total\n10\n").hexdigest()),
            (None, "Late notices/", 0, None),
            (None, README, len(text) + 1, hashlib.sha256(f"{text}\n".encode()).hexdigest()),
        ],
        schema=_RECEIPT,
        orient="row",
    )
    return WorkedExample(
        scenario="keep a section's folder in the bundle when it has nothing in it this month",
        configuration={"folder": _BUNDLE_FOLDER, "readme": True},
        explanation="The second row has no 'path', so it makes the folder 'Late notices' with nothing in it, and the "
        "README says why. Its 'bundled' row has no source, 0 bytes and no checksum.",
        inputs=Ports({"files": files, "readme": pl.DataFrame({"text": [text]})}),
        outputs=Ports({"bundled": bundled}),
        check_row_order=True,
        setup=_bundle_setup,
    )


def _named_folder_example() -> WorkedExample:
    files = pl.DataFrame(
        {
            "path": [f"{SCRATCH_TOKEN}/payments_2026-11.csv", f"{SCRATCH_TOKEN}/summary_2026-11.csv"],
            "must_match": ["2026-11|202611|Nov", "2026-11|202611|Nov"],
        }
    )
    bundled = pl.DataFrame(
        [
            (f"{SCRATCH_TOKEN}/payments_2026-11.csv", "payments_2026-11.csv", 20, hashlib.sha256(b"partner,amount\nA,10\n").hexdigest()),
            (f"{SCRATCH_TOKEN}/summary_2026-11.csv", "summary_2026-11.csv", 9, hashlib.sha256(b"total\n10\n").hexdigest()),
        ],
        schema=_RECEIPT,
        orient="row",
    )
    return WorkedExample(
        scenario="name the bundle from the report date, in a folder made for it",
        configuration={"folder": f"{SCRATCH_TOKEN}/bundles/Bundle_*", "folder_name_from": "name", "make_folders": True},
        explanation="The one row of 'folder_name' gives '20261130', so the bundle is 'bundles/Bundle_20261130', and "
        "make_folders makes 'bundles' first. A step before this one would build the name, such as "
        "format_date([report_date], '%Y%m%d'). Each file's name matches its 'must_match' pattern, so "
        "neither is a file from another month.",
        inputs=Ports({"files": files, FOLDER_NAME: pl.DataFrame({"name": ["20261130"]})}),
        outputs=Ports({"bundled": bundled}),
        check_row_order=True,
        setup=_bundle_setup,
    )


REGISTRY.register(PackageFiles())

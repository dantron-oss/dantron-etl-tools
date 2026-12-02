"""Find and repair workbooks whose pivot caches link to another cache's rows.

A pivot cache keeps the rows it last read in a part of its own. openpyxl's save, in a workbook of
several caches, links every cache to the first cache's rows, while each cache's own rows are still
in the file. Excel then shows a repair prompt, or a pivot built on another cache's rows until it is
refreshed. This module finds those files and, on request, points each cache back at its own rows.

It never guesses. A cache's own rows are the part numbered like it, when that part holds as many
rows as the cache says and each row has one value per field. Failing that, the one part that fits
in the same way. When nothing fits, or two parts could, the file is refused and left as it was.

A repair changes only the links (and a content type, when one is missing). Every other part of the
file is copied unchanged, in the same order, and the result is checked before it replaces anything.

Why: docs/design/tools.md#repairing-pivot-caches-saved-by-openpyxl
"""

import os
import posixpath
import re
import shutil
import tempfile
import zipfile
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

__all__ = ["CacheLink", "Diagnosis", "PivotRepairError", "diagnose", "repair", "workbooks"]

_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_OFFICE_DOCUMENT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
_DEFINITION_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/pivotCacheDefinition"
_RECORDS_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/pivotCacheRecords"
_RECORDS_CONTENT = "application/vnd.openxmlformats-officedocument.spreadsheetml.pivotCacheRecords+xml"
_SUFFIXES = (".xlsx", ".xlsm")
_ZIP64_FROM = (1 << 31) - 1
_COPY_CHUNK = 1 << 20


class PivotRepairError(Exception):
    """A file that cannot be read as a workbook."""


@dataclass(frozen=True)
class CacheLink:
    """One pivot cache: the part it links to as its rows, and the part that is its own.

    `own` is None when the cache keeps no rows (saveData="0", or no link to rows), or when its own
    rows could not be told apart; `linked_by` counts the caches that link to `linked`.
    """

    definition: str
    linked: str | None
    own: str | None
    linked_by: int = 1
    keeps_rows: bool = True

    @property
    def wrong(self) -> bool:
        """Whether this cache's link must change: it points at rows that are not its own."""
        return self.keeps_rows and self.own is not None and self.linked != self.own

    def describe(self) -> str:
        if not self.keeps_rows:
            return f"{self.definition} keeps no rows in the file; fine as it is"
        shared = f" ({self.linked_by} caches link to it)" if self.linked_by > 1 else ""
        linked = self.linked if self.linked is not None else "nothing"
        if self.own is None:
            return f"{self.definition} links to {linked}{shared}; its own rows could not be found"
        if self.linked == self.own:
            return f"{self.definition} links to {linked}, its own{shared}"
        return f"{self.definition} links to {linked}{shared}; its own is {self.own}"


@dataclass(frozen=True)
class Diagnosis:
    """What a workbook's pivot caches link to, and what a repair would change.

    `refusal` says why the file cannot be repaired without guessing; None when it can, or when it
    needs nothing. `edits` maps each part a repair rewrites to its new bytes.
    """

    path: Path
    caches: tuple[CacheLink, ...]
    refusal: str | None
    edits: dict[str, bytes]

    @property
    def affected(self) -> bool:
        """Whether a cache links to rows that are not its own, or two caches share one part of rows."""
        return self.refusal is not None or any(cache.wrong or cache.linked_by > 1 for cache in self.caches if cache.keeps_rows)


# ---------------------------------------------------------------------------
# Finding the files
# ---------------------------------------------------------------------------


def workbooks(paths: Iterable[str | Path]) -> list[tuple[Path, Path]]:
    """Each workbook to look at, with the name its repaired copy is given, in order.

    A file named is given its own name. Every .xlsx and .xlsm file under a folder named is given its
    name below that folder, so two files of one name in two folders stay apart. A file Excel keeps
    open as a lock (its name starts with "~$") is not a workbook and is left out.
    """
    found: list[tuple[Path, Path]] = []
    for name in paths:
        path = Path(name)
        if path.is_dir():
            inside = sorted(
                item
                for item in path.rglob("*")
                if item.suffix.lower() in _SUFFIXES and item.is_file() and not item.name.startswith("~$")
            )
            found.extend((item, item.relative_to(path)) for item in inside)
        else:
            found.append((path, Path(path.name)))
    return found


# ---------------------------------------------------------------------------
# Reading what each cache links to
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Definition:
    part: str
    rels: str
    keeps_rows: bool
    record_count: int | None
    fields: int
    relation_id: str | None
    linked: str | None


def diagnose(path: str | Path) -> Diagnosis:
    """Read the workbook at `path` and say what each pivot cache links to and what is its own.

    Reads the file only. Raises PivotRepairError when it is not a workbook that can be read.
    """
    path = Path(path)
    if path.suffix.lower() not in _SUFFIXES:
        raise PivotRepairError(f"{path}: not a .xlsx or .xlsm file")
    return _read(path)


def _read(path: Path) -> Diagnosis:
    try:
        with zipfile.ZipFile(path) as book:
            return _diagnose(path, book)
    except FileNotFoundError as error:
        raise PivotRepairError(f"{path}: no such file") from error
    except (OSError, zipfile.BadZipFile, EOFError) as error:
        raise PivotRepairError(f"{path}: cannot be read as a workbook ({error})") from error
    except ElementTree.ParseError as error:
        raise PivotRepairError(f"{path}: a part of it is not readable XML ({error})") from error


def _diagnose(path: Path, book: zipfile.ZipFile) -> Diagnosis:
    names = set(book.namelist())
    definitions = [_read_definition(book, names, part) for part in _definition_parts(book, names, path)]
    holding = [definition for definition in definitions if definition.keeps_rows and definition.linked is not None]
    linked_by = Counter(definition.linked for definition in holding)
    shapes = _Shapes(book, names)

    own: dict[str, str] = {}
    refusals: list[str] = []
    for definition in holding:
        found = _own_rows(definition, linked_by[definition.linked] > 1, shapes)
        if isinstance(found, _Refused):
            refusals.append(found.reason)
        else:
            own[definition.part] = found

    claimed = Counter(own.values())
    for part, count in sorted(claimed.items()):
        if count > 1:
            sharing = ", ".join(definition for definition, rows in own.items() if rows == part)
            refusals.append(f"{sharing} would all use {part}; each cache needs rows of its own")

    caches = tuple(
        CacheLink(
            definition=definition.part,
            linked=definition.linked,
            own=own.get(definition.part),
            linked_by=linked_by[definition.linked] if definition.linked is not None else 0,
            keeps_rows=definition.keeps_rows and definition.linked is not None,
        )
        for definition in definitions
    )
    if refusals:
        return Diagnosis(path, caches, "; ".join(refusals), {})
    by_part = {definition.part: definition for definition in definitions}
    try:
        edits = _edits(book, names, [(by_part[cache.definition], cache.own) for cache in caches if cache.wrong])
    except PivotRepairError as error:
        return Diagnosis(path, caches, str(error), {})
    return Diagnosis(path, caches, None, edits)


def _definition_parts(book: zipfile.ZipFile, names: set[str], path: Path) -> list[str]:
    """Every pivot cache definition the workbook part links to, by its full name, in number order."""
    workbook = None
    if "_rels/.rels" in names:
        for relation in _relations(book.read("_rels/.rels")):
            if relation.get("Type") == _OFFICE_DOCUMENT:
                workbook = _resolve("", relation.get("Target", ""))
    if workbook is None or workbook not in names:
        raise PivotRepairError(f"{path}: it holds no workbook part")
    rels = _rels_of(workbook)
    if rels not in names:
        return []
    folder = posixpath.dirname(workbook)
    found = {
        _resolve(folder, relation.get("Target", ""))
        for relation in _relations(book.read(rels))
        if relation.get("Type") == _DEFINITION_TYPE and relation.get("TargetMode") != "External"
    }
    return sorted((part for part in found if part in names), key=_number_order)


def _read_definition(book: zipfile.ZipFile, names: set[str], part: str) -> _Definition:
    root = ElementTree.fromstring(book.read(part))
    count = root.get("recordCount")
    fields = root.find(f"{_MAIN}cacheFields")
    # A field the spreadsheet derives (databaseField="0": a date grouping or a calculated field) has
    # no value in a row of the cache; only the other fields do.
    held = 0 if fields is None else sum(1 for field in fields.findall(f"{_MAIN}cacheField") if field.get("databaseField", "1") not in ("0", "false"))
    rels = _rels_of(part)
    relation_id = linked = None
    if rels in names:
        for relation in _relations(book.read(rels)):
            if relation.get("Type") == _RECORDS_TYPE and relation.get("TargetMode") != "External":
                relation_id = relation.get("Id")
                linked = _resolve(posixpath.dirname(part), relation.get("Target", ""))
                break
    return _Definition(
        part=part,
        rels=rels,
        keeps_rows=root.get("saveData", "1") not in ("0", "false"),
        record_count=int(count) if count is not None and count.isdigit() else None,
        fields=held,
        relation_id=relation_id,
        linked=linked,
    )


class _Shapes:
    """How many rows each part of rows holds, and how many values each row has. Read once, on demand."""

    def __init__(self, book: zipfile.ZipFile, names: set[str]) -> None:
        self.book = book
        self.names = names
        self.read: dict[str, tuple[int, frozenset[int]]] = {}
        self.parts = sorted((name for name in names if _is_records_part(name)), key=_number_order)

    def of(self, part: str) -> tuple[int, frozenset[int]] | None:
        if part not in self.names:
            return None
        if part not in self.read:
            self.read[part] = _count_rows(self.book, part)
        return self.read[part]

    def fits(self, part: str | None, definition: _Definition) -> bool:
        """Whether `part` holds as many rows as the cache says, each with one value per field it holds."""
        if part is None or definition.record_count is None:
            return False
        shape = self.of(part)
        if shape is None:
            return False
        rows, widths = shape
        return rows == definition.record_count and widths <= {definition.fields}

    def described(self, part: str | None) -> str:
        shape = self.of(part) if part is not None else None
        if shape is None:
            return f"{part} is not in the file"
        rows, widths = shape
        if not widths:
            return f"{part} holds {rows} rows"
        return f"{part} holds {rows} rows of {_widths(widths)} values"


@dataclass(frozen=True)
class _Refused:
    reason: str


def _own_rows(definition: _Definition, shared: bool, shapes: _Shapes) -> "str | _Refused":
    """The part that holds this cache's own rows, or why it cannot be told without guessing."""
    linked = definition.linked
    numbered = _numbered_rows(definition.part)
    numbered = numbered if numbered in shapes.names else None
    if definition.record_count is None:
        return _Refused(f"{definition.part} does not say how many rows it holds, so its rows cannot be checked")
    wanted = f"{definition.record_count} rows of {definition.fields} values"
    if not shared and shapes.fits(linked, definition):
        assert linked is not None
        if numbered is not None and numbered != linked and shapes.fits(numbered, definition):
            return _Refused(
                f"{definition.part} links to {linked}, but {numbered} also holds {wanted}; cannot tell which is its own"
            )
        return linked
    if numbered is not None and shapes.fits(numbered, definition):
        return numbered
    fitting = [part for part in shapes.parts if shapes.fits(part, definition)]
    if len(fitting) == 1:
        return fitting[0]
    if fitting:
        return _Refused(f"{definition.part} needs {wanted}, and {' and '.join(fitting)} each hold that; cannot tell which is its own")
    looked = "; ".join(shapes.described(part) for part in dict.fromkeys([linked, numbered, *shapes.parts]) if part is not None)
    return _Refused(f"{definition.part} needs {wanted}, and no part of rows holds that ({looked or 'the file has none'})")


def _count_rows(book: zipfile.ZipFile, part: str) -> tuple[int, frozenset[int]]:
    """The number of rows in a part of pivot rows, and every count of values a row has. Read a piece at a time."""
    rows = 0
    widths: set[int] = set()
    depth = 0
    root = None
    with book.open(part) as stream:
        for event, element in ElementTree.iterparse(stream, events=("start", "end")):
            if event == "start":
                depth += 1
                if root is None:
                    root = element
                continue
            depth -= 1
            if depth == 1 and element.tag == f"{_MAIN}r":
                rows += 1
                widths.add(sum(1 for value in element if value.tag != f"{_MAIN}extLst"))
                assert root is not None
                root.clear()  # keep memory flat on a part of a million rows
    return rows, frozenset(widths)


def _widths(widths: frozenset[int]) -> str:
    return " or ".join(str(width) for width in sorted(widths))


# ---------------------------------------------------------------------------
# What a repair changes: one link per cache, and a content type if one is missing
# ---------------------------------------------------------------------------


def _edits(book: zipfile.ZipFile, names: set[str], wrong: Sequence[tuple[_Definition, str | None]]) -> dict[str, bytes]:
    edits: dict[str, bytes] = {}
    for definition, own in wrong:
        assert own is not None and definition.relation_id is not None
        edits[definition.rels] = _relinked(book.read(definition.rels), definition, own)
    if edits:
        types = book.read("[Content_Types].xml") if "[Content_Types].xml" in names else None
        if types is None:
            raise PivotRepairError("the file has no [Content_Types].xml")
        added = _with_content_types(types, sorted({own for _, own in wrong if own is not None}))
        if added != types:
            edits["[Content_Types].xml"] = added
    return edits


def _relinked(rels: bytes, definition: _Definition, own: str) -> bytes:
    """The definition's links with only the Target of its rows link changed, character for character."""
    assert definition.relation_id is not None
    for match in re.finditer(rb"<(?:[\w.-]+:)?Relationship\b[^>]*>", rels):
        tag = match.group(0)
        if _attribute(tag, b"Id") != definition.relation_id.encode() or _attribute(tag, b"Type") != _RECORDS_TYPE.encode():
            continue
        old = _attribute(tag, b"Target") or b""
        folder = posixpath.dirname(definition.part)
        new = ("/" + own) if old.startswith(b"/") else posixpath.relpath(own, folder)
        changed = re.sub(rb"(\bTarget\s*=\s*)([\"'])[^\"']*\2", lambda found: found.group(1) + found.group(2) + _escaped(new) + found.group(2), tag, count=1)
        result = rels[: match.start()] + changed + rels[match.end() :]
        relinked = [relation for relation in _relations(result) if relation.get("Id") == definition.relation_id]
        if len(relinked) != 1 or _resolve(folder, relinked[0].get("Target", "")) != own:
            break
        return result
    raise PivotRepairError(f"{definition.rels}: its link to the cache's rows could not be rewritten")


def _with_content_types(types: bytes, parts: Sequence[str]) -> bytes:
    """`types` with an Override for each part of rows that has none. Unchanged when every one has one."""
    root = ElementTree.fromstring(types)
    declared = {element.get("PartName", "").lstrip("/").lower(): element.get("ContentType") for element in root if element.tag == f"{{{_CONTENT_TYPES}}}Override"}
    missing = []
    for part in parts:
        content = declared.get(part.lower())
        if content is None:
            missing.append(part)
        elif content != _RECORDS_CONTENT:
            raise PivotRepairError(f"[Content_Types].xml says {part} is {content!r}, not a part of pivot rows")
    if not missing:
        return types
    added = "".join(f'<Override PartName="/{_escaped(part).decode()}" ContentType="{_RECORDS_CONTENT}"/>' for part in missing).encode()
    end = types.rfind(b"</")
    if end < 0:
        raise PivotRepairError("[Content_Types].xml could not be added to")
    return types[:end] + added + types[end:]


def _attribute(tag: bytes, name: bytes) -> bytes | None:
    found = re.search(rb"\s" + name + rb"\s*=\s*([\"'])([^\"']*)\1", tag)
    return found.group(2) if found else None


def _escaped(text: str) -> bytes:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;").encode()


# ---------------------------------------------------------------------------
# Writing the repaired file
# ---------------------------------------------------------------------------


def repair(diagnosis: Diagnosis, target: str | Path) -> Path:
    """Write the workbook of `diagnosis`, repaired, to `target`, and return `target`.

    It is written to a temporary file beside `target`, checked, and only then renamed into place,
    so a failure part way leaves whatever was at `target` as it was. `target` may be the file itself.
    """
    if diagnosis.refusal is not None:
        raise PivotRepairError(f"{diagnosis.path}: not repaired, {diagnosis.refusal}")
    if not diagnosis.edits:
        raise PivotRepairError(f"{diagnosis.path}: has nothing to repair")
    target = Path(target)
    handle, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".repairing", dir=target.parent)
    os.close(handle)
    try:
        _write_copy(diagnosis.path, Path(temporary), diagnosis.edits)
        _check_copy(diagnosis, Path(temporary))
        shutil.copymode(diagnosis.path, temporary)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target


def _write_copy(source_path: Path, target_path: Path, edits: dict[str, bytes]) -> None:
    """Copy every entry of the zip in order, with its name, date, attributes and compression, swapping in `edits`."""
    with zipfile.ZipFile(source_path) as source, zipfile.ZipFile(target_path, "w") as target:
        target.comment = source.comment
        for item in source.infolist():
            copied = zipfile.ZipInfo(item.filename, item.date_time)
            copied.compress_type = item.compress_type
            copied.external_attr = item.external_attr
            copied.create_system = item.create_system
            copied.comment = item.comment
            if item.filename in edits:
                target.writestr(copied, edits[item.filename])
                continue
            with source.open(item) as data, target.open(copied, "w", force_zip64=item.file_size >= _ZIP64_FROM) as out:
                shutil.copyfileobj(data, out, _COPY_CHUNK)


def _check_copy(diagnosis: Diagnosis, written: Path) -> None:
    """Refuse a copy whose entries differ from the original's other than by the edits, or whose caches still disagree."""
    with zipfile.ZipFile(diagnosis.path) as source, zipfile.ZipFile(written) as copy:
        before, after = source.infolist(), copy.infolist()
        if [item.filename for item in before] != [item.filename for item in after]:
            raise PivotRepairError(f"{diagnosis.path}: the repaired copy does not hold the same parts in the same order")
        for old, new in zip(before, after, strict=True):
            if old.filename in diagnosis.edits:
                if copy.read(new) != diagnosis.edits[old.filename]:
                    raise PivotRepairError(f"{diagnosis.path}: {old.filename} was not written as repaired")
            elif (old.CRC, old.file_size) != (new.CRC, new.file_size):
                raise PivotRepairError(f"{diagnosis.path}: {old.filename} changed in the repaired copy")
    again = _read(written)
    if again.refusal is not None or again.edits or again.affected:
        raise PivotRepairError(f"{diagnosis.path}: the repaired copy still has caches linking to rows not their own")


# ---------------------------------------------------------------------------
# Part names
# ---------------------------------------------------------------------------


def _relations(rels: bytes) -> list[ElementTree.Element]:
    return [element for element in ElementTree.fromstring(rels) if element.tag == f"{{{_RELS}}}Relationship"]


def _resolve(folder: str, target: str) -> str:
    """A relationship's Target as a full name in the zip."""
    if target.startswith("/"):
        return target[1:]
    return posixpath.normpath(posixpath.join(folder, target))


def _rels_of(part: str) -> str:
    folder, name = posixpath.split(part)
    return posixpath.join(folder, "_rels", f"{name}.rels")


def _is_records_part(name: str) -> bool:
    return re.fullmatch(r"pivotCacheRecords\d*\.xml", posixpath.basename(name)) is not None


def _numbered_rows(definition: str) -> str | None:
    """The part of rows numbered like the definition: pivotCacheDefinition3.xml and pivotCacheRecords3.xml."""
    folder, name = posixpath.split(definition)
    found = re.fullmatch(r"pivotCacheDefinition(\d+)\.xml", name)
    return posixpath.join(folder, f"pivotCacheRecords{found.group(1)}.xml") if found else None


def _number_order(name: str) -> tuple[str, int, str]:
    found = re.search(r"(\d+)\.xml$", name)
    return (posixpath.dirname(name), int(found.group(1)) if found else -1, name)

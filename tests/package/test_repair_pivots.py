"""``dantron-etl repair-pivots``: find workbooks whose pivot caches link to another cache's rows, and repair them.

openpyxl, saving a workbook of several pivot caches, links every cache to the first cache's rows
while each cache's own rows stay in the file. The broken files here are made that way: a correct
workbook is built, opened in openpyxl and saved, as this library did before 0.20.3. Others are made
by editing a file's parts directly, for the shapes openpyxl does not produce.

The rules pinned here, each with its mirror:

- A cache's own rows are the part numbered like it, when that part holds as many rows as the cache
  says, each with one value per field it holds. A field the spreadsheet derives (databaseField="0",
  a date grouping) holds no value. Its mirror: a part with the right number of rows but the wrong
  number of values does not fit.
- Parts of rows with the same bytes say nothing about which cache they belong to: only the
  lowest-numbered of them may be matched, and only to the cache of its number. Any other cache
  only a copy fits is refused, "cannot be repaired without --rebuild-on-open", and rebuilt with the
  flag. That covers a later cache whose shape matches the first's, and two caches that truly hold
  the same rows. Its mirror: parts of one checksum and size but other bytes are not copies, a copy
  under another name is still one, and a file whose parts all differ is repaired byte for byte as
  0.20.4 repaired it.
- When the numbering does not fit, the one part that does is used. Its mirror: when two parts fit,
  or none does, the file is refused, named, and left byte for byte as it was. A cache that links,
  alone, to rows that fit while the part numbered like it fits too is refused as well.
- A cache that keeps no rows (saveData="0") is fine as it is.
- A repair changes only each wrong cache's link, keeping an absolute or relative Target as it was,
  and adds a content type only when the part has none. Every other part keeps its bytes, its place
  in the zip and its compression. Read back, in openpyxl and by reading the XML, each cache has its
  own rows.
- A correct workbook is reported fine and never rewritten, by --in-place or --out.
- --check changes nothing and exits 0 when no workbook is affected, 1 when one is, 2 when a file
  cannot be read.
- --in-place replaces a file only once its repaired copy is written and checked: a failure part
  way leaves the original and no temporary file. A copy that differs in any other part is refused.
- --out never replaces a copy already there unless --overwrite, nor the workbook itself, and keeps a
  file's subfolder below the folder named. Exactly one of --check, --out and --in-place.

--rebuild-on-open, for the files where openpyxl wrote the first cache's rows into every part (shape
A: four caches, all four parts the same; shape B: two caches, no part fits the second):

- A cache no part of rows fits is set to rebuild: saveData="0", refreshOnLoad="1", no r:id, and its
  link to rows removed (its links part too, when nothing else is in it). Only its opening tag
  changes; recordCount stays, as openpyxl writes it. Its mirror: a cache that can be relinked is
  relinked, in the same file, and a file that needs only relinking is repaired to the same bytes.
- The part of rows it linked to is left out, with its content type, only when nothing links to it
  any more. Its mirror: a part another cache still reads is kept, and so are its content type and
  every other part, byte for byte, in order, with its compression.
- Every such cache must read a tab of the workbook, or a name defined in it. A connection, a
  consolidation, another workbook, a missing tab or name refuse the file untouched, naming it, even
  when the other caches could be rebuilt. Its mirror: a defined name is rebuilt from.
- A file where a cache's rows could be in two places is refused untouched even with the flag.
- Without the flag, a file whose rows are gone is refused as before, and nothing says "rebuild".
- --check with the flag says what it would do, and changes nothing. The note that a pivot's cells
  keep their last values until a spreadsheet refreshes it is printed only when a cache is rebuilt.
- The check before the rename refuses a copy where a rebuilt cache keeps rows, is not refreshed on
  open, still names or links to rows, reads a tab no longer there, or where a part left out is
  still linked to. Read back in openpyxl, every rebuilt file loads, each rebuilt cache with no rows.
"""

import copy
import io
import os
import re
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from xml.etree import ElementTree

import openpyxl
import pytest

from dantron_etl import repair_pivots
from dantron_etl.cli import main
from dantron_etl.repair_pivots import diagnose

FIXTURE = Path(__file__).parent.parent / "fixtures" / "pivot_saved_by_excel.xlsx"

_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_TYPES = "application/vnd.openxmlformats-officedocument.spreadsheetml"
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REGION = (4, 6, 8)  # North, South, East in the fixture's shared strings
_PRODUCT = (5, 7)  # Widget, Gadget
_QUARTERS = (
    b'<cacheField name="Quarters" numFmtId="0" databaseField="0"><fieldGroup base="0">'
    b'<rangePr groupBy="quarters" startDate="2026-01-05T00:00:00" endDate="2026-04-01T00:00:00"/>'
    b'<groupItems count="6"><s v="&lt;2026-01-05"/><s v="Qtr1"/><s v="Qtr2"/><s v="Qtr3"/><s v="Qtr4"/><s v="&gt;2026-04-01"/></groupItems>'
    b"</fieldGroup></cacheField>"
)


@dataclass(frozen=True)
class Cache:
    """One pivot cache of a test workbook: the tab it reads and how many rows it keeps."""

    sheet: str
    rows: int
    refresh_on_load: bool = False
    derived_field: bool = False
    save_data: bool = True


def build(path: Path, caches: list[Cache]) -> Path:
    """A correct workbook from the fixture: one data tab per sheet named, one Pivot tab per cache.

    Cache k is pivotCacheDefinitionk.xml, read by tab Pivotk, and its rows are pivotCacheRecordsk.xml.
    The last value of each row is k * 1000 + its row number, so each cache's rows can be told apart.
    """
    with zipfile.ZipFile(FIXTURE) as source:
        parts = {name: source.read(name) for name in source.namelist()}
    head, _, rest = parts["xl/worksheets/sheet1.xml"].partition(b'<row r="2" ')
    tail = rest[rest.index(b"</sheetData>") :]
    records_xml = parts["xl/pivotCache/pivotCacheRecords1.xml"]
    records_head = records_xml[: records_xml.index(b"<r>")]
    kept = ("_rels/.rels", "xl/theme/theme1.xml", "xl/styles.xml", "xl/sharedStrings.xml", "docProps/core.xml", "docProps/app.xml")
    out = {name: parts[name] for name in kept}
    tabs: list[tuple[str, str]] = []
    overrides, workbook_rels, caches_xml = [], [], []
    for sheet in dict.fromkeys(cache.sheet for cache in caches):
        count = max(cache.rows for cache in caches if cache.sheet == sheet)
        part = f"sheet{len(tabs) + 1}.xml"
        rows = "".join(
            f'<row r="{i + 2}" spans="1:4"><c r="A{i + 2}" s="1"><v>{46027 + i % 90}</v></c><c r="B{i + 2}" t="s"><v>{_REGION[i % 3]}</v></c>'
            f'<c r="C{i + 2}" t="s"><v>{_PRODUCT[i % 2]}</v></c><c r="D{i + 2}" s="2"><v>{1234.56 + i}</v></c></row>'
            for i in range(count)
        )
        out[f"xl/worksheets/{part}"] = head.replace(b'<dimension ref="A1:D21"/>', f'<dimension ref="A1:D{count + 1}"/>'.encode()) + rows.encode() + tail
        tabs.append((sheet, part))
        overrides.append(f'<Override PartName="/xl/worksheets/{part}" ContentType="{_TYPES}.worksheet+xml"/>')
    for k, cache in enumerate(caches, 1):
        part = f"sheet{len(tabs) + 1}.xml"
        tabs.append((f"Pivot{k}", part))
        out[f"xl/worksheets/{part}"] = parts["xl/worksheets/sheet2.xml"].replace(b' tabSelected="1"', b"")
        out[f"xl/worksheets/_rels/{part}.rels"] = parts["xl/worksheets/_rels/sheet2.xml.rels"].replace(b"pivotTable1.xml", f"pivotTable{k}.xml".encode())
        table = parts["xl/pivotTables/pivotTable1.xml"].replace(b'cacheId="6"', f'cacheId="{10 + k}"'.encode())
        table = table.replace(b'name="PivotTable1"', f'name="PivotTable{k}"'.encode())
        if cache.derived_field:
            table = table.replace(b'<pivotFields count="4">', b'<pivotFields count="5">')
            table = table.replace(b"</pivotFields>", b'<pivotField showAll="0" defaultSubtotal="0"/></pivotFields>')
        out[f"xl/pivotTables/pivotTable{k}.xml"] = table
        out[f"xl/pivotTables/_rels/pivotTable{k}.xml.rels"] = parts["xl/pivotTables/_rels/pivotTable1.xml.rels"].replace(
            b"pivotCacheDefinition1.xml", f"pivotCacheDefinition{k}.xml".encode()
        )
        overrides.append(
            f'<Override PartName="/xl/worksheets/{part}" ContentType="{_TYPES}.worksheet+xml"/>'
            f'<Override PartName="/xl/pivotTables/pivotTable{k}.xml" ContentType="{_TYPES}.pivotTable+xml"/>'
            f'<Override PartName="/xl/pivotCache/pivotCacheDefinition{k}.xml" ContentType="{_TYPES}.pivotCacheDefinition+xml"/>'
        )
        definition = parts["xl/pivotCache/pivotCacheDefinition1.xml"].replace(b'recordCount="20"', f'recordCount="{cache.rows}"'.encode())
        definition = definition.replace(b'refreshedDate="46357.689683680554"', f'refreshedDate="{46357 + k}.5"'.encode())
        definition = definition.replace(
            b'<worksheetSource ref="A1:D21" sheet="Data"/>', f'<worksheetSource ref="A1:D{cache.rows + 1}" sheet="{cache.sheet}"/>'.encode()
        )
        if not cache.refresh_on_load:
            definition = definition.replace(b' refreshOnLoad="1"', b"")
        if cache.derived_field:
            definition = definition.replace(b'<cacheFields count="4">', b'<cacheFields count="5">').replace(b"</cacheFields>", _QUARTERS + b"</cacheFields>")
        if cache.save_data:
            body = "".join(f'<r><x v="{i % 20}"/><x v="{i % 3}"/><x v="{i % 2}"/><n v="{k * 1000 + i}.25"/></r>' for i in range(cache.rows))
            out[f"xl/pivotCache/pivotCacheRecords{k}.xml"] = records_head.replace(b'count="20"', f'count="{cache.rows}"'.encode()) + body.encode() + b"</pivotCacheRecords>"
            out[f"xl/pivotCache/_rels/pivotCacheDefinition{k}.xml.rels"] = parts["xl/pivotCache/_rels/pivotCacheDefinition1.xml.rels"].replace(
                b"pivotCacheRecords1.xml", f"pivotCacheRecords{k}.xml".encode()
            )
            overrides.append(f'<Override PartName="/xl/pivotCache/pivotCacheRecords{k}.xml" ContentType="{_TYPES}.pivotCacheRecords+xml"/>')
        else:
            definition = definition.replace(b' r:id="rId1"', b' saveData="0"')
        out[f"xl/pivotCache/pivotCacheDefinition{k}.xml"] = definition
        caches_xml.append(f'<pivotCache cacheId="{10 + k}" r:id="rIdC{k}"/>')
        workbook_rels.append(f'<Relationship Id="rIdC{k}" Type="{_REL}/pivotCacheDefinition" Target="pivotCache/pivotCacheDefinition{k}.xml"/>')
    sheets = "".join(f'<sheet name="{name}" sheetId="{i}" r:id="rIdS{i}"/>' for i, (name, _) in enumerate(tabs, 1))
    workbook = re.sub(rb"<sheets>.*</sheets>", f"<sheets>{sheets}</sheets>".encode(), parts["xl/workbook.xml"]).replace(b'activeTab="1"', b'activeTab="0"')
    out["xl/workbook.xml"] = re.sub(rb"<pivotCaches>.*</pivotCaches>", f"<pivotCaches>{''.join(caches_xml)}</pivotCaches>".encode(), workbook)
    workbook_rels += [f'<Relationship Id="rIdS{i}" Type="{_REL}/worksheet" Target="worksheets/{part}"/>' for i, (_, part) in enumerate(tabs, 1)]
    workbook_rels += [
        f'<Relationship Id="rIdX{i}" Type="{_REL}/{kind}" Target="{target}"/>'
        for i, (kind, target) in enumerate([("sharedStrings", "sharedStrings.xml"), ("styles", "styles.xml"), ("theme", "theme/theme1.xml")])
    ]
    out["xl/_rels/workbook.xml.rels"] = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(workbook_rels).encode()
        + b"</Relationships>"
    )
    types = re.sub(rb'<Override PartName="/xl/(worksheets/|pivot)[^"]*"[^>]*/>', b"", parts["[Content_Types].xml"])
    made = io.BytesIO()
    with zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as target:
        target.writestr("[Content_Types].xml", types.replace(b"</Types>", "".join(overrides).encode() + b"</Types>"))
        for name, data in out.items():
            target.writestr(name, data)
    path.write_bytes(made.getvalue())
    return path


def saved_by_openpyxl(tmp_path: Path, caches: list[Cache], name: str = "broken.xlsx") -> Path:
    """A correct workbook, opened in openpyxl and saved: every cache now links to the first one's rows."""
    good = build(tmp_path / f"good_{name}", caches)
    book = openpyxl.load_workbook(good)
    broken = tmp_path / name
    book.save(broken)
    book.close()
    return broken


def parts_of(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as book:
        return {item.filename: book.read(item) for item in book.infolist()}


def rezip(path: Path, changes: dict[str, bytes | None], target: Path | None = None, *, stored: tuple[str, ...] = ()) -> Path:
    """`path`'s zip with some parts replaced, added (at the end) or, with None, removed; `stored` parts uncompressed."""
    parts = parts_of(path)
    for name, data in changes.items():
        if data is None:
            parts.pop(name, None)
        else:
            parts[name] = data
    made = io.BytesIO()
    with zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as out:
        for name, data in parts.items():
            out.writestr(name, data, zipfile.ZIP_STORED if name in stored else zipfile.ZIP_DEFLATED)
    target = target or path
    target.write_bytes(made.getvalue())
    return target


def call(argv: list[str]) -> int:
    try:
        return main(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else 1


def rels(number: int) -> str:
    return f"xl/pivotCache/_rels/pivotCacheDefinition{number}.xml.rels"


def linked_rows(path: Path) -> dict[str, str]:
    """Each definition's rows part, found by reading the XML alone: no code under test, no openpyxl."""
    found = {}
    with zipfile.ZipFile(path) as book:
        for name in book.namelist():
            match = re.fullmatch(r"xl/pivotCache/_rels/(pivotCacheDefinition\d+\.xml)\.rels", name)
            if match:
                for relation in ElementTree.fromstring(book.read(name)):
                    if relation.get("Type", "").endswith("/pivotCacheRecords"):
                        target = relation.get("Target", "")
                        found[f"xl/pivotCache/{match.group(1)}"] = target[1:] if target.startswith("/") else f"xl/pivotCache/{target}"
    return found


def assert_each_cache_reads_its_own_rows(path: Path, caches: list[Cache]) -> None:
    """Checked twice: by reading the XML, and in openpyxl, the reader that made the fault."""
    links = linked_rows(path)
    with zipfile.ZipFile(path) as book:
        names = set(book.namelist())
        seen = set()
        for definition, part in links.items():
            assert part in names, f"{definition} links to {part}, which is not in the file"
            root = ElementTree.fromstring(book.read(definition))
            rows = ElementTree.fromstring(book.read(part)).findall(f"{_MAIN}r")
            assert len(rows) == int(root.get("recordCount", "-1")), f"{definition} reads {part}, of another row count"
            owners = {int(float(row.findall(f"{_MAIN}n")[-1].get("v", "0"))) // 1000 for row in rows}
            assert len(owners) == 1, f"{part} mixes the rows of caches {owners}"
            seen.add(part)
        assert len(seen) == len(links), "two caches link to one part of rows"
    book = openpyxl.load_workbook(path)
    try:
        for k, cache in enumerate(caches, 1):
            [pivot] = book[f"Pivot{k}"]._pivots
            if not cache.save_data:
                assert pivot.cache.records is None
                continue
            values = {[value.v for value in row._fields if type(value).__name__ == "Number"][-1] for row in pivot.cache.records.r}
            assert values == {k * 1000 + i + 0.25 for i in range(cache.rows)}, f"Pivot{k} reads another cache's rows"
    finally:
        book.close()


# ---------------------------------------------------------------------------
# The shapes a consumer found, broken by openpyxl's save and repaired
# ---------------------------------------------------------------------------

SHAPES = {
    "two caches over one tab, different ranges": [Cache("North", 12), Cache("North", 5)],
    "two caches over two tabs": [Cache("North", 8), Cache("South", 6)],
    "four caches over two tabs, some refreshed on open": [
        Cache("North", 12),
        Cache("North", 5, refresh_on_load=True),
        Cache("South", 7, refresh_on_load=True),
        Cache("South", 3),
    ],
    "a cache with a grouped date field": [Cache("North", 9, derived_field=True), Cache("South", 4)],
    "a cache that keeps no rows between two that do": [Cache("North", 6), Cache("North", 4, save_data=False), Cache("South", 5)],
    "two caches of the same shape": [Cache("North", 6), Cache("South", 6)],
}


class TestTheShapesFound:
    @pytest.mark.parametrize("shape", SHAPES)
    def test_openpyxls_save_is_found_and_listed_cache_by_cache(self, shape: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        caches = SHAPES[shape]
        broken = saved_by_openpyxl(tmp_path, caches)
        before = broken.read_bytes()
        assert call(["repair-pivots", "--check", str(broken)]) == 1
        printed = capsys.readouterr().out
        for k, cache in enumerate(caches, 1):
            if not cache.save_data:
                assert f"pivotCacheDefinition{k}.xml keeps no rows in the file; fine as it is" in printed
                continue
            assert f"pivotCacheDefinition{k}.xml links to xl/pivotCache/pivotCacheRecords1.xml" in printed
            if k > 1:
                assert f"its own is xl/pivotCache/pivotCacheRecords{k}.xml" in printed
        assert broken.read_bytes() == before, "--check changed the file"

    @pytest.mark.parametrize("shape", SHAPES)
    def test_the_repaired_copy_reads_each_caches_own_rows(self, shape: str, tmp_path: Path) -> None:
        caches = SHAPES[shape]
        broken = saved_by_openpyxl(tmp_path, caches)
        with pytest.raises(AssertionError):
            assert_each_cache_reads_its_own_rows(broken, caches)
        assert call(["repair-pivots", str(broken), "--out", str(tmp_path / "repaired")]) == 0
        assert_each_cache_reads_its_own_rows(tmp_path / "repaired" / "broken.xlsx", caches)
        assert call(["repair-pivots", "--check", str(tmp_path / "repaired")]) == 0

    @pytest.mark.parametrize("shape", SHAPES)
    def test_only_the_wrong_links_change_and_every_other_part_keeps_its_bytes_place_and_compression(self, shape: str, tmp_path: Path) -> None:
        caches = SHAPES[shape]
        broken = rezip(saved_by_openpyxl(tmp_path, caches), {}, stored=("docProps/app.xml", "xl/styles.xml"))
        original = tmp_path / "original.xlsx"
        original.write_bytes(broken.read_bytes())
        assert call(["repair-pivots", str(broken), "--in-place"]) == 0
        wrong = {rels(k) for k, cache in enumerate(caches, 1) if cache.save_data and k > 1}
        old, new = parts_of(original), parts_of(broken)
        assert list(old) == list(new), "the parts are not in the same order"
        changed = {name for name in old if old[name] != new[name]}
        assert changed == wrong
        for name in wrong:
            assert re.sub(rb'pivotCacheRecords\d+\.xml', b"", old[name]) == re.sub(rb'pivotCacheRecords\d+\.xml', b"", new[name])
        with zipfile.ZipFile(original) as a, zipfile.ZipFile(broken) as b:
            assert [item.compress_type for item in a.infolist()] == [item.compress_type for item in b.infolist()]
            assert zipfile.ZIP_STORED in {item.compress_type for item in b.infolist()}


# ---------------------------------------------------------------------------
# How a cache's own rows are found, and when the file is refused instead
# ---------------------------------------------------------------------------


def renamed_rows(path: Path, numbers: dict[int, int], link_all_to: int | None = None) -> Path:
    """`path` with pivotCacheRecords{old}.xml renamed to pivotCacheRecords{new}.xml, and every link to `link_all_to`."""
    parts = parts_of(path)
    changes: dict[str, bytes | None] = {}
    for old, new in numbers.items():
        changes[f"xl/pivotCache/pivotCacheRecords{old}.xml"] = None
        changes[f"xl/pivotCache/pivotCacheRecords{new}.xml"] = parts[f"xl/pivotCache/pivotCacheRecords{old}.xml"]
    types = parts["[Content_Types].xml"]
    for old, new in numbers.items():
        types = types.replace(f"pivotCacheRecords{old}.xml".encode(), f"pivotCacheRecords{new}.xml#".encode())
    changes["[Content_Types].xml"] = types.replace(b".xml#", b".xml")
    for number in range(1, 10):
        if rels(number) in parts:
            target = link_all_to if link_all_to is not None else numbers.get(number, number)
            changes[rels(number)] = re.sub(rb"pivotCacheRecords\d+\.xml", f"pivotCacheRecords{target}.xml".encode(), parts[rels(number)])
    return rezip(path, changes)


class TestFindingTheOwnRows:
    def test_the_numbering_decides_when_it_fits(self, tmp_path: Path) -> None:
        caches = [Cache("North", 6), Cache("South", 6)]
        diagnosis = diagnose(saved_by_openpyxl(tmp_path, caches))
        assert diagnosis.refusal is None
        assert [cache.own for cache in diagnosis.caches] == ["xl/pivotCache/pivotCacheRecords1.xml", "xl/pivotCache/pivotCacheRecords2.xml"]

    def test_when_nothing_is_numbered_alike_the_one_part_that_fits_is_used(self, tmp_path: Path) -> None:
        caches = [Cache("North", 12), Cache("South", 5)]
        broken = renamed_rows(saved_by_openpyxl(tmp_path, caches), {1: 7, 2: 9}, link_all_to=7)
        assert call(["repair-pivots", str(broken), "--in-place"]) == 0
        assert linked_rows(broken) == {
            "xl/pivotCache/pivotCacheDefinition1.xml": "xl/pivotCache/pivotCacheRecords7.xml",
            "xl/pivotCache/pivotCacheDefinition2.xml": "xl/pivotCache/pivotCacheRecords9.xml",
        }
        assert_each_cache_reads_its_own_rows(broken, caches)

    def test_when_the_numbered_part_does_not_fit_the_one_that_does_is_used(self, tmp_path: Path) -> None:
        # The two parts of rows swap names: each cache's numbered part now holds the other's rows.
        caches = [Cache("North", 12), Cache("South", 5)]
        broken = saved_by_openpyxl(tmp_path, caches)
        parts = parts_of(broken)
        one, two = (parts[f"xl/pivotCache/pivotCacheRecords{n}.xml"] for n in (1, 2))
        rezip(broken, {"xl/pivotCache/pivotCacheRecords1.xml": two, "xl/pivotCache/pivotCacheRecords2.xml": one})
        assert call(["repair-pivots", str(broken), "--in-place"]) == 0
        assert linked_rows(broken) == {
            "xl/pivotCache/pivotCacheDefinition1.xml": "xl/pivotCache/pivotCacheRecords2.xml",
            "xl/pivotCache/pivotCacheDefinition2.xml": "xl/pivotCache/pivotCacheRecords1.xml",
        }
        assert_each_cache_reads_its_own_rows(broken, caches)

    def test_two_parts_that_both_fit_refuse_the_file_and_leave_it_as_it_was(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        broken = renamed_rows(saved_by_openpyxl(tmp_path, [Cache("North", 6), Cache("South", 6)]), {1: 7, 2: 9}, link_all_to=7)
        before = broken.read_bytes()
        assert call(["repair-pivots", str(broken), "--in-place"]) == 1
        printed = capsys.readouterr().out
        assert "cannot be repaired" in printed and "pivotCacheRecords7.xml and xl/pivotCache/pivotCacheRecords9.xml each hold that" in printed
        assert broken.read_bytes() == before
        assert call(["repair-pivots", "--check", str(broken)]) == 1

    def test_no_part_that_fits_refuses_the_file_naming_what_each_part_holds(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)])
        definition = parts_of(broken)["xl/pivotCache/pivotCacheDefinition2.xml"]
        rezip(broken, {"xl/pivotCache/pivotCacheDefinition2.xml": definition.replace(b'recordCount="5"', b'recordCount="99"')})
        before = broken.read_bytes()
        assert call(["repair-pivots", str(broken), "--out", str(tmp_path / "out")]) == 1
        printed = capsys.readouterr().out
        assert "pivotCacheDefinition2.xml needs 99 rows of 4 values, and no part of rows holds that" in printed
        assert "pivotCacheRecords2.xml holds 5 rows of 4 values" in printed
        assert broken.read_bytes() == before
        assert not (tmp_path / "out").exists()

    def test_rows_of_the_right_count_but_the_wrong_number_of_values_do_not_fit(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)])
        definition = parts_of(broken)["xl/pivotCache/pivotCacheDefinition2.xml"]
        # The Amount field marked derived: the cache now holds three values a row, its rows hold four.
        amount = re.search(rb'<cacheField name="Amount"[^>]*>', definition)
        assert amount is not None
        tag = re.sub(rb' databaseField="1"', b"", amount.group(0)).replace(b'name="Amount"', b'name="Amount" databaseField="0"')
        narrowed = definition.replace(amount.group(0), tag)
        assert narrowed != definition
        rezip(broken, {"xl/pivotCache/pivotCacheDefinition2.xml": narrowed})
        assert call(["repair-pivots", "--check", str(broken)]) == 1
        assert "needs 5 rows of 3 values, and no part of rows holds that" in capsys.readouterr().out
        assert diagnose(broken).refusal is not None

    def test_a_cache_alone_on_rows_that_fit_while_its_numbered_part_fits_too_is_refused(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        # Each cache links to the other's part, and both parts fit both caches: which is right cannot be told.
        good = build(tmp_path / "good.xlsx", [Cache("North", 6), Cache("South", 6)])
        crossed = rezip(good, {rels(1): parts_of(good)[rels(2)], rels(2): parts_of(good)[rels(1)]})
        before = crossed.read_bytes()
        assert call(["repair-pivots", "--check", str(crossed)]) == 1
        assert "but xl/pivotCache/pivotCacheRecords1.xml also holds 6 rows of 4 values" in capsys.readouterr().out
        assert call(["repair-pivots", str(crossed), "--in-place"]) == 1
        assert crossed.read_bytes() == before

    def test_crossed_links_whose_rows_differ_are_repaired(self, tmp_path: Path) -> None:
        # The mirror: the rows tell the caches apart, so each goes back to its own.
        caches = [Cache("North", 12), Cache("South", 5)]
        good = build(tmp_path / "good.xlsx", caches)
        crossed = rezip(good, {rels(1): parts_of(good)[rels(2)], rels(2): parts_of(good)[rels(1)]}, tmp_path / "crossed.xlsx")
        assert call(["repair-pivots", str(crossed), "--in-place"]) == 0
        assert parts_of(crossed) == parts_of(good)

    def test_two_caches_whose_only_fit_is_one_part_are_refused(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 6), Cache("South", 6)])
        rezip(broken, {"xl/pivotCache/pivotCacheRecords2.xml": None})
        assert call(["repair-pivots", "--check", str(broken)]) == 1
        assert "would all use xl/pivotCache/pivotCacheRecords1.xml" in capsys.readouterr().out

    def test_a_relative_link_stays_relative_and_an_absolute_one_absolute(self, tmp_path: Path) -> None:
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5), Cache("South", 3)])
        parts = parts_of(broken)
        assert b'Target="/xl/pivotCache/pivotCacheRecords1.xml"' in parts[rels(2)]
        relative = parts[rels(3)].replace(b'Target="/xl/pivotCache/pivotCacheRecords1.xml"', b"Target='pivotCacheRecords1.xml'")
        rezip(broken, {rels(3): relative})
        assert call(["repair-pivots", str(broken), "--in-place"]) == 0
        repaired = parts_of(broken)
        assert repaired[rels(2)] == parts[rels(2)].replace(b"pivotCacheRecords1.xml", b"pivotCacheRecords2.xml")
        assert repaired[rels(3)] == relative.replace(b"pivotCacheRecords1.xml", b"pivotCacheRecords3.xml")

    def test_a_part_of_rows_with_no_content_type_gets_one(self, tmp_path: Path) -> None:
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)])
        types = parts_of(broken)["[Content_Types].xml"]
        without = re.sub(rb'<Override PartName="/xl/pivotCache/pivotCacheRecords2.xml"[^>]*/>', b"", types)
        assert without != types
        rezip(broken, {"[Content_Types].xml": without})
        diagnosis = diagnose(broken)
        assert set(diagnosis.edits) == {rels(2), "[Content_Types].xml"}
        assert call(["repair-pivots", str(broken), "--in-place"]) == 0
        repaired = parts_of(broken)["[Content_Types].xml"]
        assert repaired.replace(f'<Override PartName="/xl/pivotCache/pivotCacheRecords2.xml" ContentType="{_TYPES}.pivotCacheRecords+xml"/>'.encode(), b"") == without

    def test_a_cache_that_keeps_no_rows_is_fine_as_it_is(self, tmp_path: Path) -> None:
        good = build(tmp_path / "good.xlsx", [Cache("North", 6, save_data=False), Cache("South", 4, save_data=False)])
        diagnosis = diagnose(good)
        assert not diagnosis.affected and not diagnosis.edits
        assert [cache.keeps_rows for cache in diagnosis.caches] == [False, False]

    def test_a_cache_that_keeps_no_rows_is_fine_even_with_a_stale_link(self, tmp_path: Path) -> None:
        # saveData="0" with its old link to the first cache's rows left in place: not a second user of those rows.
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 6), Cache("South", 6)])
        definition = parts_of(broken)["xl/pivotCache/pivotCacheDefinition2.xml"]
        rezip(broken, {"xl/pivotCache/pivotCacheDefinition2.xml": definition.replace(b"<pivotCacheDefinition ", b'<pivotCacheDefinition saveData="0" ', 1), "xl/pivotCache/pivotCacheRecords2.xml": None})
        assert call(["repair-pivots", "--check", str(broken)]) == 0


# ---------------------------------------------------------------------------
# A correct workbook is left alone
# ---------------------------------------------------------------------------


class TestACorrectWorkbook:
    @pytest.mark.parametrize("which", ["saved by a spreadsheet", "four caches, built correctly", "repaired already"])
    def test_is_reported_fine_and_never_rewritten(self, which: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        if which == "saved by a spreadsheet":
            path = tmp_path / "book.xlsx"
            path.write_bytes(FIXTURE.read_bytes())
        elif which == "four caches, built correctly":
            path = build(tmp_path / "book.xlsx", SHAPES["four caches over two tabs, some refreshed on open"])
        else:
            path = saved_by_openpyxl(tmp_path, SHAPES["two caches over two tabs"], name="book.xlsx")
            assert call(["repair-pivots", str(path), "--in-place"]) == 0
        before, modified = path.read_bytes(), path.stat().st_mtime_ns
        capsys.readouterr()
        assert call(["repair-pivots", "--check", str(path)]) == 0
        assert "0 to repair, 1 fine" in capsys.readouterr().out
        assert call(["repair-pivots", str(path), "--in-place"]) == 0
        assert call(["repair-pivots", str(path), "--out", str(tmp_path / "out")]) == 0
        assert path.read_bytes() == before and path.stat().st_mtime_ns == modified
        assert not (tmp_path / "out").exists()
        assert sorted(item.name for item in tmp_path.iterdir() if item.name.startswith(".")) == []

    def test_a_workbook_without_pivots_is_fine(self, tmp_path: Path) -> None:
        book = openpyxl.Workbook()
        book.active["A1"] = "Partner A"
        book.save(tmp_path / "plain.xlsx")
        assert call(["repair-pivots", "--check", str(tmp_path / "plain.xlsx")]) == 0


# ---------------------------------------------------------------------------
# --check and its exit status
# ---------------------------------------------------------------------------


class TestCheck:
    def test_a_folder_is_searched_with_its_subfolders_for_xlsx_and_xlsm(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        folder = tmp_path / "reports"
        (folder / "2026-01").mkdir(parents=True)
        saved_by_openpyxl(folder / "2026-01", [Cache("North", 12), Cache("South", 5)], name="pack.xlsm")
        build(folder / "fine.xlsx", [Cache("North", 6)])
        (folder / "~$pack.xlsx").write_bytes(b"lock")
        (folder / "notes.txt").write_bytes(b"not a workbook")
        before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
        assert call(["repair-pivots", "--check", str(folder)]) == 1
        printed = capsys.readouterr().out
        assert "pack.xlsm: pivot caches link to rows not their own" in printed
        assert "fine.xlsx:" not in printed and "~$" not in printed and "notes" not in printed
        assert "1 to repair, 2 fine" in printed
        assert before == {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}

    def test_exit_status_is_0_none_affected_1_some_2_unreadable(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        fine = build(tmp_path / "fine.xlsx", [Cache("North", 6), Cache("South", 4)])
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)])
        unreadable = tmp_path / "unreadable.xlsx"
        unreadable.write_bytes(b"this is not a zip")
        assert call(["repair-pivots", "--check", str(fine)]) == 0
        assert call(["repair-pivots", "--check", str(fine), str(broken)]) == 1
        assert call(["repair-pivots", "--check", str(fine), str(broken), str(unreadable)]) == 2
        assert call(["repair-pivots", "--check", str(tmp_path / "missing.xlsx")]) == 2
        assert call(["repair-pivots", "--check", str(tmp_path / "notes.csv")]) == 2
        printed = capsys.readouterr().out
        assert f"{unreadable}: cannot be read as a workbook" in printed
        assert "missing.xlsx: no such file" in printed and "notes.csv: not a .xlsx or .xlsm file" in printed

    @pytest.mark.parametrize(
        "arguments",
        [["book.xlsx"], ["--check", "--in-place", "book.xlsx"], ["--out", "out", "--in-place", "book.xlsx"], ["--check", "--out", "out", "book.xlsx"]],
    )
    def test_exactly_one_of_check_out_and_in_place(self, arguments: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)], name="book.xlsx")
        before = broken.read_bytes()
        assert call(["repair-pivots", *arguments]) == 2
        assert broken.read_bytes() == before and not (tmp_path / "out").exists()

    def test_overwrite_goes_with_out_only(self, tmp_path: Path) -> None:
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)])
        before = broken.read_bytes()
        assert call(["repair-pivots", str(broken), "--in-place", "--overwrite"]) == 2
        assert broken.read_bytes() == before


# ---------------------------------------------------------------------------
# --in-place: replaced only once the repaired copy is written and checked
# ---------------------------------------------------------------------------


class TestInPlace:
    @pytest.mark.parametrize("fails_in", ["copying a part", "checking the copy", "renaming it into place"])
    def test_a_failure_part_way_leaves_the_original_and_no_temporary_file(
        self, fails_in: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)])
        before = broken.read_bytes()
        listing = sorted(item.name for item in tmp_path.iterdir())
        calls = {"count": 0}

        def failing(*args: object, **kwargs: object) -> None:
            calls["count"] += 1
            raise OSError("disk full")

        if fails_in == "copying a part":
            real = repair_pivots.shutil.copyfileobj

            def copy_then_fail(*args: object, **kwargs: object) -> None:
                calls["count"] += 1
                if calls["count"] == 5:
                    raise OSError("disk full")
                real(*args, **kwargs)  # type: ignore[arg-type]

            monkeypatch.setattr(repair_pivots.shutil, "copyfileobj", copy_then_fail)
        elif fails_in == "checking the copy":
            monkeypatch.setattr(repair_pivots, "_check_copy", failing)
        else:
            monkeypatch.setattr(repair_pivots.os, "replace", failing)
        assert call(["repair-pivots", str(broken), "--in-place"]) == 1
        assert calls["count"] >= 1
        assert "not repaired" in capsys.readouterr().out
        assert broken.read_bytes() == before
        assert sorted(item.name for item in tmp_path.iterdir()) == listing

    def test_a_copy_that_differs_in_another_part_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)])
        before = broken.read_bytes()
        real = repair_pivots._write_copy

        def write_then_spoil(source: Path, target: Path, edits: dict[str, bytes]) -> None:
            real(source, target, {**edits, "docProps/app.xml": b"<Properties/>"})

        monkeypatch.setattr(repair_pivots, "_write_copy", write_then_spoil)
        with pytest.raises(repair_pivots.PivotRepairError, match="docProps/app.xml changed in the repaired copy"):
            repair_pivots.repair(diagnose(broken), broken)
        assert broken.read_bytes() == before

    def test_a_copy_whose_caches_still_disagree_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)])
        before = broken.read_bytes()
        diagnosis = diagnose(broken)
        unchanged = repair_pivots.Diagnosis(diagnosis.path, diagnosis.caches, None, {rels(2): parts_of(broken)[rels(2)]})
        with pytest.raises(repair_pivots.PivotRepairError, match="still has caches linking to rows not their own"):
            repair_pivots.repair(unchanged, broken)
        assert broken.read_bytes() == before
        assert [item.name for item in tmp_path.iterdir() if item.name.startswith(".")] == []

    def test_the_repaired_file_keeps_its_permissions(self, tmp_path: Path) -> None:
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)])
        broken.chmod(0o640)
        assert call(["repair-pivots", str(broken), "--in-place"]) == 0
        if os.name != "nt":  # Windows keeps no such permissions
            assert broken.stat().st_mode & 0o777 == 0o640


# ---------------------------------------------------------------------------
# --out: never replaces what is there unless told to
# ---------------------------------------------------------------------------


class TestOut:
    def test_a_copy_already_there_is_not_replaced_without_overwrite(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        caches = [Cache("North", 12), Cache("South", 5)]
        broken = saved_by_openpyxl(tmp_path, caches)
        out = tmp_path / "out"
        out.mkdir()
        (out / "broken.xlsx").write_bytes(b"an earlier copy")
        assert call(["repair-pivots", str(broken), "--out", str(out)]) == 1
        assert "is there already; add --overwrite to replace it" in capsys.readouterr().out
        assert (out / "broken.xlsx").read_bytes() == b"an earlier copy"
        assert call(["repair-pivots", str(broken), "--out", str(out), "--overwrite"]) == 0
        assert_each_cache_reads_its_own_rows(out / "broken.xlsx", caches)

    def test_out_never_replaces_the_workbook_itself(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        broken = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)])
        before = broken.read_bytes()
        assert call(["repair-pivots", str(broken), "--out", str(tmp_path), "--overwrite"]) == 1
        assert "use --in-place for that" in capsys.readouterr().out
        assert broken.read_bytes() == before

    def test_a_copy_keeps_its_subfolder_so_two_of_one_name_stay_apart(self, tmp_path: Path) -> None:
        folder = tmp_path / "reports"
        for month, caches in (("2026-01", [Cache("North", 12), Cache("South", 5)]), ("2026-02", [Cache("North", 7), Cache("South", 3)])):
            (folder / month).mkdir(parents=True)
            saved_by_openpyxl(folder / month, caches, name="pack.xlsx")
        assert call(["repair-pivots", str(folder), "--out", str(tmp_path / "out")]) == 0
        assert_each_cache_reads_its_own_rows(tmp_path / "out" / "2026-01" / "pack.xlsx", [Cache("North", 12), Cache("South", 5)])
        assert_each_cache_reads_its_own_rows(tmp_path / "out" / "2026-02" / "pack.xlsx", [Cache("North", 7), Cache("South", 3)])

    def test_two_files_named_alike_and_given_by_name_are_not_written_to_one_copy(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        paths = []
        for month in ("2026-01", "2026-02"):
            (tmp_path / month).mkdir()
            paths.append(str(saved_by_openpyxl(tmp_path / month, [Cache("North", 12), Cache("South", 5)], name="pack.xlsx")))
        assert call(["repair-pivots", *paths, "--out", str(tmp_path / "out")]) == 1
        assert "is written to" in capsys.readouterr().out
        assert [item.name for item in (tmp_path / "out").iterdir()] == ["pack.xlsx"]


# ---------------------------------------------------------------------------
# --rebuild-on-open: a cache whose own rows are gone is set to rebuild from its tab
# ---------------------------------------------------------------------------

_RECORDS = "xl/pivotCache/pivotCacheRecords{}.xml"
_DEFINITION = "xl/pivotCache/pivotCacheDefinition{}.xml"
SHAPE_A = [Cache("North", 12), Cache("North", 5), Cache("South", 7), Cache("South", 3)]
SHAPE_B = [Cache("North", 12), Cache("South", 5)]


def orphaned(tmp_path: Path, shape: str, name: str = "orphaned.xlsx") -> Path:
    """The files a consumer found, where every part of rows holds the first cache's rows.

    "A": four caches, each linked to the part numbered like it, all four parts the same bytes.
    "A, all linked to the first": the same, with every cache linked to the first part.
    "B": two caches saved by openpyxl, both linked to the first part, the second part a copy of it.
    """
    if shape == "B":
        broken = saved_by_openpyxl(tmp_path, SHAPE_B, name)
        return rezip(broken, {_RECORDS.format(2): parts_of(broken)[_RECORDS.format(1)]})
    good = build(tmp_path / f"good_{name}", SHAPE_A)
    parts = parts_of(good)
    changes: dict[str, bytes | None] = {_RECORDS.format(k): parts[_RECORDS.format(1)] for k in (2, 3, 4)}
    if shape == "A, all linked to the first":
        changes.update({rels(k): parts[rels(1)] for k in (2, 3, 4)})
    return rezip(good, changes, tmp_path / name)


def with_source(path: Path, number: int, source: bytes, defined: bytes = b"") -> Path:
    """`path` with cache `number` reading `source` (a whole cacheSource element), and `defined` names in the workbook."""
    parts = parts_of(path)
    definition = re.sub(rb"<cacheSource\b.*?</cacheSource>", lambda _: source, parts[_DEFINITION.format(number)], count=1, flags=re.S)
    changes: dict[str, bytes | None] = {_DEFINITION.format(number): definition}
    if defined:
        changes["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(b"</sheets>", b"</sheets><definedNames>" + defined + b"</definedNames>", 1)
    return rezip(path, changes)


def opening_tag(xml: bytes) -> tuple[bytes, bytes, bytes]:
    """A definition split around its opening tag: what is before it, the tag, and everything after it."""
    found = re.search(rb"<pivotCacheDefinition\b[^>]*>", xml)
    assert found is not None
    return xml[: found.start()], found.group(0), xml[found.end() :]


def assert_rebuilt(path: Path, original: dict[str, bytes], numbers: set[int]) -> None:
    """Each cache numbered set to rebuild, read from the XML alone: no rows kept, refreshed on open, no link to rows.

    Only its opening tag changed; cacheFields, sharedItems and fieldGroup keep their bytes.
    """
    parts = parts_of(path)
    for k in numbers:
        before, after = original[_DEFINITION.format(k)], parts[_DEFINITION.format(k)]
        old_head, _, old_body = opening_tag(before)
        new_head, _, new_body = opening_tag(after)
        assert (new_head, new_body) == (old_head, old_body), f"cache {k} changed outside its opening tag"
        old_root, new_root = ElementTree.fromstring(before), ElementTree.fromstring(after)
        assert (new_root.get("saveData"), new_root.get("refreshOnLoad")) == ("0", "1")
        assert f"{{{_REL}}}id" not in new_root.attrib
        assert new_root.get("recordCount") == old_root.get("recordCount"), "recordCount is kept"
        touched = {"saveData", "refreshOnLoad", f"{{{_REL}}}id"}
        assert {key: value for key, value in new_root.attrib.items() if key not in touched} == {
            key: value for key, value in old_root.attrib.items() if key not in touched
        }
        if rels(k) in parts:
            assert not [relation for relation in ElementTree.fromstring(parts[rels(k)]) if relation.get("Type", "").endswith("/pivotCacheRecords")]


def assert_reads_back(path: Path, caches: list[Cache], rebuilt: set[int]) -> None:
    """In openpyxl, and by reading the XML: each rebuilt cache keeps no rows, every other reads its own."""
    expected = [replace(cache, save_data=False) if k in rebuilt else cache for k, cache in enumerate(caches, 1)]
    assert_each_cache_reads_its_own_rows(path, expected)
    book = openpyxl.load_workbook(path)
    try:
        for k in rebuilt:
            [pivot] = book[f"Pivot{k}"]._pivots
            assert (pivot.cache.saveData, pivot.cache.refreshOnLoad, pivot.cache.records) == (False, True, None)
    finally:
        book.close()


REBUILT_SHAPES = {
    # shape: (caches, the caches rebuilt, the parts changed, the parts left out)
    "A": (
        SHAPE_A,
        {2, 3, 4},
        {_DEFINITION.format(k) for k in (2, 3, 4)} | {"[Content_Types].xml"},
        {rels(k) for k in (2, 3, 4)} | {_RECORDS.format(k) for k in (2, 3, 4)},
    ),
    "A, all linked to the first": (SHAPE_A, {2, 3, 4}, {_DEFINITION.format(k) for k in (2, 3, 4)}, {rels(k) for k in (2, 3, 4)}),
    "B": (SHAPE_B, {2}, {_DEFINITION.format(2)}, {rels(2)}),
}


class TestRebuildOnOpen:
    @pytest.mark.parametrize("shape", REBUILT_SHAPES)
    def test_without_the_flag_the_file_is_refused_and_left_as_it_was(self, shape: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        path = orphaned(tmp_path, shape)
        before = path.read_bytes()
        assert call(["repair-pivots", "--check", str(path)]) == 1
        printed = capsys.readouterr().out
        assert "cannot be repaired" in printed and "no part of rows holds that" in printed
        assert "rebuild" not in printed
        assert call(["repair-pivots", str(path), "--in-place"]) == 1
        assert path.read_bytes() == before
        assert diagnose(path) == diagnose(path, rebuild_on_open=False)
        assert all(cache.rebuild_from is None for cache in diagnose(path).caches)

    @pytest.mark.parametrize("shape", REBUILT_SHAPES)
    def test_each_cache_whose_rows_are_gone_is_set_to_rebuild_and_nothing_else_changes(
        self, shape: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        caches, rebuilt, changed, left_out = REBUILT_SHAPES[shape]
        path = rezip(orphaned(tmp_path, shape), {}, stored=("docProps/app.xml", "xl/styles.xml"))
        original = parts_of(path)
        with zipfile.ZipFile(path) as book:
            compression = {item.filename: item.compress_type for item in book.infolist()}
        assert call(["repair-pivots", str(path), "--in-place", "--rebuild-on-open"]) == 0
        printed = capsys.readouterr().out
        for k in rebuilt:
            cache = caches[k - 1]
            assert f"{_DEFINITION.format(k)}: set to rebuild from '{cache.sheet}'!A1:D{cache.rows + 1} when the file is opened" in printed
        assert "a program that reads the file without a spreadsheet sees those" in printed
        repaired = parts_of(path)
        assert list(repaired) == [name for name in original if name not in left_out], "the parts are not in the same order"
        assert {name for name in repaired if repaired[name] != original[name]} == changed
        expected_types = original["[Content_Types].xml"]
        for name in sorted(name for name in left_out if "Records" in name):
            expected_types = re.sub(rf'<Override PartName="/{re.escape(name)}"[^>]*/>'.encode(), b"", expected_types)
        assert repaired["[Content_Types].xml"] == expected_types
        with zipfile.ZipFile(path) as book:
            assert {item.filename: item.compress_type for item in book.infolist()} == {name: kind for name, kind in compression.items() if name not in left_out}
        assert_rebuilt(path, original, rebuilt)
        assert_reads_back(path, caches, rebuilt)
        assert call(["repair-pivots", "--check", str(path)]) == 0

    def test_a_part_of_rows_another_cache_still_reads_is_kept(self, tmp_path: Path) -> None:
        # Shape B: the rebuilt cache linked to the first cache's rows, which the first cache still reads.
        path = orphaned(tmp_path, "B")
        assert call(["repair-pivots", str(path), "--in-place", "--rebuild-on-open"]) == 0
        repaired = parts_of(path)
        assert _RECORDS.format(1) in repaired and _RECORDS.format(2) in repaired
        assert f'PartName="/{_RECORDS.format(1)}"'.encode() in repaired["[Content_Types].xml"]
        assert linked_rows(path) == {_DEFINITION.format(1): _RECORDS.format(1)}

    def test_a_part_of_rows_with_links_of_its_own_is_kept(self, tmp_path: Path) -> None:
        # Leaving it out would leave its links behind; it is kept, unread, as the file had it.
        path = orphaned(tmp_path, "A")
        own_links = "xl/pivotCache/_rels/pivotCacheRecords3.xml.rels"
        rezip(path, {own_links: b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'})
        original = parts_of(path)
        assert call(["repair-pivots", str(path), "--in-place", "--rebuild-on-open"]) == 0
        repaired = parts_of(path)
        assert repaired[_RECORDS.format(3)] == original[_RECORDS.format(3)] and own_links in repaired
        assert _RECORDS.format(2) not in repaired and _RECORDS.format(4) not in repaired
        assert f'PartName="/{_RECORDS.format(3)}"'.encode() in repaired["[Content_Types].xml"]
        assert_reads_back(path, SHAPE_A, {2, 3, 4})

    def test_the_other_links_of_a_rebuilt_cache_are_kept(self, tmp_path: Path) -> None:
        path = orphaned(tmp_path, "B")
        other = b'<Relationship Id="rId9" Type="http://example.com/relationships/note" Target="note.xml" TargetMode="External"/>'
        links = parts_of(path)[rels(2)].replace(b"</Relationships>", other + b"</Relationships>")
        rezip(path, {rels(2): links})
        assert call(["repair-pivots", str(path), "--in-place", "--rebuild-on-open"]) == 0
        assert parts_of(path)[rels(2)] == re.sub(rb"<Relationship [^>]*pivotCacheRecords[^>]*/>", b"", links)
        assert_reads_back(path, SHAPE_B, {2})

    def test_one_cache_relinked_and_one_rebuilt_in_one_file(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        caches = [Cache("North", 12), Cache("South", 5), Cache("South", 7)]
        broken = saved_by_openpyxl(tmp_path, caches)
        rezip(broken, {_RECORDS.format(3): parts_of(broken)[_RECORDS.format(1)]})
        original = parts_of(broken)
        assert call(["repair-pivots", str(broken), "--out", str(tmp_path / "out"), "--rebuild-on-open"]) == 0
        printed = capsys.readouterr().out
        assert f"{_DEFINITION.format(2)}: relinked to {_RECORDS.format(2)}" in printed
        assert f"{_DEFINITION.format(3)}: set to rebuild from 'South'!A1:D8 when the file is opened" in printed
        assert f"{_DEFINITION.format(1)}:" not in printed
        assert "1 repaired (1 of them by rebuilding caches on open)" in printed
        repaired = tmp_path / "out" / "broken.xlsx"
        assert linked_rows(repaired) == {_DEFINITION.format(1): _RECORDS.format(1), _DEFINITION.format(2): _RECORDS.format(2)}
        assert_rebuilt(repaired, original, {3})
        assert_reads_back(repaired, caches, {3})

    def test_a_file_that_needs_only_relinking_is_repaired_the_same_with_the_flag(self, tmp_path: Path) -> None:
        for shape, caches in SHAPES.items():
            folder = tmp_path / re.sub(r"\W+", "_", shape)
            folder.mkdir()
            plain = saved_by_openpyxl(folder, caches, "plain.xlsx")
            flagged = folder / "flagged.xlsx"
            flagged.write_bytes(plain.read_bytes())
            assert call(["repair-pivots", str(plain), "--in-place"]) == 0
            assert call(["repair-pivots", str(flagged), "--in-place", "--rebuild-on-open"]) == 0
            assert parts_of(plain) == parts_of(flagged), shape
            assert not diagnose(flagged, rebuild_on_open=True).affected

    def test_matches_what_openpyxl_writes_for_a_cache_that_keeps_no_rows(self, tmp_path: Path) -> None:
        # openpyxl's own cache without rows: saveData="0", refreshOnLoad="1", recordCount kept, no r:id,
        # no links part, and no part or content type for rows.
        made = build(tmp_path / "one.xlsx", [Cache("South", 5)])
        book = openpyxl.load_workbook(made)
        [pivot] = book["Pivot1"]._pivots
        pivot.cache.saveData, pivot.cache.refreshOnLoad, pivot.cache.records, pivot.cache.id = False, True, None, None
        book.save(tmp_path / "by_openpyxl.xlsx")
        book.close()
        theirs = parts_of(tmp_path / "by_openpyxl.xlsx")
        path = orphaned(tmp_path, "B")
        assert call(["repair-pivots", str(path), "--in-place", "--rebuild-on-open"]) == 0
        ours = parts_of(path)

        def root(xml: bytes) -> dict[str, str | None]:
            element = ElementTree.fromstring(xml)
            return {key: element.get(key) for key in ("saveData", "refreshOnLoad", "recordCount", f"{{{_REL}}}id")}

        expected = {"saveData": "0", "refreshOnLoad": "1", "recordCount": "5", f"{{{_REL}}}id": None}
        assert root(ours[_DEFINITION.format(2)]) == root(theirs[_DEFINITION.format(1)]) == expected
        assert rels(1) not in theirs and rels(2) not in ours
        assert not [name for name in theirs if "pivotCacheRecords" in name]
        assert b"pivotCacheRecords" not in theirs["[Content_Types].xml"]
        ours_children = [child.tag for child in ElementTree.fromstring(ours[_DEFINITION.format(2)])]
        assert ours_children == [child.tag for child in ElementTree.fromstring(theirs[_DEFINITION.format(1)])]

    def test_check_lists_what_the_flag_would_do_and_changes_nothing(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        folder = tmp_path / "reports"
        folder.mkdir()
        saved_by_openpyxl(folder, [Cache("North", 12), Cache("South", 5)], "relink.xlsx")
        orphaned(folder, "B", "gone.xlsx")
        with_source(orphaned(folder, "B", "connection.xlsx"), 2, b'<cacheSource type="external" connectionId="1"/>')
        build(folder / "fine.xlsx", [Cache("North", 6)])
        for made in folder.glob("good_*"):
            made.unlink()
        before = {path: path.read_bytes() for path in folder.rglob("*")}
        assert call(["repair-pivots", "--check", str(folder)]) == 1
        printed = capsys.readouterr().out
        assert "1 to repair, 1 fine, 2 cannot be repaired, 0 not readable" in printed
        assert "rebuild" not in printed
        assert call(["repair-pivots", "--check", "--rebuild-on-open", str(folder)]) == 1
        printed = capsys.readouterr().out
        assert "2 to repair (1 of them by rebuilding caches on open), 1 fine, 1 cannot be repaired, 0 not readable" in printed
        assert (
            "pivotCacheDefinition2.xml links to xl/pivotCache/pivotCacheRecords1.xml (2 caches link to it); its own rows are no longer"
            " in the file, so it is set to rebuild from 'South'!A1:D6 when the file is opened"
        ) in printed
        assert "connection.xlsx: pivot caches link to rows not their own, and it cannot be repaired" in printed
        assert "a program that reads the file without a spreadsheet sees those" in printed
        assert before == {path: path.read_bytes() for path in folder.rglob("*")}

    def test_the_note_is_printed_only_when_a_cache_is_rebuilt(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        relink = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 5)])
        assert call(["repair-pivots", "--check", "--rebuild-on-open", str(relink)]) == 1
        assert call(["repair-pivots", str(relink), "--in-place", "--rebuild-on-open"]) == 0
        printed = capsys.readouterr().out
        assert "rebuild from" not in printed and "without a spreadsheet" not in printed
        assert "1 repaired (0 of them by rebuilding caches on open)" in printed


SOURCES = {
    # what the cache reads: (its cacheSource, defined names, what the refusal names)
    "a connection": (b'<cacheSource type="external" connectionId="1"/>', b"", 'reads from outside the workbook (cacheSource type="external", connection 1)'),
    "a consolidation of ranges": (
        b'<cacheSource type="consolidation"><consolidation><rangeSets count="1"><rangeSet ref="A1:D8" sheet="South"/></rangeSets></consolidation></cacheSource>',
        b"",
        'reads from outside the workbook (cacheSource type="consolidation")',
    ),
    "another workbook": (
        b'<cacheSource type="worksheet"><worksheetSource ref="A1:D8" sheet="South" r:id="rId2"/></cacheSource>',
        b"",
        "reads 'South'!A1:D8 in another workbook (link rId2)",
    ),
    "a tab not in the workbook": (
        b'<cacheSource type="worksheet"><worksheetSource ref="A1:D8" sheet="Gone"/></cacheSource>',
        b"",
        "reads the tab 'Gone', which is not in the workbook",
    ),
    "a name not defined": (
        b'<cacheSource type="worksheet"><worksheetSource name="SourceRange"/></cacheSource>',
        b"",
        "reads the name 'SourceRange', which is not defined in the workbook",
    ),
    "a name in another workbook": (
        b'<cacheSource type="worksheet"><worksheetSource name="SourceRange"/></cacheSource>',
        b'<definedName name="SourceRange">[1]South!$A$1:$D$8</definedName>',
        "reads the name 'SourceRange', which refers to [1]South!$A$1:$D$8, not to a range of this workbook",
    ),
    "a range on no tab": (b'<cacheSource type="worksheet"><worksheetSource ref="A1:D8"/></cacheSource>', b"", "does not say which tab and range it reads"),
    "no source at all": (b"", b"", "does not say where its rows come from"),
}


class TestRebuildOnlyFromTheFile:
    @pytest.mark.parametrize("source", SOURCES)
    def test_a_cache_that_reads_outside_the_file_refuses_the_file_untouched(self, source: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        # Shape A, with cache 3 reading something else: caches 2 and 4 could be rebuilt, the file is still refused.
        element, defined, named = SOURCES[source]
        path = with_source(orphaned(tmp_path, "A"), 3, element, defined)
        before = path.read_bytes()
        assert call(["repair-pivots", str(path), "--in-place", "--rebuild-on-open"]) == 1
        printed = capsys.readouterr().out
        assert f"{_DEFINITION.format(3)} has no rows left in the file, and it {named}" in printed
        assert "set to rebuild" not in printed
        assert path.read_bytes() == before
        assert [item.name for item in tmp_path.iterdir() if item.name.startswith(".")] == []
        assert all(cache.rebuild_from is None for cache in diagnose(path, rebuild_on_open=True).caches)

    def test_a_name_defined_in_the_workbook_is_rebuilt_from(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        element = b'<cacheSource type="worksheet"><worksheetSource name="SourceRange"/></cacheSource>'
        path = with_source(orphaned(tmp_path, "B"), 2, element, b'<definedName name="SourceRange">South!$A$1:$D$6</definedName>')
        original = parts_of(path)
        assert call(["repair-pivots", str(path), "--in-place", "--rebuild-on-open"]) == 0
        assert f"{_DEFINITION.format(2)}: set to rebuild from the name 'SourceRange' when the file is opened" in capsys.readouterr().out
        assert_rebuilt(path, original, {2})

    def test_a_tab_whose_name_has_an_apostrophe_is_written_as_a_spreadsheet_writes_it(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        path = orphaned(tmp_path, "B")
        parts = parts_of(path)
        workbook = parts["xl/workbook.xml"].replace(b'name="South"', b'name="Partner A&apos;s"')
        definition = parts[_DEFINITION.format(2)].replace(b'sheet="South"', b'sheet="Partner A&apos;s"')
        rezip(path, {"xl/workbook.xml": workbook, _DEFINITION.format(2): definition})
        assert call(["repair-pivots", "--check", "--rebuild-on-open", str(path)]) == 1
        assert "set to rebuild from 'Partner A''s'!A1:D6 when the file is opened" in capsys.readouterr().out


def ambiguous(tmp_path: Path, kind: str) -> tuple[Path, str]:
    """A file where cache 3's rows are gone, and caches 1 and 2 could each read one of two parts: with what the refusal says."""
    caches = [Cache("North", 6), Cache("South", 6), Cache("North", 4)]
    if kind == "crossed links between parts that both fit":
        good = build(tmp_path / "good.xlsx", caches)
        parts = parts_of(good)
        changes: dict[str, bytes | None] = {rels(1): parts[rels(2)], rels(2): parts[rels(1)], _RECORDS.format(3): parts[_RECORDS.format(1)]}
        return rezip(good, changes, tmp_path / "ambiguous.xlsx"), "also holds 6 rows of 4 values"
    broken = saved_by_openpyxl(tmp_path, caches, "ambiguous.xlsx")
    if kind == "two parts that both fit":
        path = renamed_rows(broken, {1: 7, 2: 8, 3: 9}, link_all_to=7)
        third = parts_of(path)[_DEFINITION.format(3)].replace(b'recordCount="4"', b'recordCount="99"')
        rezip(path, {_DEFINITION.format(3): third})
        return path, "each hold that; cannot tell which is its own"
    # The second part of rows removed, and the third cache asking for more rows than its part holds.
    third = parts_of(broken)[_DEFINITION.format(3)].replace(b'recordCount="4"', b'recordCount="99"')
    rezip(broken, {_RECORDS.format(2): None, _DEFINITION.format(3): third})
    return broken, f"would all use {_RECORDS.format(1)}"


class TestAmbiguousStaysRefused:
    @pytest.mark.parametrize("kind", ["crossed links between parts that both fit", "two parts that both fit", "two caches whose only fit is one part"])
    def test_refused_untouched_even_with_the_flag(self, kind: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        path, says = ambiguous(tmp_path, kind)
        before = path.read_bytes()
        diagnosis = diagnose(path, rebuild_on_open=True)
        assert diagnosis.refusal is not None and says in diagnosis.refusal
        assert "no part of rows holds that" in diagnosis.refusal, "the cache whose rows are gone is named too"
        assert all(cache.rebuild_from is None for cache in diagnosis.caches) and not diagnosis.edits
        assert call(["repair-pivots", "--check", "--rebuild-on-open", str(path)]) == 1
        assert "0 to repair (0 of them by rebuilding caches on open), 0 fine, 1 cannot be repaired" in capsys.readouterr().out
        assert call(["repair-pivots", str(path), "--in-place", "--rebuild-on-open"]) == 1
        assert call(["repair-pivots", str(path), "--out", str(tmp_path / "out"), "--rebuild-on-open"]) == 1
        assert path.read_bytes() == before and not (tmp_path / "out").exists()


# ---------------------------------------------------------------------------
# The check before the rename, for a cache set to rebuild
# ---------------------------------------------------------------------------


def spoiled(path: Path, how: str) -> tuple[repair_pivots.Diagnosis, str]:
    """Shape B's repair with one edit spoiled, as a fault in writing it would: with what the check says."""
    diagnosis = diagnose(path, rebuild_on_open=True)
    edits = dict(diagnosis.edits)
    definition = edits[_DEFINITION.format(2)]
    assert definition is not None
    not_set = "is not set to rebuild when the file is opened"
    if how == "not refreshed on open":
        edits[_DEFINITION.format(2)], says = definition.replace(b' refreshOnLoad="1"', b""), not_set
    elif how == "still keeps rows":
        edits[_DEFINITION.format(2)], says = definition.replace(b' saveData="0"', b""), not_set
    elif how == "still names its rows":
        edits[_DEFINITION.format(2)], says = definition.replace(b' saveData="0"', b' saveData="0" r:id="rId1"'), not_set
    elif how == "still links to rows":
        edits[rels(2)], says = parts_of(path)[rels(2)], not_set
    elif how == "reads a tab no longer there":
        edits["xl/workbook.xml"] = parts_of(path)["xl/workbook.xml"].replace(b'name="South"', b'name="Gone"')
        says = "does not read 'South'!A1:D6 in the repaired copy"
    else:
        edits[_RECORDS.format(1)], says = None, f"still links to {_RECORDS.format(1)}, which it leaves out"
    return repair_pivots.Diagnosis(diagnosis.path, diagnosis.caches, None, edits), says


class TestCheckOfARebuiltCopy:
    @pytest.mark.parametrize(
        "how", ["not refreshed on open", "still keeps rows", "still names its rows", "still links to rows", "reads a tab no longer there", "leaves out rows still read"]
    )
    def test_a_copy_not_set_to_rebuild_is_refused(self, how: str, tmp_path: Path) -> None:
        path = orphaned(tmp_path, "B")
        before = path.read_bytes()
        diagnosis, says = spoiled(path, how)
        with pytest.raises(repair_pivots.PivotRepairError, match=re.escape(says)):
            repair_pivots.repair(diagnosis, path)
        assert path.read_bytes() == before
        assert [item.name for item in tmp_path.iterdir() if item.name.startswith(".")] == []


# ---------------------------------------------------------------------------
# Parts of rows that are byte-for-byte copies of one another
# ---------------------------------------------------------------------------

# The second cache reads another tab but has as many rows and fields as the first, so a copy of the
# first cache's rows fits it. 0.20.4 relinked it there, and its pivot showed the first cache's figures.
COINCIDING = [Cache("North", 12), Cache("South", 12), Cache("South", 7), Cache("North", 3)]


def copied_rows(tmp_path: Path, caches: list[Cache], *, all_to_first: bool = False, name: str = "copies.xlsx") -> Path:
    """A correct workbook whose every part of rows is replaced by a copy of the first, each cache linked to its own number or to the first."""
    good = build(tmp_path / f"good_{name}", caches)
    parts = parts_of(good)
    changes: dict[str, bytes | None] = {_RECORDS.format(k): parts[_RECORDS.format(1)] for k in range(2, len(caches) + 1)}
    if all_to_first:
        changes.update({rels(k): parts[rels(1)] for k in range(2, len(caches) + 1)})
    return rezip(good, changes, tmp_path / name)


class TestCopiesOfRows:
    @pytest.mark.parametrize("all_to_first", [False, True], ids=["each linked to its number", "all linked to the first"])
    def test_a_copy_that_fits_another_cache_is_refused_without_the_flag(
        self, all_to_first: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = copied_rows(tmp_path, COINCIDING, all_to_first=all_to_first)
        before = path.read_bytes()
        diagnosis = diagnose(path)
        assert diagnosis.needs_rebuild_on_open and not diagnosis.edits
        assert [cache.own for cache in diagnosis.caches] == [_RECORDS.format(1), None, None, None]
        copies = " and ".join(_RECORDS.format(k) for k in range(1, 5))
        assert f"{_DEFINITION.format(2)} needs 12 rows of 4 values, and the parts that hold that are byte-for-byte copies of one another ({copies})" in diagnosis.refusal
        rebuildable = " and ".join(_DEFINITION.format(k) for k in (2, 3, 4))
        assert diagnosis.refusal.endswith(f"--rebuild-on-open can rebuild {rebuildable} from their tabs")
        assert call(["repair-pivots", "--check", str(path)]) == 1
        printed = capsys.readouterr().out
        assert "it cannot be repaired without --rebuild-on-open:" in printed
        assert "Looked at 1 workbook(s): 0 to repair, 0 fine, 0 cannot be repaired, 0 not readable, 1 cannot be repaired without --rebuild-on-open" in printed
        assert call(["repair-pivots", str(path), "--in-place"]) == 1
        assert "1 not repaired without --rebuild-on-open" in capsys.readouterr().out
        assert path.read_bytes() == before

    @pytest.mark.parametrize("all_to_first", [False, True], ids=["each linked to its number", "all linked to the first"])
    def test_with_the_flag_the_first_keeps_its_rows_and_the_others_are_rebuilt(
        self, all_to_first: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = copied_rows(tmp_path, COINCIDING, all_to_first=all_to_first)
        original = parts_of(path)
        assert call(["repair-pivots", str(path), "--in-place", "--rebuild-on-open"]) == 0
        printed = capsys.readouterr().out
        assert "relinked" not in printed
        assert f"{_DEFINITION.format(2)}: set to rebuild from 'South'!A1:D13 when the file is opened" in printed
        assert linked_rows(path) == {_DEFINITION.format(1): _RECORDS.format(1)}
        assert_rebuilt(path, original, {2, 3, 4})
        assert_reads_back(path, COINCIDING, {2, 3, 4})
        assert call(["repair-pivots", "--check", str(path)]) == 0

    def test_two_caches_that_truly_hold_the_same_rows_are_refused_then_rebuilt(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        # Same tab, same range, same fields, the same bytes of rows, each linked to its own part.
        caches = [Cache("North", 6), Cache("North", 6)]
        path = copied_rows(tmp_path, caches)
        before = path.read_bytes()
        assert call(["repair-pivots", "--check", str(path)]) == 1
        assert "cannot be repaired without --rebuild-on-open" in capsys.readouterr().out
        assert path.read_bytes() == before
        original = parts_of(path)
        assert call(["repair-pivots", str(path), "--in-place", "--rebuild-on-open"]) == 0
        assert f"{_DEFINITION.format(2)}: set to rebuild from 'North'!A1:D7 when the file is opened" in capsys.readouterr().out
        assert linked_rows(path) == {_DEFINITION.format(1): _RECORDS.format(1)}
        assert _RECORDS.format(2) not in parts_of(path), "the copy only the rebuilt cache read is left out"
        assert_rebuilt(path, original, {2})
        assert_reads_back(path, caches, {2})

    def test_only_the_lowest_numbered_copy_is_matched_and_only_to_the_cache_of_its_number(self, tmp_path: Path) -> None:
        # The copies are the second and third parts; the first part is the first cache's own.
        caches = [Cache("North", 5), Cache("South", 12), Cache("South", 12)]
        good = build(tmp_path / "good.xlsx", caches)
        path = rezip(good, {_RECORDS.format(3): parts_of(good)[_RECORDS.format(2)]}, tmp_path / "copies.xlsx")
        diagnosis = diagnose(path)
        assert [cache.own for cache in diagnosis.caches] == [_RECORDS.format(1), _RECORDS.format(2), None]
        assert diagnosis.needs_rebuild_on_open
        assert f"({_RECORDS.format(2)} and {_RECORDS.format(3)})" in diagnosis.refusal
        # The mirror: the third cache's copy is not matched to the second cache either, when the second links to it.
        crossed = rezip(path, {rels(2): parts_of(path)[rels(3)]}, tmp_path / "crossed.xlsx")
        assert diagnose(crossed).caches[1].own == _RECORDS.format(2)

    def test_a_copy_whose_cache_reads_outside_the_file_is_refused_without_naming_the_flag(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        path = with_source(copied_rows(tmp_path, [Cache("North", 6), Cache("North", 6)]), 2, b'<cacheSource type="external" connectionId="1"/>')
        diagnosis = diagnose(path)
        assert diagnosis.refusal is not None and not diagnosis.needs_rebuild_on_open
        assert "--rebuild-on-open can" not in diagnosis.refusal
        assert call(["repair-pivots", "--check", str(path)]) == 1
        assert "0 fine, 1 cannot be repaired, 0 not readable\n" in capsys.readouterr().out

    def test_a_copy_under_another_name_is_still_a_copy(self, tmp_path: Path) -> None:
        # The second cache links to a part named unlike a part of rows, holding the first cache's rows.
        path = copied_rows(tmp_path, COINCIDING[:2])
        parts = parts_of(path)
        other = "xl/pivotCache/otherRows.xml"
        types = parts["[Content_Types].xml"].replace(_RECORDS.format(2).encode(), other.encode())
        rezip(path, {_RECORDS.format(2): None, other: parts[_RECORDS.format(2)], rels(2): parts[rels(2)].replace(b"pivotCacheRecords2.xml", b"otherRows.xml"), "[Content_Types].xml": types})
        diagnosis = diagnose(path)
        assert diagnosis.needs_rebuild_on_open, diagnosis.refusal
        assert f"({_RECORDS.format(1)} and {other})" in (diagnosis.refusal or "")
        assert diagnosis.caches[0].own == _RECORDS.format(1), "the part numbered like the first cache stays its own"

    def test_parts_of_one_checksum_and_size_are_copies_only_when_their_bytes_are(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Every entry made to look alike by checksum and size: the bytes still tell the distinct ones apart.
        path = saved_by_openpyxl(tmp_path, [Cache("North", 12), Cache("South", 12)])
        real = zipfile.ZipFile.infolist

        def alike(self: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
            entries = [copy.copy(item) for item in real(self)]
            for item in entries:
                item.CRC, item.file_size = 0, 0
            return entries

        monkeypatch.setattr(zipfile.ZipFile, "infolist", alike)
        diagnosis = diagnose(path)
        assert diagnosis.refusal is None and [cache.own for cache in diagnosis.caches] == [_RECORDS.format(1), _RECORDS.format(2)]

    @pytest.mark.parametrize("shape", SHAPES)
    def test_distinct_rows_are_relinked_exactly_as_before(self, shape: str, tmp_path: Path) -> None:
        # Each wrong link's Target renumbered, and nothing else in the file changed, byte for byte.
        caches = SHAPES[shape]
        path = saved_by_openpyxl(tmp_path, caches)
        original = parts_of(path)
        with zipfile.ZipFile(path) as book:
            assert repair_pivots._Shapes(book, set(original)).copies == {}
        assert call(["repair-pivots", str(path), "--in-place"]) == 0
        expected = dict(original)
        for k, cache in enumerate(caches, 1):
            if cache.save_data and k > 1:
                expected[rels(k)] = original[rels(k)].replace(b"pivotCacheRecords1.xml", f"pivotCacheRecords{k}.xml".encode())
        assert parts_of(path) == expected

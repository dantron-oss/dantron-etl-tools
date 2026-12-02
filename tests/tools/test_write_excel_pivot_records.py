"""write_excel and the rows a template's pivot caches keep: never read, and written back byte for byte.

A pivot cache keeps a copy of every row it last read, often more than the rest of the workbook put
together. The step never needs those rows, so the template is opened from a copy that leaves them
out, and each cache's rows are put back into the saved file exactly as the template holds them.

The rules pinned here, each with its mirror:

- A pivot cache's saved rows are never turned into objects: not when the step checks the template,
  not when it writes it. Its mirror: a template without pivots is opened from its own file, as before.
- Each cache's rows are written back byte for byte, under the name and link the saved cache uses,
  also when the saved file numbers its caches in another order than the template did. Its mirror:
  a cache whose tab the step drops leaves no rows behind.
- Apart from those rows, the written workbook is the same, byte for byte, as when the rows are read
  and written again; read back, the rows are the same records either way. Checked for the pivot
  cases the other pivot tests write: a pivot on a rewritten tab, one left alone, filters cleared,
  a grouped field, a filled tab, a kept tab, and a cache two pivots share.
- The saved cache, its links and the file's content types agree: the cache's record count is the
  number of rows written back, and every part has its content type.
- A rerun gives the same bytes.
- How often the template is read in full, for every way a step uses one: once to write each
  workbook, and once for the checks when a check needs it.
"""

import io
import re
import zipfile
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import openpyxl
import polars as pl
import pytest

from dantron_etl.authoring import Ports, run_tool
from dantron_etl.tools import _workbook_file
from dantron_etl.tools.write_excel import WriteExcel

FIXTURE = Path(__file__).parent.parent / "fixtures" / "pivot_saved_by_excel.xlsx"

_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_TYPES = "application/vnd.openxmlformats-officedocument.spreadsheetml"
_REGION = (4, 6, 8)  # North, South, East in the fixture's shared strings
_PRODUCT = (5, 7)  # Widget, Gadget


def pivot_template(path: Path, *, caches: int = 2, records: int = 20, data_rows: int = 20, shared: int = 0, notes: bool = True) -> Path:
    """A template built from the fixture: a Data tab, one Pivot tab per cache, and a Notes tab.

    Each cache holds `records` rows of its own, so each cache's rows can be told apart. The template
    numbers its caches backwards (the first Pivot tab reads the last cache), so a save that numbers
    them in tab order renames every one. With `shared`, one more Pivot tab, the last, reads that cache too.
    """
    with zipfile.ZipFile(FIXTURE) as source:
        parts = {name: source.read(name) for name in source.namelist()}
    sheet, records_xml = parts["xl/worksheets/sheet1.xml"], parts["xl/pivotCache/pivotCacheRecords1.xml"]
    head, _, rest = sheet.partition(b'<row r="2" ')
    tail = rest[rest.index(b"</sheetData>") :]
    rows = []
    for index in range(data_rows):
        row = index + 2
        rows.append(
            f'<row r="{row}" spans="1:4"><c r="A{row}" s="1"><v>{46027 + index % 90}</v></c><c r="B{row}" t="s"><v>{_REGION[index % 3]}</v></c>'
            f'<c r="C{row}" t="s"><v>{_PRODUCT[index % 2]}</v></c><c r="D{row}" s="2"><v>{1234.56 + index % 97}</v></c></row>'
        )
    head = head.replace(b'<dimension ref="A1:D21"/>', f'<dimension ref="A1:D{data_rows + 1}"/>'.encode())
    out = {name: data for name, data in parts.items() if "pivot" not in name and name != "xl/worksheets/_rels/sheet2.xml.rels"}
    out["xl/worksheets/sheet1.xml"] = head + "".join(rows).encode() + tail
    records_head = records_xml[: records_xml.index(b"<r>")].replace(b'count="20"', f'count="{records}"'.encode())
    tabs = [("Data", "sheet1.xml")]
    caches_xml, workbook_rels, overrides = [], [], []
    pivots = caches + (1 if shared else 0)
    for number in range(1, pivots + 1):
        # Tab k reads cache (caches + 1 - k): the template numbers its caches backwards.
        cache = caches + 1 - number if number <= caches else shared
        sheet_name = f"sheet{number + 1}.xml"
        tabs.append((f"Pivot{number}", sheet_name))
        out[f"xl/worksheets/{sheet_name}"] = parts["xl/worksheets/sheet2.xml"].replace(b' tabSelected="1"', b"")
        out[f"xl/worksheets/_rels/{sheet_name}.rels"] = parts["xl/worksheets/_rels/sheet2.xml.rels"].replace(b"pivotTable1.xml", f"pivotTable{number}.xml".encode())
        out[f"xl/pivotTables/pivotTable{number}.xml"] = parts["xl/pivotTables/pivotTable1.xml"].replace(b'cacheId="6"', f'cacheId="{10 + cache}"'.encode()).replace(b'name="PivotTable1"', f'name="PivotTable{number}"'.encode())
        out[f"xl/pivotTables/_rels/pivotTable{number}.xml.rels"] = parts["xl/pivotTables/_rels/pivotTable1.xml.rels"].replace(b"pivotCacheDefinition1.xml", f"pivotCacheDefinition{cache}.xml".encode())
        overrides.append(f'<Override PartName="/xl/worksheets/{sheet_name}" ContentType="{_TYPES}.worksheet+xml"/><Override PartName="/xl/pivotTables/pivotTable{number}.xml" ContentType="{_TYPES}.pivotTable+xml"/>')
    for cache in range(1, caches + 1):
        body = "".join(
            f'<r><x v="{index % 20}"/><x v="{index % 3}"/><x v="{index % 2}"/><n v="{cache * 1000 + index % 97 + 0.25}"/></r>' for index in range(records)
        )
        out[f"xl/pivotCache/pivotCacheRecords{cache}.xml"] = records_head + body.encode() + b"</pivotCacheRecords>"
        # Each cache was refreshed at another moment: openpyxl writes two caches it reads as equal as one.
        definition = parts["xl/pivotCache/pivotCacheDefinition1.xml"].replace(b'recordCount="20"', f'recordCount="{records}"'.encode())
        definition = definition.replace(b'refreshedDate="46357.689683680554"', f'refreshedDate="{46357 + cache}.5"'.encode())
        out[f"xl/pivotCache/pivotCacheDefinition{cache}.xml"] = definition.replace(b'ref="A1:D21"', f'ref="A1:D{data_rows + 1}"'.encode())
        out[f"xl/pivotCache/_rels/pivotCacheDefinition{cache}.xml.rels"] = parts["xl/pivotCache/_rels/pivotCacheDefinition1.xml.rels"].replace(
            b"pivotCacheRecords1.xml", f"pivotCacheRecords{cache}.xml".encode()
        )
        caches_xml.append(f'<pivotCache cacheId="{10 + cache}" r:id="rIdC{cache}"/>')
        workbook_rels.append(f'<Relationship Id="rIdC{cache}" Type="{_REL}/pivotCacheDefinition" Target="pivotCache/pivotCacheDefinition{cache}.xml"/>')
        overrides.append(
            f'<Override PartName="/xl/pivotCache/pivotCacheDefinition{cache}.xml" ContentType="{_TYPES}.pivotCacheDefinition+xml"/>'
            f'<Override PartName="/xl/pivotCache/pivotCacheRecords{cache}.xml" ContentType="{_TYPES}.pivotCacheRecords+xml"/>'
        )
    if notes:
        name = f"sheet{len(tabs) + 1}.xml"
        tabs.append(("Notes", name))
        out[f"xl/worksheets/{name}"] = (
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b'<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Prepared for Partner A</t></is></c></row></sheetData></worksheet>'
        )
        overrides.append(f'<Override PartName="/xl/worksheets/{name}" ContentType="{_TYPES}.worksheet+xml"/>')
    sheets = "".join(f'<sheet name="{name}" sheetId="{index}" r:id="rIdS{index}"/>' for index, (name, _) in enumerate(tabs, 1))
    workbook = parts["xl/workbook.xml"]
    workbook = re.sub(rb"<sheets>.*</sheets>", f"<sheets>{sheets}</sheets>".encode(), workbook)
    out["xl/workbook.xml"] = re.sub(rb"<pivotCaches>.*</pivotCaches>", f"<pivotCaches>{''.join(caches_xml)}</pivotCaches>".encode(), workbook)
    workbook_rels += [f'<Relationship Id="rIdS{index}" Type="{_REL}/worksheet" Target="worksheets/{part}"/>' for index, (_, part) in enumerate(tabs, 1)]
    workbook_rels += [f'<Relationship Id="rIdX{index}" Type="{_REL}/{kind}" Target="{target}"/>' for index, (kind, target) in enumerate([("sharedStrings", "sharedStrings.xml"), ("styles", "styles.xml"), ("theme", "theme/theme1.xml")])]
    out["xl/_rels/workbook.xml.rels"] = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(workbook_rels).encode()
        + b"</Relationships>"
    )
    types = re.sub(rb'<Override PartName="/xl/(worksheets/sheet2|pivot[^"]*)"[^>]*/>', b"", parts["[Content_Types].xml"])
    out["[Content_Types].xml"] = types.replace(b"</Types>", "".join(overrides).encode() + b"</Types>")
    made = io.BytesIO()
    with zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as target:
        for name, data in out.items():
            target.writestr(name, data)
    path.write_bytes(made.getvalue())
    return path


def rows(count: int = 3) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "Date": [date(2026, 1, 1) + timedelta(days=index % 90) for index in range(count)],
            "Region": [("North", "South")[index % 2] for index in range(count)],
            "Product": [("Widget", "Gadget")[index % 2] for index in range(count)],
            "Amount": [1234.56 + index % 97 for index in range(count)],
        }
    )


def write(template: Path, out: Path, *, sheet: dict[str, Any] | None = None, frame: pl.DataFrame | None = None, **extra: Any) -> Ports:
    entry = {"port": "rows", "sheet": "Data", **(sheet or {})}
    config = {"path": str(out), "template": str(template), "overwrite": True, "sheets": [entry], **extra}
    return run_tool(WriteExcel(), Ports({"rows": rows() if frame is None else frame}), config)


# ---------------------------------------------------------------------------
# Reading the written file
# ---------------------------------------------------------------------------


def parts_of(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as book:
        return {name: book.read(name) for name in book.namelist()}


def is_rows(name: str) -> bool:
    return name.startswith("xl/pivotCache/pivotCacheRecords")


def cache_rows(parts: dict[str, bytes]) -> dict[str, str]:
    """Each saved cache definition, and the part it links to as its rows."""
    linked = {}
    for name in parts:
        if name.startswith("xl/pivotCache/pivotCacheDefinition"):
            rels = parts[name.replace("xl/pivotCache/", "xl/pivotCache/_rels/") + ".rels"]
            target = re.search(rb'Target="([^"]+)"', rels)
            assert target is not None
            linked[name] = target.group(1).decode().lstrip("/")
    return linked


def source_cache(definition: bytes) -> int:
    """Which template cache a saved definition came from: pivot_template marks each one's refresh date.
    The fixture's one cache is cache 1."""
    found = re.search(rb'refreshedDate="(\d+)\.5"', definition)
    return 1 if found is None else int(found.group(1)) - 46357


@pytest.fixture
def rows_read(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many pivot cache rows openpyxl turns into objects: each one is a Record read from the XML."""
    from openpyxl.pivot.record import Record

    count = [0]
    real = Record.from_tree.__func__  # type: ignore[attr-defined]

    def counted(cls: Any, node: Any) -> Any:
        count[0] += 1
        return real(cls, node)

    monkeypatch.setattr(Record, "from_tree", classmethod(counted))
    return count


class TestPivotRowsAreNeverRead:
    def test_the_counter_sees_rows_read_when_openpyxl_opens_the_template_itself(self, rows_read: list[int]) -> None:
        openpyxl.load_workbook(FIXTURE)
        # 20 rows, read again for each of the two tabs.
        assert rows_read[0] == 40, "the checks below would pass for a counter that counts nothing"

    @pytest.mark.parametrize("sheet", [{"template_tab": "fill", "clear": ["A2:D"]}, {}], ids=["filled", "replaced"])
    def test_checking_and_writing_a_template_reads_no_pivot_rows(self, tmp_path: Path, rows_read: list[int], sheet: dict[str, Any]) -> None:
        template = pivot_template(tmp_path / "t.xlsx", caches=3, records=50)
        write(template, tmp_path / "out.xlsx", sheet=sheet, pivots={"refresh_on_open": True})
        assert rows_read[0] == 0

    def test_saved_values_and_kept_tabs_read_no_pivot_rows(self, tmp_path: Path, rows_read: list[int]) -> None:
        template = pivot_template(tmp_path / "t.xlsx", caches=2, records=50)
        write(template, tmp_path / "out.xlsx", sheet={"sheet": "New"}, template_values_only=True)
        assert rows_read[0] == 0

    def test_a_template_linking_its_rows_by_full_name_reads_none_and_gives_them_back(self, tmp_path: Path, rows_read: list[int]) -> None:
        # pivot_template links each cache to its rows by a name relative to the cache; a file openpyxl
        # saved, such as one this step wrote, links them by their full name from the top of the file.
        first = tmp_path / "first.xlsx"
        write(pivot_template(tmp_path / "t.xlsx", caches=2, records=30), first, sheet={"sheet": "New"})
        assert all(rows_part.startswith("xl/") for rows_part in cache_rows(parts_of(first)).values())
        assert b'Target="/xl/pivotCache/pivotCacheRecords1.xml"' in parts_of(first)["xl/pivotCache/_rels/pivotCacheDefinition1.xml.rels"]
        again = tmp_path / "again.xlsx"
        write(first, again, sheet={"sheet": "Other"})
        assert rows_read[0] == 0
        given, saved = parts_of(first), parts_of(again)
        assert {name: saved[name] for name in saved if is_rows(name)} == {name: given[name] for name in given if is_rows(name)}

    def test_the_mirror_a_template_without_pivots_is_opened_from_its_own_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        plain = tmp_path / "plain.xlsx"
        book = openpyxl.Workbook()
        book.active.title = "Data"
        book.save(plain)
        opened: list[Any] = []
        real = openpyxl.load_workbook

        def counted(path: Any, *args: Any, **kwargs: Any) -> Any:
            opened.append(path)
            return real(path, *args, **kwargs)

        monkeypatch.setattr(openpyxl, "load_workbook", counted)
        write(plain, tmp_path / "out.xlsx", sheet={"template_tab": "fill", "clear": ["A2:D"]})
        assert opened and all(path == str(plain) for path in opened)


class TestRowsWrittenBackByteForByte:
    def test_each_caches_rows_go_back_under_the_name_its_saved_definition_links_to(self, tmp_path: Path) -> None:
        template = pivot_template(tmp_path / "t.xlsx", caches=3, records=40)
        out = tmp_path / "out.xlsx"
        write(template, out, pivots={"refresh_on_open": True})
        given, saved = parts_of(template), parts_of(out)
        linked = cache_rows(saved)
        assert sorted(linked) == [f"xl/pivotCache/pivotCacheDefinition{number}.xml" for number in (1, 2, 3)]
        renamed = 0
        for definition, rows_part in linked.items():
            source = source_cache(saved[definition])
            assert saved[rows_part] == given[f"xl/pivotCache/pivotCacheRecords{source}.xml"], f"{rows_part} is not cache {source}'s rows"
            renamed += rows_part != f"xl/pivotCache/pivotCacheRecords{source}.xml"
        assert renamed == 2, "the template numbers its caches backwards, so the save renames all but the middle one"

    def test_the_mirror_a_cache_whose_tab_is_dropped_leaves_no_rows_behind(self, tmp_path: Path) -> None:
        template = pivot_template(tmp_path / "t.xlsx", caches=3, records=40)
        out = tmp_path / "out.xlsx"
        write(template, out, sheet={"sheet": "New"}, keep_template_tabs=["Data", "Pivot1", "Pivot3"])
        given, saved = parts_of(template), parts_of(out)
        # Pivot2 reads cache 2, which no other tab reads.
        assert sorted(source_cache(saved[name]) for name in cache_rows(saved)) == [1, 3]
        assert given["xl/pivotCache/pivotCacheRecords2.xml"] not in [data for name, data in saved.items() if is_rows(name)]
        assert len([name for name in saved if is_rows(name)]) == 2

    def test_the_saved_cache_its_links_and_the_content_types_agree(self, tmp_path: Path) -> None:
        template = pivot_template(tmp_path / "t.xlsx", caches=2, records=30, shared=1)
        out = tmp_path / "out.xlsx"
        write(template, out, sheet={"template_tab": "fill", "clear": ["A2:D"]}, pivots={"refresh_on_open": True})
        saved = parts_of(out)
        types = saved["[Content_Types].xml"]
        for definition, rows_part in cache_rows(saved).items():
            assert rows_part in saved
            count = re.search(rb'<pivotCacheRecords[^>]* count="(\d+)"', saved[rows_part])
            recorded = re.search(rb'recordCount="(\d+)"', saved[definition])
            assert count is not None and recorded is not None
            assert int(count.group(1)) == int(recorded.group(1)) == saved[rows_part].count(b"<r>") == 30
            assert f'PartName="/{rows_part}" ContentType="{_TYPES}.pivotCacheRecords+xml"'.encode() in types
            assert f'PartName="/{definition}" ContentType="{_TYPES}.pivotCacheDefinition+xml"'.encode() in types

    def test_every_pivot_links_to_the_cache_it_reads_also_one_sharing_a_cache_saved_last(self, tmp_path: Path) -> None:
        # Pivot4 reads cache 1, as Pivot3 does; the save numbers cache 1 last.
        template = pivot_template(tmp_path / "t.xlsx", caches=3, records=10, shared=1)
        out = tmp_path / "out.xlsx"
        write(template, out, pivots={"refresh_on_open": True})
        saved = parts_of(out)
        workbook_links = {node.get("Id"): node.get("Target", "").lstrip("/").removeprefix("xl/") for node in ElementTree.fromstring(saved["xl/_rels/workbook.xml.rels"])}
        listed = {int(cache): workbook_links[link.decode()] for cache, link in re.findall(rb'cacheId="(\d+)" r:id="([^"]+)"', saved["xl/workbook.xml"])}
        tables = sorted(name for name in saved if re.fullmatch(r"xl/pivotTables/pivotTable\d+\.xml", name))
        assert len(tables) == 4
        for table in tables:
            cache_id = int(re.search(rb'cacheId="(\d+)"', saved[table]).group(1))  # type: ignore[union-attr]
            linked = re.search(rb'Target="/?([^"]+)"', saved[table.replace("pivotTables/", "pivotTables/_rels/") + ".rels"]).group(1).decode()  # type: ignore[union-attr]
            # pivot_template gives cache c the id 10 + c.
            assert source_cache(saved[linked]) == cache_id - 10, f"{table} reads cache {cache_id - 10} but links to {linked}"
            assert "xl/" + listed[cache_id] == linked, f"the workbook lists cache {cache_id} as {listed[cache_id]}, {table} links to {linked}"

    def test_a_rerun_gives_the_same_bytes(self, tmp_path: Path) -> None:
        template = pivot_template(tmp_path / "t.xlsx", caches=2, records=30)
        first, second = tmp_path / "first.xlsx", tmp_path / "second.xlsx"
        for out in (first, second):
            write(template, out, sheet={"template_tab": "fill", "clear": ["A2:D"]}, pivots={"refresh_on_open": True})
        assert first.read_bytes() == second.read_bytes()


# ---------------------------------------------------------------------------
# The same workbook as when the rows are read and written again
# ---------------------------------------------------------------------------


def grouped(tmp_path: Path) -> Path:
    """The fixture with a field grouped by quarters from its Date field, as test_write_excel_pivot_grouped builds it."""
    extra = (
        '<cacheField name="Quarters (Date)" numFmtId="0" databaseField="0"><sharedItems count="0"/>'
        '<fieldGroup base="0"><rangePr groupBy="quarters" startDate="2026-01-05T00:00:00" endDate="2026-04-01T00:00:00"/>'
        '<groupItems count="2"><s v="Qtr1"/><s v="Qtr2"/></groupItems></fieldGroup></cacheField>'
    )
    made = tmp_path / "grouped.xlsx"
    with zipfile.ZipFile(FIXTURE) as source, zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as copy:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "xl/pivotCache/pivotCacheDefinition1.xml":
                data = data.replace(b'<cacheFields count="4">', b'<cacheFields count="5">').replace(b"</cacheFields>", extra.encode() + b"</cacheFields>")
            copy.writestr(item, data)
    return made


def the_fixture(_: Path) -> Path:
    return FIXTURE


def caches(**options: Any) -> Callable[[Path], Path]:
    return lambda folder: pivot_template(folder / "t.xlsx", **options)


REFRESH = {"pivots": {"refresh_on_open": True}}
FILL = {"template_tab": "fill", "clear": ["A2:D"]}
CASES: dict[str, tuple[Callable[[Path], Path], dict[str, Any], dict[str, Any]]] = {
    "rewritten_tab": (the_fixture, {}, REFRESH),
    "tab_left_alone": (the_fixture, {"sheet": "April"}, {}),
    "filters_cleared": (the_fixture, {}, {"pivots": {"refresh_on_open": True, "clear_filters": True}}),
    "table_elsewhere": (the_fixture, {"at": "C5"}, REFRESH),
    "no_rows": (the_fixture, {"allow_empty": True}, REFRESH),
    "grouped_field": (grouped, {}, REFRESH),
    "filled_tab": (caches(caches=3, records=25), FILL, REFRESH),
    "kept_tabs": (caches(caches=3, records=25), {"sheet": "New"}, {"keep_template_tabs": ["Data", "Pivot3", "Pivot1"]}),
    "shared_cache": (caches(caches=2, records=25, shared=1), FILL, REFRESH),
    "values_only": (caches(caches=2, records=25), {"sheet": "New"}, {"template_values_only": True}),
    "streamed_tab": (caches(caches=2, records=25), {"sheet": "Long", "streaming": True}, {}),
}


@pytest.mark.parametrize("case", list(CASES))
def test_the_workbook_is_the_same_as_when_the_rows_are_read_and_written_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    from openpyxl.pivot.record import RecordList
    from openpyxl.xml.functions import fromstring

    build, sheet, extra = CASES[case]
    template = build(tmp_path)
    frame = rows().head(0) if sheet.get("allow_empty") else None
    kept, read = tmp_path / "kept.xlsx", tmp_path / "read.xlsx"
    write(template, kept, sheet=sheet, frame=frame, **extra)
    with monkeypatch.context() as patched:
        # As before: openpyxl reads every row of every cache, and writes them out again.
        patched.setattr(_workbook_file, "_without_pivot_rows", lambda path: None)
        write(template, read, sheet=sheet, frame=frame, **extra)
    given, now, before = parts_of(template), parts_of(kept), parts_of(read)
    assert list(now) == list(before)
    assert any(is_rows(name) for name in now), "every case keeps at least one pivot cache"
    links = {name.replace("xl/pivotCache/", "xl/pivotCache/_rels/") + ".rels" for name in cache_rows(now)}
    for name in now:
        if not is_rows(name) and name not in links:
            assert now[name] == before[name], f"{name} differs"
    for definition, rows_part in cache_rows(now).items():
        # Read and written again, every cache linked to the first cache's rows; each now links to its own.
        assert rows_part == definition.replace("pivotCacheDefinition", "pivotCacheRecords")
        source = source_cache(now[definition])
        assert now[rows_part] == given[f"xl/pivotCache/pivotCacheRecords{source}.xml"], f"{rows_part} is not the template's rows, byte for byte"
        assert RecordList.from_tree(fromstring(now[rows_part])) == RecordList.from_tree(fromstring(before[rows_part])), f"{rows_part} reads back as other records"


# ---------------------------------------------------------------------------
# How often the template is read
# ---------------------------------------------------------------------------


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each time openpyxl opens a workbook: 'full', 'values' (the values a spreadsheet saved), or 'names' (read only, for the tab names)."""
    found: list[str] = []
    real = openpyxl.load_workbook

    def counted(path: Any, *args: Any, **kwargs: Any) -> Any:
        found.append("names" if kwargs.get("read_only") else "values" if kwargs.get("data_only") else "full")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(openpyxl, "load_workbook", counted)
    return found


# share is what the ref formula gives: Amount over the figure saved in Pivot1!B5.
PARTNERS = rows(6).with_columns(pl.Series("partner", ["North", "South", "East"] * 2), (pl.col("Amount") / 210.25).alias("share"))
REF = {"sheet": "New", "formulas": [{"column": "share", "value": "[Amount] / [prior]", "refs": [{"name": "prior", "template_cell": "'Pivot1'!B5"}]}]}
EACH = {"file_name_from": "partner"}
#: For each way a step uses a template: its sheet entry, its other settings, and the reads in order.
#: The checks made before anything is written come first; then one full read to write each workbook.
READS: dict[str, tuple[dict[str, Any], dict[str, Any], list[str]]] = {
    "replaced_tab": ({}, REFRESH, ["full"]),
    "new_tab": ({"sheet": "New"}, {}, ["full"]),
    "streamed_tab": ({"sheet": "Long", "streaming": True}, {}, ["full"]),
    # The tab names, read only, when the settings are checked; the template, to check the fill; and to write.
    "filled_tab": (FILL, REFRESH, ["names", "full", "full"]),
    # A ref to a template cell also reads the figures a spreadsheet saved: once to check, once to write.
    "template_cell_ref": (REF, {}, ["names", "full", "values", "full", "values"]),
    "values_only": ({"sheet": "New"}, {"template_values_only": True}, ["full", "values", "full", "values"]),
    # One workbook per partner, three in all. The template opened to check the tab names before any
    # file is written is the one the first workbook is written into.
    "each_partner": ({}, {**REFRESH, **EACH}, ["full", "full", "full"]),
    "each_partner_filled": (FILL, {**REFRESH, **EACH}, ["names", "full", "full", "full", "full"]),
    # The saved figures are read once for the three workbooks.
    "each_partner_values_only": ({"sheet": "New"}, {"template_values_only": True, **EACH}, ["full", "values", "full", "values", "full", "full"]),
}


@pytest.mark.parametrize("case", list(READS))
def test_how_often_the_template_is_read(tmp_path: Path, reads: list[str], case: str) -> None:
    sheet, extra, expected = READS[case]
    template = pivot_template(tmp_path / "t.xlsx", caches=2, records=10)
    each = "file_name_from" in extra
    reads.clear()
    write(template, tmp_path / ("p_*.xlsx" if each else "out.xlsx"), sheet=sheet, frame=PARTNERS, **extra)
    assert reads == expected
    if each:
        assert sorted(path.name for path in tmp_path.glob("p_*.xlsx")) == ["p_East.xlsx", "p_North.xlsx", "p_South.xlsx"]

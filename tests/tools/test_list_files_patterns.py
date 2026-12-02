"""list_files: '**' across folders, patterns given in rows, and the patterns that matched nothing.

The rules pinned here, each with its mirror:

- '**' takes in any number of folders, none included, and 'folder' is the path under the pattern's
  fixed folder; '*' stays inside one folder. A file '**' reaches twice is listed once. read_csv's
  pattern is unchanged: its '**' does not cross folders.
- Exactly one of 'paths_matching' and 'patterns_from' is given; neither and both are refused at load.
  'patterns_from' names the step's one input port; 'paths_matching' gives it none.
- With 'patterns_from', each file row carries its pattern row's other columns, after its own; with
  only a 'pattern' column, the file columns alone. Rows come in pattern-row order, then name order;
  a file two patterns match is listed twice.
- With 'patterns_from', a pattern matching nothing goes to `unmatched`, all its columns kept, and
  the run goes on; when no pattern matches anything the run stops, and with allow_empty it gives no
  rows, the carried columns still there. An empty patterns port is treated the same.
- The patterns port must have a text column 'pattern' and no column named like a file column; each
  is refused with rows and without. A null or blank pattern stops the run.
- With 'paths_matching', `unmatched` is empty when the pattern matches and holds the one pattern
  when it matches nothing under allow_empty.
- A lock file beside a pattern's files stops the run in either form.
"""

from pathlib import Path

import polars as pl
import pytest

from dantron_etl import load_pipeline, run_pipeline
from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.list_files import ListFiles
from dantron_etl.tools.read_csv import ReadCsv


def make(root: Path, name: str, data: bytes = b"x") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def listed(pattern: str, **config: object) -> Ports:
    return run_tool(ListFiles(), Ports({}), {"paths_matching": pattern, **config})


def from_rows(patterns: pl.DataFrame, **config: object) -> Ports:
    return run_tool(ListFiles(), Ports({"patterns": patterns}), {"patterns_from": "patterns", **config})


@pytest.fixture
def out(tmp_path: Path) -> Path:
    make(tmp_path, "out/2026-11/Extracts_A/ledger.csv", b"aaa")
    make(tmp_path, "out/2026-11/Extracts_A/detail/lines.csv", b"aaaaa")
    make(tmp_path, "out/2026-11/Extracts_B/ledger.csv", b"b")
    make(tmp_path, "out/2026-11/top.csv", b"t")
    return tmp_path / "out"


class TestAcrossFolders:
    def test_double_star_takes_in_any_number_of_folders_none_included(self, out: Path) -> None:
        rows = listed(f"{out}/2026-11/**/*.csv")["rows"]
        assert rows.select("path", "folder").rows() == [
            (f"{out}/2026-11/Extracts_A/detail/lines.csv", "Extracts_A/detail"),
            (f"{out}/2026-11/Extracts_A/ledger.csv", "Extracts_A"),
            (f"{out}/2026-11/Extracts_B/ledger.csv", "Extracts_B"),
            (f"{out}/2026-11/top.csv", None),
        ]

    def test_a_single_star_stays_inside_one_folder(self, out: Path) -> None:
        assert listed(f"{out}/2026-11/*/*.csv")["rows"]["folder"].to_list() == ["Extracts_A", "Extracts_B"]

    def test_a_file_reached_twice_is_listed_once(self, out: Path) -> None:
        assert listed(f"{out}/2026-11/**/**/*.csv")["rows"].height == 4

    def test_read_csv_double_star_still_stays_inside_one_folder(self, tmp_path: Path) -> None:
        (tmp_path / "in" / "a" / "b").mkdir(parents=True)
        (tmp_path / "in" / "a" / "x.csv").write_text("n\n1\n")
        (tmp_path / "in" / "a" / "b" / "x.csv").write_text("n\n2\n")
        config = {"paths_matching": f"{tmp_path}/in/**/x.csv", "file_column": "file"}
        rows = run_tool(ReadCsv(), Ports({}), config)["rows"]
        assert rows["file"].to_list() == ["a/x.csv"]


class TestOneOfTheTwo:
    @pytest.mark.parametrize(
        "config",
        [pytest.param({}, id="neither"), pytest.param({"paths_matching": "out/*.csv", "patterns_from": "patterns"}, id="both")],
    )
    def test_neither_and_both_are_refused_at_load(self, config: dict) -> None:
        with pytest.raises(ConfigError, match="exactly one of config fields 'paths_matching' and 'patterns_from'"):
            ListFiles().validate_config({"allow_empty": False, **config})

    @pytest.mark.parametrize("config", [{"paths_matching": "out/*.csv"}, {"patterns_from": "patterns"}])
    def test_each_alone_loads(self, config: dict) -> None:
        ListFiles().validate_config({"allow_empty": False, **config})

    def test_patterns_from_names_the_one_input_port_and_paths_matching_gives_none(self) -> None:
        assert ListFiles().input_ports_for({"patterns_from": "wanted"}) == ("wanted",)
        assert ListFiles().input_ports_for({"paths_matching": "out/*.csv"}) == ()


class TestPatternsFromRows:
    def test_each_file_carries_its_pattern_rows_other_columns_after_its_own(self, out: Path) -> None:
        patterns = pl.DataFrame({"pattern": [f"{out}/2026-11/Extracts_B/*.csv", f"{out}/2026-11/Extracts_A/*.csv"], "partner": ["B", "A"], "seq": [1, 2]})
        rows = from_rows(patterns)["rows"]
        assert rows.columns == ["path", "name", "folder", "bytes", "modified", "partner", "seq"]
        assert rows.select("bytes", "partner", "seq").rows() == [(1, "B", 1), (3, "A", 2)]

    def test_with_only_a_pattern_column_the_file_columns_alone(self, out: Path) -> None:
        rows = from_rows(pl.DataFrame({"pattern": [f"{out}/2026-11/*.csv"]}))["rows"]
        assert rows.columns == ["path", "name", "folder", "bytes", "modified"]
        assert rows["name"].to_list() == ["top.csv"]

    def test_rows_come_in_pattern_order_then_name_order_and_a_file_matched_twice_twice(self, out: Path) -> None:
        patterns = pl.DataFrame(
            {"pattern": [f"{out}/2026-11/top.csv", f"{out}/2026-11/**/*.csv"], "set": ["first", "all"]}
        )
        rows = from_rows(patterns)["rows"]
        assert rows.select("name", "set").rows() == [
            ("top.csv", "first"), ("lines.csv", "all"), ("ledger.csv", "all"), ("ledger.csv", "all"), ("top.csv", "all"),
        ]

    def test_the_worked_example_shape_three_files_and_one_unmatched(self, out: Path) -> None:
        patterns = pl.DataFrame({"pattern": [f"{out}/2026-11/Extracts_*/**", f"{out}/2026-11/Late_*.pdf"], "item": ["x", "late"]})
        result = from_rows(patterns)
        assert result["rows"].height == 3
        assert result["unmatched"].equals(patterns.slice(1, 1))


class TestUnmatched:
    def test_a_pattern_matching_nothing_goes_to_unmatched_with_every_column_and_the_run_goes_on(self, out: Path) -> None:
        patterns = pl.DataFrame({"pattern": [f"{out}/none/*.pdf", f"{out}/2026-11/top.csv"], "partner": ["A", "B"]})
        result = from_rows(patterns)
        assert result["unmatched"].to_dict(as_series=False) == {"pattern": [f"{out}/none/*.pdf"], "partner": ["A"]}
        assert result["rows"]["partner"].to_list() == ["B"]

    def test_when_every_pattern_matches_unmatched_is_empty_with_the_ports_columns(self, out: Path) -> None:
        patterns = pl.DataFrame({"pattern": [f"{out}/2026-11/top.csv"], "partner": ["B"]})
        unmatched = from_rows(patterns)["unmatched"]
        assert (unmatched.height, unmatched.columns) == (0, ["pattern", "partner"])

    def test_when_no_pattern_matches_the_run_stops(self, out: Path) -> None:
        patterns = pl.DataFrame({"pattern": [f"{out}/none/*.pdf", f"{out}/other/*.pdf"], "partner": ["A", "B"]})
        with pytest.raises(ConfigError, match="no file matching any of the 2 patterns on port 'patterns'"):
            from_rows(patterns)

    def test_with_allow_empty_no_match_gives_no_rows_with_the_carried_columns(self, out: Path) -> None:
        patterns = pl.DataFrame({"pattern": [f"{out}/none/*.pdf"], "partner": ["A"]})
        result = from_rows(patterns, allow_empty=True)
        assert (result["rows"].height, result["rows"].columns[-1]) == (0, "partner")
        assert result["unmatched"].equals(patterns)

    def test_an_empty_patterns_port_stops_the_run_and_with_allow_empty_gives_nothing(self) -> None:
        empty = pl.DataFrame(schema={"pattern": pl.String, "partner": pl.String})
        with pytest.raises(ConfigError, match="any of the 0 patterns"):
            from_rows(empty)
        result = from_rows(empty, allow_empty=True)
        assert (result["rows"].height, result["unmatched"].height) == (0, 0)
        assert result["rows"].columns == ["path", "name", "folder", "bytes", "modified", "partner"]

    def test_paths_matching_unmatched_is_empty_on_a_match_and_the_pattern_under_allow_empty(self, out: Path) -> None:
        assert listed(f"{out}/2026-11/*.csv")["unmatched"].schema == pl.Schema({"pattern": pl.String})
        assert listed(f"{out}/2026-11/*.csv")["unmatched"].height == 0
        assert listed(f"{out}/*.pdf", allow_empty=True)["unmatched"]["pattern"].to_list() == [f"{out}/*.pdf"]


class TestThePatternsPort:
    @pytest.mark.parametrize("height", [pytest.param(1, id="rows"), pytest.param(0, id="empty")])
    def test_a_port_with_no_pattern_column_is_refused_with_rows_and_without(self, height: int) -> None:
        with pytest.raises(ConfigError, match="patterns_from.*pattern"):
            from_rows(pl.DataFrame({"glob": ["out/*.pdf"]}).head(height))

    @pytest.mark.parametrize("height", [pytest.param(1, id="rows"), pytest.param(0, id="empty")])
    def test_a_pattern_column_that_is_not_text_is_refused(self, height: int) -> None:
        with pytest.raises(ConfigError, match="'pattern' holds Int64, not text"):
            from_rows(pl.DataFrame({"pattern": [1]}).head(height))

    @pytest.mark.parametrize("height", [pytest.param(1, id="rows"), pytest.param(0, id="empty")])
    def test_a_column_named_like_a_file_column_is_refused(self, height: int) -> None:
        with pytest.raises(ConfigError, match="has a column 'folder'"):
            from_rows(pl.DataFrame({"pattern": ["out/*.pdf"], "folder": ["A"]}).head(height))

    @pytest.mark.parametrize("bad", [None, "", "   "])
    def test_a_null_or_blank_pattern_stops_the_run(self, out: Path, bad: str | None) -> None:
        patterns = pl.DataFrame({"pattern": [f"{out}/2026-11/top.csv", bad]}, schema={"pattern": pl.String})
        with pytest.raises(DataError, match="null or blank"):
            from_rows(patterns)

    def test_a_pattern_at_the_top_of_the_disk_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="'patterns_from' pattern '/no_such_folder_\\*'.*top of the disk"):
            from_rows(pl.DataFrame({"pattern": ["/no_such_folder_*"]}), allow_empty=True)


@pytest.mark.parametrize("form", ["paths_matching", "patterns_from"])
def test_a_lock_file_beside_a_patterns_files_stops_the_run(out: Path, form: str) -> None:
    make(out, "2026-11/~$top.csv")
    pattern = f"{out}/2026-11/*.csv"
    with pytest.raises(ConfigError, match="lock file"):
        listed(pattern) if form == "paths_matching" else from_rows(pl.DataFrame({"pattern": [pattern]}))


def test_the_step_is_wired_from_a_pipeline_file(out: Path, tmp_path: Path) -> None:
    """The port 'patterns_from' names is the one the loader asks the pipeline to wire."""
    (tmp_path / "patterns.csv").write_text(f"pattern,partner\n{out}/2026-11/Extracts_*/**,A\n{out}/late/*.pdf,B\n")
    document = {
        "name": "listing",
        "steps": [
            {"id": "read", "tool": "read_csv", "config": {"path": str(tmp_path / "patterns.csv")}},
            {"id": "list", "tool": "list_files", "config": {"patterns_from": "wanted"}, "inputs": {"wanted": "read.rows"}},
            {"id": "write", "tool": "write_csv", "config": {"path": str(tmp_path / "listing.csv")}, "inputs": {"rows": "list.rows"}},
        ],
    }
    trace = run_pipeline(load_pipeline(document))
    assert trace.frame("list.rows")["partner"].to_list() == ["A", "A", "A"]
    assert trace.frame("list.unmatched")["partner"].to_list() == ["B"]

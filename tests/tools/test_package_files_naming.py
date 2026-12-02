"""package_files: the bundle named from data, a file's name checked by a pattern, and the folders made for it.

The rules pinned here, each with its mirror:

- folder_name_from: the one row of the 'folder_name' port fills the '*' in 'folder'. The zip, a
  bundle already there (refused, or the next '_vN'), owner_only and the 'bundled' port work as
  with a fixed folder. No row or several rows are refused, naming the count; one is taken. A name
  no computer can safely use is refused; a plain one is taken. A refusal leaves nothing made.
- folder_name_from without a '*', a '*' without it, two '*', or a '*' above the folder's own name
  are refused from the settings; one '*' in the folder's own name is taken. The column must be
  there and hold text, checked on the schema, so an empty port with a number column is refused for
  the type, not the count.
- The 'folder_name' port is there only when folder_name_from is set.
- must_match: a regular expression the file's name must match somewhere in it, not the whole
  name; capitals count, as for must_contain, and (?i) ignores them. A pattern that does not compile
  is refused naming it, before any file is looked at, a skipped row's too. A name that does not
  match is refused, listing the row. With must_contain beside it, both must hold. A row that makes
  an empty folder may not have it. An empty pattern checks nothing.
- make_folders: the folders above the bundle are made when it is true, and only once every check
  has passed: a refused step leaves no folder. Left out, a missing folder above is refused. A file
  where a folder would have to be made is refused.
"""

import os
import stat
import zipfile
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools.package_files import PackageFiles


@pytest.fixture
def made(tmp_path: Path) -> Path:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "pay_2026-11.csv").write_bytes(b"a,b\n1,2\n")
    (tmp_path / "out" / "summary_2026-11.csv").write_bytes(b"total\n3\n")
    (tmp_path / "bundles").mkdir()
    return tmp_path


def files(root: Path, **columns: list[Any]) -> pl.DataFrame:
    paths = [str(root / "out" / "pay_2026-11.csv"), str(root / "out" / "summary_2026-11.csv")]
    return pl.DataFrame({"path": paths, **columns}, schema_overrides={name: pl.String for name in columns})


def names(*values: Any, dtype: Any = pl.String) -> pl.DataFrame:
    return pl.DataFrame({"name": list(values)}, schema={"name": dtype})


def bundle(root: Path, frame: pl.DataFrame, folder_name: pl.DataFrame | None = None, **config: Any) -> pl.DataFrame:
    ports: dict[str, pl.DataFrame] = {"files": frame}
    settings: dict[str, Any] = {"folder": str(root / "bundles" / "Monthly_2026-11"), **config}
    if folder_name is not None:
        ports["folder_name"] = folder_name
        settings = {"folder": str(root / "bundles" / "Bundle_*"), "folder_name_from": "name", **config}
    return run_tool(PackageFiles(), Ports(ports), settings)["bundled"]


def refusal(error: type[Exception], root: Path, frame: pl.DataFrame, folder_name: pl.DataFrame | None = None, **config: Any) -> Any:
    with pytest.raises(error) as caught:
        bundle(root, frame, folder_name, **config)
    return caught.value


def everything_under(folder: Path) -> list[str]:
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*"))


class TestTheFolderNamedFromData:
    def test_the_one_row_fills_the_star(self, made: Path) -> None:
        receipt = bundle(made, files(made), names("20261130"))
        assert everything_under(made / "bundles") == [
            "Bundle_20261130", "Bundle_20261130/pay_2026-11.csv", "Bundle_20261130/summary_2026-11.csv",
        ]
        assert receipt["bundled"].to_list() == ["pay_2026-11.csv", "summary_2026-11.csv"]
        assert receipt["bytes"].to_list() == [8, 8]

    def test_the_star_may_be_the_whole_name(self, made: Path) -> None:
        bundle(made, files(made), names("Quarterly_2026-Q4"), folder=str(made / "bundles" / "*"))
        assert (made / "bundles" / "Quarterly_2026-Q4" / "pay_2026-11.csv").read_bytes() == b"a,b\n1,2\n"

    def test_the_zip_takes_the_name_too(self, made: Path) -> None:
        bundle(made, files(made), names("20261130"), zip=True)
        with zipfile.ZipFile(made / "bundles" / "Bundle_20261130.zip") as opened:
            assert sorted(opened.namelist()) == ["pay_2026-11.csv", "summary_2026-11.csv"]

    def test_a_bundle_of_that_name_already_there_is_refused_before_anything_is_made(self, made: Path) -> None:
        bundle(made, files(made), names("20261130"))
        (made / "out" / "pay_2026-11.csv").write_bytes(b"changed\n")
        assert "already there" in str(refusal(ConfigError, made, files(made), names("20261130")))
        assert (made / "bundles" / "Bundle_20261130" / "pay_2026-11.csv").read_bytes() == b"a,b\n1,2\n"
        assert everything_under(made / "bundles")[0] == "Bundle_20261130" and len(everything_under(made / "bundles")) == 3

    def test_its_zip_already_there_is_refused_too(self, made: Path) -> None:
        (made / "bundles" / "Bundle_20261130.zip").write_bytes(b"sent")
        assert "already there" in str(refusal(ConfigError, made, files(made), names("20261130"), zip=True))

    def test_another_name_is_not_refused(self, made: Path) -> None:
        bundle(made, files(made), names("20261130"))
        bundle(made, files(made), names("20261231"))
        assert (made / "bundles" / "Bundle_20261231").is_dir()

    def test_new_version_makes_the_next_free_folder(self, made: Path) -> None:
        bundle(made, files(made), names("20261130"), zip=True)
        bundle(made, files(made), names("20261130"), zip=True, on_existing="new_version")
        assert sorted(path.name for path in (made / "bundles").iterdir()) == [
            "Bundle_20261130", "Bundle_20261130.zip", "Bundle_20261130_v2", "Bundle_20261130_v2.zip",
        ]

    @pytest.mark.skipif(os.name == "nt", reason="owner-only permissions are refused on Windows")
    def test_owner_only_applies_to_the_named_folder(self, made: Path) -> None:
        bundle(made, files(made), names("20261130"), permissions="owner_only")
        assert stat.S_IMODE((made / "bundles" / "Bundle_20261130").stat().st_mode) == 0o700

    @pytest.mark.parametrize("count", [0, 2])
    def test_no_row_or_several_are_refused_naming_the_count(self, made: Path, count: int) -> None:
        given = names(*["20261130", "20261231"][:count])
        message = str(refusal(DataError, made, files(made), given))
        assert f"holds {count}" in message and "exactly one row" in message and "'folder_name'" in message, message
        assert list((made / "bundles").iterdir()) == []

    @pytest.mark.parametrize(
        "value",
        ["a/b", "a\\b", "..", "x..y", "Bundle.", "Bundle ", " Bundle", "CON", "lpt1", "a:b", "a*b", "", "   ", None, ".hidden", "x" * 201],
    )
    def test_a_name_no_computer_can_safely_use_is_refused_and_nothing_is_made(self, made: Path, value: str | None) -> None:
        message = str(refusal(DataError, made, files(made), names(value)))
        assert "column 'name'" in message and "cannot name a file safely" in message, message
        assert list((made / "bundles").iterdir()) == []

    def test_the_checks_of_the_name_are_made_by_validate_inputs_alone(self, made: Path) -> None:
        """The checks a tool makes before running are the ones a reader of the contract finds there."""
        (made / "bundles" / "Bundle_20261130").mkdir()
        config = _filled({"folder": str(made / "bundles" / "Bundle_*"), "folder_name_from": "name"})
        for given, error in ((names("a", "b"), DataError), (names("20261130"), ConfigError)):
            with pytest.raises(error):
                PackageFiles().validate_inputs(Ports({"files": files(made), "folder_name": given}), config)
        PackageFiles().validate_inputs(Ports({"files": files(made), "folder_name": names("20261231")}), config)

    @pytest.mark.parametrize("value", ["Bundle 2026-11", "Monthly_X", "Région Nord"])
    def test_a_plain_name_is_taken(self, made: Path, value: str) -> None:
        bundle(made, files(made), names(value), folder=str(made / "bundles" / "*"))
        assert (made / "bundles" / value).is_dir()


class TestTheSettingsBelongTogether:
    @pytest.mark.parametrize(
        ("folder", "column", "said"),
        [
            ("bundles/Bundle_2026", "name", "holds no '*'"),
            ("bundles/Bundle_*", None, "holds a '*'"),
            ("bundles/*_*", "name", "must hold one '*'"),
            ("*/Bundle", "name", "must hold one '*'"),
            ("bundles/Bundle_?*", "name", "must hold one '*'"),
        ],
    )
    def test_a_star_and_the_column_apart_or_misplaced_are_refused(self, made: Path, folder: str, column: str | None, said: str) -> None:
        config = {"folder": str(made / folder), **({"folder_name_from": column} if column else {})}
        with pytest.raises(ConfigError, match="folder") as caught:
            PackageFiles().validate_config(_filled(config))
        assert said in str(caught.value), str(caught.value)

    @pytest.mark.parametrize("folder", ["bundles/*", "bundles/Bundle_*", "bundles/*_final"])
    def test_one_star_in_the_folders_own_name_is_taken(self, made: Path, folder: str) -> None:
        PackageFiles().validate_config(_filled({"folder": str(made / folder), "folder_name_from": "name"}))

    def test_without_either_a_fixed_folder_is_taken(self, made: Path) -> None:
        PackageFiles().validate_config(_filled({"folder": str(made / "bundles" / "Monthly")}))

    def test_a_missing_column_is_refused(self, made: Path) -> None:
        message = str(refusal(ConfigError, made, files(made), pl.DataFrame({"other": ["x"]})))
        assert "'folder_name_from' names column(s) name" in message and "port 'folder_name'" in message, message

    @pytest.mark.parametrize("rows", [0, 1])
    @pytest.mark.parametrize(
        "column", [pl.Series("name", [20261130]), pl.Series("name", [None], dtype=pl.Date), pl.Series("name", ["x"], dtype=pl.Categorical)]
    )
    def test_a_column_that_is_not_text_is_refused_with_rows_or_without(self, made: Path, column: pl.Series, rows: int) -> None:
        frame = column.to_frame()
        message = str(refusal(ConfigError, made, files(made), frame.head(rows)))
        assert "folder_name_from" in message and "is text" in message, message

    def test_the_port_is_there_only_with_the_setting(self) -> None:
        tool = PackageFiles()
        assert tool.input_ports_for({"folder": "x"}) == ("files",)
        assert tool.input_ports_for({"folder": "x*", "folder_name_from": "name"}) == ("files", "folder_name")
        assert tool.input_ports_for({"folder": "x*", "folder_name_from": "name", "readme": True}) == ("files", "readme", "folder_name")


def _filled(config: dict[str, Any]) -> dict[str, Any]:
    """The settings with their defaults, as the boundary hands them to validate_config."""
    return {"on_existing": "refuse", "readme": False, "zip": False, "allow_empty": False, "make_folders": False, **config}


class TestMustMatch:
    def test_a_name_matching_somewhere_in_it_passes_and_one_that_does_not_is_refused(self, made: Path) -> None:
        bundle(made, files(made, must_match=["2026-11|202611", "Nov|2026-11"]), folder=str(made / "bundles" / "a"))
        error = refusal(DataError, made, files(made, must_match=["2026-11", "^2026"]), folder=str(made / "bundles" / "b"))
        assert "'^2026'" in str(error) and "summary_2026-11.csv" in str(error) and "another run" in str(error)
        assert error.offending_rows == 1 and error.examples[0]["must_match"] == "^2026"
        assert not (made / "bundles" / "b").exists()

    def test_capitals_count_as_they_do_for_must_contain(self, made: Path) -> None:
        refusal(DataError, made, files(made, must_contain=["PAY", None]))
        refusal(DataError, made, files(made, must_match=["PAY", None]))
        bundle(made, files(made, must_match=["(?i)PAY", None]))

    def test_a_pattern_that_does_not_compile_is_refused_naming_it_before_any_file_is_looked_at(self, made: Path) -> None:
        (made / "out" / "pay_2026-11.csv").unlink()
        error = refusal(DataError, made, files(made, must_match=[None, "2026-(11"]))
        assert "'2026-(11'" in str(error) and "regular expression" in str(error), str(error)
        assert error.examples[0]["must_match"] == "2026-(11"

    def test_a_skipped_rows_pattern_is_checked_too(self, made: Path) -> None:
        frame = files(made, must_match=["2026-11", "[unclosed"], status=["written", "skipped"])
        assert "'[unclosed'" in str(refusal(DataError, made, frame))
        bundle(made, files(made, must_match=["2026-11", "2026-10"], status=["written", "skipped"]))

    @pytest.mark.parametrize(
        ("contain", "match", "passes"),
        [("2026-11", "pay", True), ("2026-10", "pay", False), ("2026-11", "^summary", False)],
    )
    def test_with_must_contain_both_must_hold(self, made: Path, contain: str, match: str, passes: bool) -> None:
        frame = files(made, must_contain=[contain, None], must_match=[match, None])
        if passes:
            bundle(made, frame)
        else:
            refusal(DataError, made, frame)

    def test_an_empty_or_missing_pattern_checks_nothing(self, made: Path) -> None:
        bundle(made, files(made, must_match=["", None]))

    def test_a_row_that_makes_an_empty_folder_may_not_have_one(self, made: Path) -> None:
        frame = pl.DataFrame(
            {"path": [str(made / "out" / "pay_2026-11.csv"), None], "folder": [None, "Late"], "must_match": [None, "2026"]}
        )
        assert "'must_match'" in str(refusal(DataError, made, frame))
        bundle(made, frame.with_columns(pl.lit(None, pl.String).alias("must_match")))

    def test_it_must_be_text(self, made: Path) -> None:
        frame = files(made).with_columns(pl.lit(1).alias("must_match"))
        assert "'must_match'" in str(refusal(ConfigError, made, frame))


class TestMakeFolders:
    def test_the_folders_above_are_made_when_asked(self, made: Path) -> None:
        folder = made / "bundles" / "2026" / "11" / "Monthly"
        bundle(made, files(made), folder=str(folder), make_folders=True)
        assert (folder / "pay_2026-11.csv").read_bytes() == b"a,b\n1,2\n"

    def test_left_out_a_missing_folder_above_is_refused(self, made: Path) -> None:
        message = str(refusal(ConfigError, made, files(made), folder=str(made / "bundles" / "2026" / "Monthly")))
        assert "does not exist" in message and "make_folders" in message
        assert list((made / "bundles").iterdir()) == []

    def test_a_folder_already_there_above_is_fine(self, made: Path) -> None:
        bundle(made, files(made), make_folders=True)
        assert (made / "bundles" / "Monthly_2026-11" / "pay_2026-11.csv").is_file()

    def test_with_a_name_from_data(self, made: Path) -> None:
        bundle(made, files(made), names("20261130"), folder=str(made / "bundles" / "2026" / "Bundle_*"), make_folders=True)
        assert (made / "bundles" / "2026" / "Bundle_20261130" / "pay_2026-11.csv").is_file()

    @pytest.mark.parametrize(
        ("problem", "folder_name"),
        [
            pytest.param("a_name_that_does_not_match", None, id="a_name_that_does_not_match"),
            pytest.param("a_missing_file", None, id="a_missing_file"),
            pytest.param(None, ["20261130", "20261231"], id="two_folder_names"),
            pytest.param(None, ["a/b"], id="an_unsafe_folder_name"),
        ],
    )
    def test_a_refused_step_leaves_no_folder_behind(self, made: Path, problem: str | None, folder_name: list[str] | None) -> None:
        frame = files(made)
        if problem == "a_name_that_does_not_match":
            frame = files(made, must_match=["2026-10", None])
        if problem == "a_missing_file":
            (made / "out" / "pay_2026-11.csv").unlink()
        given = None if folder_name is None else names(*folder_name)
        last = "Monthly" if given is None else "Bundle_*"
        refusal(DataError, made, frame, given, folder=str(made / "bundles" / "2026" / "11" / last), make_folders=True)
        assert list((made / "bundles").iterdir()) == []

    def test_a_file_where_a_folder_would_be_made_is_refused(self, made: Path) -> None:
        (made / "bundles" / "2026").write_bytes(b"not a folder")
        message = str(refusal(ConfigError, made, files(made), folder=str(made / "bundles" / "2026" / "11" / "Monthly"), make_folders=True))
        assert "is a file, not a folder" in message, message

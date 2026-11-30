"""Tests for list_to_rows: a table from a list, one row per item, with no input.

The rules pinned here:

- ``text`` splits on ``separator`` (``;`` when left out), every occurrence, in the order typed.
  ``values`` is a list used as given.
- ``trim`` (on) strips the ends of each item and keeps inner spaces. ``drop_blank`` (on) leaves out
  empty items. Both apply to ``values`` too.
- Nothing typed (empty text, text of spaces, an empty list) is zero rows with the columns declared,
  whatever ``drop_blank`` says. Neither field given is refused, because a forgotten field and a rule
  left blank both arrive as null and zero rows would hide the first.
- ``position_column`` is Int64 and counts only kept items, 1 to n.
- Case and duplicates are kept. Items in ``values`` must be text.

Each rule is tested with its mirror: on and off, text and values, something typed and nothing.
"""

from pathlib import Path
from typing import Any

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from dantron_etl import load_pipeline, run_pipeline
from dantron_etl.authoring import ConfigError, Ports, REGISTRY, check_tool, run_tool
from dantron_etl.cli import main
from dantron_etl.tools.list_to_rows import ListToRows


def rows(config: dict[str, Any]) -> pl.DataFrame:
    return run_tool(ListToRows(), Ports({}), config)["rows"]


def names(config: dict[str, Any]) -> list[str | None]:
    return rows({"column": "name", **config})["name"].to_list()


def refusal(config: dict[str, Any]) -> str:
    with pytest.raises(ConfigError) as caught:
        run_tool(ListToRows(), Ports({}), config)
    return str(caught.value)


class TestTheContract:
    def test_it_is_registered_as_an_input_tool_with_no_input_and_one_output(self) -> None:
        tool = REGISTRY.get("list_to_rows")
        assert tool.category == "input"
        assert tool.input_ports == ()
        assert tool.output_ports == ("rows",)

    def test_it_passes_the_conformance_check_with_every_worked_example_run(self) -> None:
        check_tool(ListToRows())
        assert len(ListToRows().help().examples) == 3

    def test_the_help_points_a_list_in_a_file_to_read_csv(self) -> None:
        assert "For a list that lives in a file, use read_csv." in ListToRows().help().detailed_description


class TestSplitting:
    def test_two_items_split_on_the_default_separator_in_typed_order(self) -> None:
        assert_frame_equal(rows({"text": "PARTNER B;PARTNER A", "column": "name"}), pl.DataFrame({"name": ["PARTNER B", "PARTNER A"]}))

    def test_one_item_with_no_separator_is_one_row(self) -> None:
        assert names({"text": "PARTNER A"}) == ["PARTNER A"]

    @pytest.mark.parametrize(
        ("text", "separator", "expected"),
        [
            pytest.param("A,B,C", ",", ["A", "B", "C"], id="a_comma"),
            pytest.param("A | B | C", " | ", ["A", "B", "C"], id="several_characters"),
            pytest.param("A;B|C", "|", ["A;B", "C"], id="the_default_separator_is_not_used_when_another_is_given"),
            pytest.param("A.B", ".", ["A", "B"], id="a_character_regex_would_treat_as_special"),
        ],
    )
    def test_another_separator(self, text: str, separator: str, expected: list[str]) -> None:
        assert names({"text": text, "separator": separator}) == expected

    def test_a_multi_character_separator_splits_only_on_the_whole_separator(self) -> None:
        assert names({"text": "A | B|C", "separator": " | ", "trim": False}) == ["A", "B|C"]


class TestTrimming:
    def test_trimming_is_on_by_default_and_keeps_inner_spaces(self) -> None:
        assert names({"text": "  PARTNER  A ;\tB\t"}) == ["PARTNER  A", "B"]

    def test_trim_off_keeps_the_items_exactly_as_typed(self) -> None:
        assert names({"text": "  PARTNER  A ;\tB\t", "trim": False}) == ["  PARTNER  A ", "\tB\t"]

    def test_trimming_applies_to_values_too(self) -> None:
        assert names({"values": [" A ", "B "]}) == ["A", "B"]
        assert names({"values": [" A ", "B "], "trim": False}) == [" A ", "B "]


class TestBlanks:
    @pytest.mark.parametrize(
        "text",
        [
            pytest.param(";A;B", id="a_separator_at_the_start"),
            pytest.param("A;B;", id="a_separator_at_the_end"),
            pytest.param("A;;B", id="two_separators_in_a_row"),
            pytest.param("A; ;B", id="an_item_of_spaces"),
        ],
    )
    def test_blank_items_give_no_rows_by_default(self, text: str) -> None:
        assert names({"text": text}) == ["A", "B"]

    def test_drop_blank_off_keeps_empty_items_as_empty_text_not_null(self) -> None:
        frame = rows({"text": ";A;;B;", "column": "name", "drop_blank": False})
        assert frame["name"].to_list() == ["", "A", "", "B", ""]
        assert frame["name"].null_count() == 0

    def test_an_item_of_spaces_is_blank_only_after_trimming(self) -> None:
        assert names({"text": "A; ;B", "trim": False}) == ["A", " ", "B"]
        assert names({"text": "A; ;B", "trim": False, "drop_blank": False}) == ["A", " ", "B"]

    def test_blank_values_are_dropped_and_kept_the_same_way(self) -> None:
        assert names({"values": ["A", "", " ", "B"]}) == ["A", "B"]
        assert names({"values": ["A", "", "B"], "drop_blank": False}) == ["A", "", "B"]


class TestNothingTyped:
    @pytest.mark.parametrize(
        "config",
        [
            pytest.param({"text": ""}, id="empty_text"),
            pytest.param({"text": "   \t "}, id="text_of_spaces"),
            pytest.param({"text": ";;"}, id="only_separators"),
            pytest.param({"values": []}, id="an_empty_list"),
            pytest.param({"values": ["", " "]}, id="a_list_of_blanks"),
        ],
    )
    def test_nothing_typed_is_zero_rows_with_the_columns_declared(self, config: dict[str, Any]) -> None:
        frame = rows({"column": "name", "position_column": "position", **config})
        assert frame.height == 0
        assert frame.schema == pl.Schema({"name": pl.String, "position": pl.Int64})

    @pytest.mark.parametrize("text", ["", "  "])
    def test_empty_text_is_zero_rows_even_with_drop_blank_off(self, text: str) -> None:
        assert names({"text": text, "drop_blank": False}) == []

    def test_text_holding_a_separator_is_not_nothing_typed_when_blanks_are_kept(self) -> None:
        assert names({"text": " ; ", "drop_blank": False}) == ["", ""]


class TestValues:
    @pytest.mark.parametrize(
        ("text", "values"),
        [
            ("A;B;A", ["A", "B", "A"]),
            (" A ; ;B", [" A ", " ", "B"]),
        ],
    )
    def test_values_give_the_same_rows_as_the_same_list_typed_as_text(self, text: str, values: list[str]) -> None:
        for extra in ({}, {"trim": False}, {"drop_blank": False}, {"position_column": "p"}):
            config = {"column": "name", **extra}
            assert_frame_equal(rows({**config, "values": values}), rows({**config, "text": text}))


class TestPositions:
    def test_positions_count_only_the_kept_items_from_one(self) -> None:
        frame = rows({"text": ";C;;A; ;B;", "column": "name", "position_column": "position"})
        assert_frame_equal(
            frame,
            pl.DataFrame({"name": ["C", "A", "B"], "position": [1, 2, 3]}, schema={"name": pl.String, "position": pl.Int64}),
        )

    def test_without_position_column_there_is_only_the_item_column(self) -> None:
        assert rows({"text": "A;B", "column": "name"}).columns == ["name"]


class TestNothingElseChanges:
    def test_duplicates_and_case_are_kept(self) -> None:
        assert names({"text": "a;A;a"}) == ["a", "A", "a"]


class TestRefusals:
    def test_neither_text_nor_values_is_refused_with_how_to_write_an_empty_rule(self) -> None:
        message = refusal({"column": "name"})
        assert "'text' or 'values'" in message and "''" in message and "[]" in message

    def test_a_rule_left_blank_is_refused_the_same_way(self) -> None:
        assert "'text' or 'values'" in refusal({"column": "name", "text": None})

    def test_both_text_and_values_are_refused(self) -> None:
        assert "exactly one of config fields 'text' and 'values'" in refusal({"column": "name", "text": "A", "values": ["A"]})

    def test_an_empty_text_and_an_empty_list_together_are_still_both(self) -> None:
        assert "both were given" in refusal({"column": "name", "text": "", "values": []})

    def test_an_empty_separator_is_refused(self) -> None:
        assert "'separator'" in refusal({"column": "name", "text": "A", "separator": ""})

    def test_a_separator_with_values_is_refused(self) -> None:
        assert "'separator'" in refusal({"column": "name", "values": ["A"], "separator": ";"})

    @pytest.mark.parametrize("field", ["column", "position_column"])
    @pytest.mark.parametrize("blank", ["", "  "])
    def test_a_blank_column_name_is_refused(self, field: str, blank: str) -> None:
        config = {"column": "name", "text": "A", field: blank}
        assert f"'{field}'" in refusal(config) and "blank" in refusal(config)

    def test_a_position_column_named_like_the_item_column_is_refused(self) -> None:
        assert "'position_column'" in refusal({"column": "name", "text": "A", "position_column": "name"})

    @pytest.mark.parametrize(
        ("item", "shown"),
        [
            pytest.param(7, "7", id="a_number"),
            pytest.param(1.5, "1.5", id="a_decimal"),
            pytest.param(True, "True", id="true_or_false"),
            pytest.param(__import__("datetime").date(2026, 1, 31), "datetime.date(2026, 1, 31)", id="a_date"),
            pytest.param(None, "null", id="no_value"),
        ],
    )
    def test_an_item_of_values_that_is_not_text_is_refused_by_place(self, item: Any, shown: str) -> None:
        message = refusal({"column": "name", "values": ["A", "B", item, 9]})
        assert "'values'" in message and "item 3" in message and shown in message

    def test_text_that_is_a_list_is_refused_naming_the_field(self) -> None:
        assert "'text'" in refusal({"column": "name", "text": ["A", "B"]})

    def test_refusals_happen_at_load_before_anything_runs(self) -> None:
        document = {"name": "x", "steps": [{"id": "s", "tool": "list_to_rows", "config": {"column": "n", "values": [1]}}]}
        with pytest.raises(ConfigError, match="item 1"):
            load_pipeline(document)


def _pipeline(text_or_values: str) -> dict[str, Any]:
    return {
        "name": "Names to add",
        "steps": [
            {"id": "typed", "tool": "list_to_rows", "config": {text_or_values: "${rules.names}", "column": "name"}},
            {
                "id": "known",
                "tool": "read_csv",
                "config": {"path": "known.csv"},
            },
            {
                "id": "add",
                "tool": "join",
                "config": {"left_keys": ["name"], "right_keys": ["partner"]},
                "inputs": {"left": "typed.rows", "right": "known.rows"},
            },
            {"id": "save", "tool": "write_csv", "config": {"path": "out/joined.csv", "overwrite": True, "allow_empty": True}, "inputs": {"rows": "add.joined"}},
            {"id": "rest", "tool": "write_csv", "config": {"path": "out/right_only.csv", "overwrite": True, "allow_empty": True}, "inputs": {"rows": "add.right_only"}},
        ],
    }


class TestEndToEnd:
    """list_to_rows then a join, with the list set for the run."""

    @pytest.fixture
    def project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        import yaml

        root = tmp_path / "project"
        (root / "pipelines").mkdir(parents=True)
        (root / "chains").mkdir()
        (root / "out").mkdir()
        (root / "etl-project.yaml").write_text("{}\n", encoding="utf8")
        (root / "known.csv").write_text("partner,region\nPARTNER A,North\nPARTNER B,South\nPARTNER C,East\n", encoding="utf8")
        (root / "pipelines" / "by_text.yaml").write_text(yaml.safe_dump(_pipeline("text")), encoding="utf8")
        (root / "pipelines" / "by_list.yaml").write_text(yaml.safe_dump(_pipeline("values")), encoding="utf8")
        (root / "chains" / "text_chain.yaml").write_text('parameters:\n  names: ""\npipelines:\n  - name: by_text\n', encoding="utf8")
        (root / "chains" / "list_chain.yaml").write_text("parameters:\n  names: []\npipelines:\n  - name: by_list\n", encoding="utf8")
        monkeypatch.chdir(root)
        return root

    @staticmethod
    def _read(root: Path, name: str) -> pl.DataFrame:
        return pl.read_csv(root / "out" / name, infer_schema=False)

    @pytest.mark.parametrize("chain", ["text_chain", "list_chain"])
    def test_two_names_set_for_the_run_give_the_joined_and_right_only_rows(self, project: Path, chain: str) -> None:
        assert main(["run", chain, "--write", "--yes", "--set", "names=PARTNER A; PARTNER C"]) == 0
        joined = self._read(project, "joined.csv").sort("name")
        assert joined.to_dicts() == [
            {"name": "PARTNER A", "region": "North"},
            {"name": "PARTNER C", "region": "East"},
        ]
        assert self._read(project, "right_only.csv")["partner"].to_list() == ["PARTNER B"]

    @pytest.mark.parametrize("chain", ["text_chain", "list_chain"])
    def test_an_empty_setting_runs_cleanly_and_joins_nothing(self, project: Path, chain: str) -> None:
        assert main(["run", chain, "--write", "--yes", "--set", "names="]) == 0
        assert self._read(project, "joined.csv").height == 0
        assert self._read(project, "joined.csv").columns == ["name", "region"]
        assert self._read(project, "right_only.csv")["partner"].to_list() == ["PARTNER A", "PARTNER B", "PARTNER C"]

    def test_the_viewer_shows_as_many_rows_as_were_typed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "known.csv").write_text("partner\nPARTNER A\n", encoding="utf8")
        (tmp_path / "out").mkdir()
        monkeypatch.chdir(tmp_path)
        for typed, height in (("", 0), ("PARTNER A", 1), ("PARTNER A;PARTNER B", 2)):
            trace = run_pipeline(load_pipeline(_pipeline("text"), rules={"names": typed}), until="add")
            frame = trace.frame("typed.rows")
            assert (frame.height, frame.columns) == (height, ["name"])

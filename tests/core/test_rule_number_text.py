"""A number in a rules file keeps the text it was written as, so beside an exact decimal it is exact.

The rules pinned here, each with its mirror:

- A rule written 1.10 in a rules file is written into an expression as 1.10: beside a Decimal(38, 2)
  column the product has 2 + 2 places, as with 1.10 typed into the expression. Written 1.1 it has
  2 + 1. A number past what a float holds keeps every digit.
- A rule holding a whole number stays a whole number: the product keeps the column's places.
- A float column times the rule is the float it always was, and a whole-number column times a rule
  with a point is still a float: the point stays even when the places are 0 (5. stays 5.).
- The same holds for 'rules:' written in the project settings file and for the "value and why" form.
- Rules given in code, as plain floats, are written as before (1.10 is 1.1).
- A reference that is the whole field gets a plain float, not the number with its text.
- Inside quotes a number rule is still refused, as before.
- Underscores, a leading + or ., and an exponent are written as one plain decimal; .inf, a number
  YAML reads as text (1e-05) and a sexagesimal number are left as YAML gives them.
"""

import copy
import pickle
from decimal import Decimal
from pathlib import Path

import polars as pl
import pytest
import yaml

from dantron_etl.authoring import ConfigField, Ports, run_tool
from dantron_etl.errors import PipelineError
from dantron_etl.rules import WrittenNumber, number_text_loader, resolve_rules
from dantron_etl.tools.formula import Formula
from dantron_etl.viewer.project import load_project, pipeline_rules

FRAME = pl.DataFrame(
    {
        "a": [Decimal("10.00"), Decimal("3.33")],
        "b": [Decimal("1.00"), Decimal("0.11")],
        "f": [10.0, 3.33],
        "n": [3, 4],
    },
    schema={"a": pl.Decimal(38, 2), "b": pl.Decimal(38, 2), "f": pl.Float64, "n": pl.Int64},
)


def read_rules(text: str) -> dict:
    return yaml.load(text, Loader=number_text_loader())


def worked_out(expression: str, rules: dict) -> tuple[str, pl.Series]:
    """The expression as the rules write it, and the column formula gives for it over FRAME."""
    tool = Formula()
    config = resolve_rules(tool.config_template(), {"columns": [{"name": "out", "value": expression}]}, rules, "priced")
    out = run_tool(tool, Ports({"rows": FRAME}), config)["rows"]["out"]
    return config["columns"][0]["value"], out


class TestBesideAnExactDecimal:
    def test_a_rule_written_with_two_places_keeps_them(self) -> None:
        written, out = worked_out("([a] - [b]) * ${rules.rate}", read_rules("rate: 1.10\n"))
        assert written == "([a] - [b]) * 1.10"
        assert out.dtype == pl.Decimal(38, 4) and out.to_list() == [Decimal("9.9000"), Decimal("3.5420")]

    def test_written_with_one_place_it_has_one(self) -> None:
        written, out = worked_out("([a] - [b]) * ${rules.rate}", read_rules("rate: 1.1\n"))
        assert written == "([a] - [b]) * 1.1" and out.dtype == pl.Decimal(38, 3)

    def test_a_rule_past_what_a_float_holds_keeps_every_digit(self) -> None:
        written, out = worked_out("[a] * ${rules.rate}", read_rules("rate: 12345678901234567.25\n"))
        assert written == "[a] * 12345678901234567.25"
        assert out.to_list()[0] == Decimal("123456789012345672.5000")

    def test_a_whole_number_rule_stays_a_whole_number(self) -> None:
        written, out = worked_out("([a] - [b]) * ${rules.rate}", read_rules("rate: 2\n"))
        assert written == "([a] - [b]) * 2"
        assert out.dtype == pl.Decimal(38, 2) and out.to_list() == [Decimal("18.00"), Decimal("6.44")]


class TestTheMirrorFloatsAreAsBefore:
    def test_a_float_column_times_the_rule_is_the_float_it_was(self) -> None:
        _, out = worked_out("[f] * ${rules.rate}", read_rules("rate: 1.10\n"))
        assert out.dtype == pl.Float64 and out.to_list() == [10.0 * 1.10, 3.33 * 1.10]

    def test_a_whole_number_column_times_a_rule_with_a_point_is_a_float(self) -> None:
        written, out = worked_out("[n] * ${rules.rate}", read_rules("rate: 5.\n"))
        assert written == "[n] * 5." and out.dtype == pl.Float64 and out.to_list() == [15.0, 20.0]

    def test_rules_given_in_code_are_written_as_before(self) -> None:
        written, out = worked_out("([a] - [b]) * ${rules.rate}", {"rate": 1.10})
        assert written == "([a] - [b]) * 1.1" and out.dtype == pl.Decimal(38, 3)

    def test_a_reference_that_is_the_whole_field_gets_a_plain_float(self) -> None:
        template = {"tolerance": ConfigField(type="number", description="A number."), "list": ConfigField(type="array", description="A list.")}
        rules = read_rules("rate: 1.10\nrates: [0.5, 2.50]\n")
        resolved = resolve_rules(template, {"tolerance": "${rules.rate}", "list": "${rules.rates}"}, rules, "step")
        assert type(resolved["tolerance"]) is float and resolved["tolerance"] == 1.1
        assert [type(item) for item in resolved["list"]] == [float, float]

    def test_inside_quotes_a_number_rule_is_still_refused(self) -> None:
        with pytest.raises(PipelineError, match="rule 'rate' inside quotes.*a decimal"):
            worked_out("concat([a], '${rules.rate}')", read_rules("rate: 1.10\n"))


@pytest.mark.parametrize(
    ("written", "text"),
    [("1_000.50", "1000.50"), ("1_.2_5", "1.25"), ("+1.25", "1.25"), (".5", "0.5"), ("-0.50", "-0.50"), ("1.5e-3", "0.0015"), ("-1.0e+5", "-100000."), ("0.0", "0.0")],
)
def test_each_spelling_yaml_reads_as_a_decimal_is_written_as_one_plain_decimal(written: str, text: str) -> None:
    value = read_rules(f"rate: {written}\n")["rate"]
    assert isinstance(value, WrittenNumber) and value.text == text and value == yaml.safe_load(f"rate: {written}\n")["rate"]
    assert Decimal(text) == Decimal(written.replace("_", ""))


@pytest.mark.parametrize("written", [".inf", "-.inf", ".nan", "1e-05", "1:30.5", "'1.10'", "2"])
def test_what_is_not_a_plain_decimal_is_left_as_yaml_gives_it(written: str) -> None:
    value = read_rules(f"rate: {written}\n")["rate"]
    plain = yaml.safe_load(f"rate: {written}\n")["rate"]
    assert type(value) is type(plain) and (value == plain or value != value)


def test_the_number_keeps_its_text_when_copied_or_pickled() -> None:
    value = read_rules("rate: 1.10\n")["rate"]
    for copied in (copy.deepcopy(value), pickle.loads(pickle.dumps(value))):
        assert isinstance(copied, WrittenNumber) and copied.text == "1.10" and copied == 1.1


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf8"))


_FLOW = "name: priced\nsteps:\n  - id: rows\n    tool: read_csv\n    config: {path: rows.csv}\n  - id: priced\n    tool: formula\n    config:\n      columns: [{name: out, value: '[a] * ${rules.rate}'}]\n    inputs: {rows: rows.rows}\n  - id: saved\n    tool: write_csv\n    config: {path: out.csv, overwrite: true}\n    inputs: {rows: priced.rows}\n"


@pytest.mark.parametrize(
    ("settings", "rules_file"),
    [
        ("pipelines:\n  priced:\n    rules_file: config/rules.yaml\n", "rate: 1.10\n"),
        ("pipelines:\n  priced:\n    rules_file: config/rules.yaml\n", "rate: {value: 1.10, why: The rate agreed with Partner A.}\n"),
        ("pipelines:\n  priced:\n    rules: {rate: 1.10}\n", None),
    ],
    ids=["rules-file", "value-and-why", "settings-file"],
)
def test_a_project_reads_its_rules_keeping_the_text(tmp_path: Path, settings: str, rules_file: str | None) -> None:
    _write(tmp_path / "etl-project.yaml", settings)
    if rules_file is not None:
        _write(tmp_path / "config" / "rules.yaml", rules_file)
    _write(tmp_path / "pipelines" / "priced.yaml", _FLOW)
    project = load_project(tmp_path)
    rate = pipeline_rules(project, project.pipelines["priced"])["rate"]
    assert isinstance(rate, WrittenNumber) and rate.text == "1.10"


def test_a_pipeline_beside_its_own_settings_file_reads_its_rules_keeping_the_text(tmp_path: Path) -> None:
    _write(tmp_path / "etl-project.yaml", "")
    _write(tmp_path / "pipelines" / "priced.yaml", _FLOW)
    _write(tmp_path / "pipelines" / "priced" / "settings.yaml", "rules: {rate: 1.10}\n")
    project = load_project(tmp_path)
    rate = pipeline_rules(project, project.pipelines["priced"])["rate"]
    assert isinstance(rate, WrittenNumber) and rate.text == "1.10"

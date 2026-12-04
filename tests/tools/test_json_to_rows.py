"""Tests for json_to_rows: one row per item of a JSON list held in a text column.

The rules pinned here, each with its mirror:

- Each object in a parent's list is one row on `rows`: the 'keep' columns in their order, then
  'position_column' (1, 2, 3 within each parent), then the item's keys in first-seen order. Rows
  come in parent order, then list order. Without 'position_column' or with keep: [] those columns
  are simply not there.
- A list that is [] and a null cell send the whole input row, every column unchanged, to
  `no_items`; a parent with items is on `rows` only, never on `no_items`.
- Zero input rows, and every parent empty or null, give the same shape: keep and position (and
  the 'fields' columns, typed by column_types or as text, or the value column) with no rows.
  Without 'fields', no item columns.
- Item keys become columns exactly as read_json makes them: nested keys dotted, a list kept as
  JSON text, a missing key null, the type worked out from every item, or set by column_types; a
  decimal is exact under Decimal (10.50 stays 10.50) and String, Float64 when worked out.
- A list kept as text is turned into rows by a second json_to_rows step in a pipeline run.
- 'fields' picks keys in its order; a field an item lacks is refused naming the row, or null with
  missing_columns: fill_blank; a field no item has is refused even then, unless
  missing_everywhere: fill_blank. A field holding an object is refused; one holding a list of
  objects is kept as text (read_json refuses that one).
- 'value_column' reads a list of plain values; an object is then refused; without it a plain value
  is refused; a list mixing both is refused either way.
- Refused per row at run time, naming the row number, its keep values and what it held, all rows
  counted and the first few shown: bad JSON (with line and column), blank text, JSON that is not a
  list, a repeated key, NaN and Infinity, a column given twice by a dotted and a nested key, an
  item key that clashes with keep or position_column.
- 'records_at' reads the list at a dotted path inside each row's JSON (a key holding dots read
  whole); a path missing, or holding null, [] or {}, sends the row to `no_items`, while a list
  there gives rows; a plain value there is refused naming the row. Without it the top-level rules
  stand: an object at the top is refused.
- 'key_column' reads an object of objects: one row per inner object in document order, its key as
  text, numbered by position_column. Without it an object is refused saying to give it; with it a
  non-empty list is refused, an empty list or object goes to `no_items`, and an inner plain value
  is refused, unless value_column, which then reads a map as key/value rows (an object there
  refused, a mix refused). The key column is there with no rows too. It clashes by name with keep,
  position_column, value_column, 'column', fields, column_types and an item key.
- Refused on the schema, with rows and with none: a 'column' that is not text, a missing column.
- Refused at load: keep naming 'column' or a column twice; position or value column naming
  'column', a keep column, or each other; fields clashing with keep or position; value_column
  with fields, missing_columns or column_types for another column; column_types naming a keep
  column; fill_blank without fields.
"""

import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl import get_tool, load_pipeline, run_pipeline
from dantron_etl.authoring import ConfigError, DataError, Ports, check_tool, run_tool

TOOL = get_tool("json_to_rows")

A1 = '[{"sku": "P1", "qty": 2, "amount": 10.50}, {"sku": "P2", "qty": 1, "amount": 4.00}]'


def orders(*lines: str | None, ids: list[str] | None = None) -> pl.DataFrame:
    order_ids = ids if ids is not None else [f"A-{number}" for number in range(1, len(lines) + 1)]
    return pl.DataFrame(
        {"order_id": order_ids, "placed_on": ["2026-01-05"] * len(lines), "lines": list(lines)},
        schema={"order_id": pl.String, "placed_on": pl.String, "lines": pl.String},
    )


def run(frame: pl.DataFrame, **config: Any) -> Ports:
    settings = {"column": "lines", "keep": ["order_id"], **config}
    return run_tool(TOOL, Ports({"rows": frame}), settings)


def rows(frame: pl.DataFrame, **config: Any) -> pl.DataFrame:
    return run(frame, **config)["rows"]


def data_refusal(frame: pl.DataFrame, **config: Any) -> DataError:
    with pytest.raises(DataError) as caught:
        run(frame, **config)
    return caught.value


def config_refusal(frame: pl.DataFrame, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        run(frame, **config)
    return str(caught.value)


class TestTheTool:
    def test_it_conforms_and_every_worked_example_runs(self) -> None:
        check_tool(TOOL)

    def test_it_is_a_transform_with_one_input_and_two_outputs(self) -> None:
        assert (TOOL.category, TOOL.input_ports, TOOL.output_ports) == ("transform", ("rows",), ("rows", "no_items"))

    def test_the_help_names_the_sql_operation_and_the_per_row_exception(self) -> None:
        notes = " ".join(TOOL.help().notes)
        assert "jsonb_array_elements" in notes
        assert "format_number" in notes and "one row at a time" in notes


class TestItemsBecomeRows:
    def test_the_worked_example(self) -> None:
        frame = orders(A1, "[]", None)
        out = run(frame, position_column="line_number")
        assert out["rows"].to_dicts() == [
            {"order_id": "A-1", "line_number": 1, "sku": "P1", "qty": 2, "amount": 10.5},
            {"order_id": "A-1", "line_number": 2, "sku": "P2", "qty": 1, "amount": 4.0},
        ]
        assert out["rows"].schema == {
            "order_id": pl.String, "line_number": pl.Int64, "sku": pl.String, "qty": pl.Int64, "amount": pl.Float64,
        }
        assert out["no_items"].equals(frame.slice(1, 2))

    def test_rows_come_in_parent_order_then_list_order_with_positions_per_parent(self) -> None:
        frame = orders('[{"n": "b1"}, {"n": "b2"}, {"n": "b3"}]', '[{"n": "a1"}]', '[{"n": "c1"}, {"n": "c2"}]')
        out = rows(frame, position_column="p")
        assert out.select("order_id", "p", "n").rows() == [
            ("A-1", 1, "b1"), ("A-1", 2, "b2"), ("A-1", 3, "b3"), ("A-2", 1, "a1"), ("A-3", 1, "c1"), ("A-3", 2, "c2"),
        ]

    def test_keep_columns_come_first_in_the_order_written(self) -> None:
        out = rows(orders(A1), keep=["placed_on", "order_id"])
        assert out.columns == ["placed_on", "order_id", "sku", "qty", "amount"]

    def test_keep_empty_and_no_position_gives_only_the_item_columns(self) -> None:
        assert rows(orders(A1), keep=[]).columns == ["sku", "qty", "amount"]

    def test_item_columns_come_in_first_seen_order_and_a_missing_key_is_null(self) -> None:
        out = rows(orders('[{"a": 1}, {"b": "x", "a": 2}]', '[{"c": true}]'))
        assert out.columns == ["order_id", "a", "b", "c"]
        assert out.select("a", "b", "c").rows() == [(1, None, None), (2, "x", None), (None, None, True)]

    def test_a_parent_with_items_is_not_on_no_items(self) -> None:
        out = run(orders(A1, A1))
        assert out["no_items"].height == 0
        assert out["no_items"].columns == ["order_id", "placed_on", "lines"]


class TestNoItems:
    def test_empty_list_and_null_go_whole_to_no_items_and_nowhere_else(self) -> None:
        frame = orders("[]", A1, None, " [ ] ")
        out = run(frame)
        assert out["no_items"].to_dicts() == [frame.row(i, named=True) for i in (0, 2, 3)]
        assert set(out["rows"]["order_id"]) == {"A-2"}

    @pytest.mark.parametrize("frame", [orders(), orders("[]", None)], ids=["zero rows", "every parent empty"])
    def test_zero_rows_and_all_empty_give_the_same_shape(self, frame: pl.DataFrame) -> None:
        out = run(frame, keep=["order_id", "placed_on"], position_column="n")
        assert out["rows"].height == 0
        assert out["rows"].schema == {"order_id": pl.String, "placed_on": pl.String, "n": pl.Int64}
        assert out["no_items"].schema == frame.schema
        assert out["no_items"].height == frame.height

    @pytest.mark.parametrize("frame", [orders(), orders("[]", None)], ids=["zero rows", "every parent empty"])
    def test_with_fields_the_columns_are_there_typed_or_as_text(self, frame: pl.DataFrame) -> None:
        out = rows(frame, fields=["sku", "amount"], column_types=[{"column": "amount", "type": "Decimal", "places": 2}])
        assert out.schema == {"order_id": pl.String, "sku": pl.String, "amount": pl.Decimal(38, 2)}

    @pytest.mark.parametrize("frame", [orders(), orders("[]", None)], ids=["zero rows", "every parent empty"])
    def test_with_value_column_it_is_there(self, frame: pl.DataFrame) -> None:
        assert rows(frame, value_column="v").schema == {"order_id": pl.String, "v": pl.String}
        typed = rows(frame, value_column="v", column_types=[{"column": "v", "type": "Int64"}])
        assert typed.schema == {"order_id": pl.String, "v": pl.Int64}

    def test_without_fields_no_items_means_no_item_columns(self) -> None:
        assert rows(orders("[]"), column_types=[{"column": "sku", "type": "String"}]).columns == ["order_id"]


class TestReadAsReadJsonReads:
    def test_nested_keys_are_dotted_and_a_list_is_kept_as_json_text(self) -> None:
        out = rows(orders('[{"sku": "P1", "rate": {"v": 1.5, "unit": "EUR"}, "taxes": [{"code": "T1", "amount": 0.10}]}]'))
        assert out.columns == ["order_id", "sku", "rate.v", "rate.unit", "taxes"]
        assert out["taxes"].to_list() == ['[{"code": "T1", "amount": 0.10}]']

    def test_a_decimal_is_exact_under_decimal_and_string_and_float_when_worked_out(self) -> None:
        frame = orders('[{"amount": 10.50}, {"amount": 12345678901234567.89}]')
        exact = rows(frame, column_types=[{"column": "amount", "type": "Decimal", "places": 2}])
        assert exact["amount"].to_list() == [Decimal("10.50"), Decimal("12345678901234567.89")]
        assert rows(frame, column_types=[{"column": "amount", "type": "String"}])["amount"].to_list() == [
            "10.50", "12345678901234567.89",
        ]
        assert rows(frame)["amount"].dtype == pl.Float64

    def test_a_type_is_worked_out_across_every_parent(self) -> None:
        assert rows(orders('[{"q": 1}]', '[{"q": 2.5}]'))["q"].to_list() == [1.0, 2.5]
        with pytest.raises(DataError, match="cannot work out the type of column 'q'"):
            run(orders('[{"q": 1}]', '[{"q": "x"}]'))

    def test_column_types_naming_a_key_no_item_has_is_refused(self) -> None:
        assert "no record has" in config_refusal(orders(A1), column_types=[{"column": "skus", "type": "String"}])

    def test_a_value_in_one_item_and_an_object_in_another_is_refused(self) -> None:
        with pytest.raises(DataError, match="'rate'"):
            run(orders('[{"rate": 1}, {"rate": {"v": 2}}]'))

    def test_a_dotted_key_and_a_nested_key_giving_one_column_is_refused_naming_the_row(self) -> None:
        error = data_refusal(orders(A1, '[{"a": 1}, {"a.b": 1, "a": {"b": 2}}]'))
        assert error.examples[0]["input row"] == 2
        assert "item 2 gives column 'a.b' twice" in error.examples[0]["problem"]


class TestSecondLevel:
    def test_a_list_kept_as_text_is_turned_into_rows_by_a_second_step(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        source = (
            b'[{"order_id": "A-1", "lines": [{"sku": "P1", "taxes": [{"code": "T1", "amount": 0.10}, '
            b'{"code": "T2", "amount": 0.25}]}, {"sku": "P2", "taxes": []}]}]'
        )
        (tmp_path / "orders.json").write_bytes(source)
        monkeypatch.chdir(tmp_path)
        document = {
            "name": "Order lines and their taxes",
            "steps": [
                {"id": "orders", "tool": "read_json", "config": {"path": "orders.json"}},
                {
                    "id": "lines",
                    "tool": "json_to_rows",
                    "config": {"column": "lines", "keep": ["order_id"], "position_column": "line"},
                    "inputs": {"rows": "orders.rows"},
                },
                {
                    "id": "taxes",
                    "tool": "json_to_rows",
                    "config": {
                        "column": "taxes",
                        "keep": ["order_id", "line", "sku"],
                        "column_types": [{"column": "amount", "type": "Decimal", "places": 2}],
                    },
                    "inputs": {"rows": "lines.rows"},
                },
                {"id": "save", "tool": "write_csv", "config": {"path": "taxes.csv"}, "inputs": {"rows": "taxes.rows"}},
            ],
        }
        trace = run_pipeline(load_pipeline(document), until="taxes")
        assert trace.frame("taxes.rows").rows() == [
            ("A-1", 1, "P1", "T1", Decimal("0.10")),
            ("A-1", 1, "P1", "T2", Decimal("0.25")),
        ]
        assert trace.frame("taxes.no_items")["sku"].to_list() == ["P2"]


class TestFields:
    def test_fields_pick_keys_in_their_order_dotted_reaching_in(self) -> None:
        out = rows(orders('[{"sku": "P1", "rate": {"v": 2}, "note": "x"}]'), fields=["rate.v", "sku"])
        assert out.columns == ["order_id", "rate.v", "sku"]
        assert out.row(0) == ("A-1", 2, "P1")

    def test_a_field_an_item_lacks_is_refused_naming_the_row(self) -> None:
        error = data_refusal(orders(A1, '[{"sku": "P3"}]'), fields=["sku", "qty"])
        assert (error.offending_rows, error.examples[0]["input row"], error.examples[0]["order_id"]) == (1, 2, "A-2")
        assert "found no 'qty' (fields) in record 1" in error.examples[0]["problem"]

    def test_fill_blank_makes_a_missing_field_null(self) -> None:
        out = rows(orders(A1, '[{"sku": "P3"}]'), fields=["sku", "qty"], missing_columns="fill_blank")
        assert out["qty"].to_list() == [2, 1, None]

    def test_a_field_no_item_has_is_refused_even_with_fill_blank(self) -> None:
        message = config_refusal(orders(A1), fields=["sku", "skuu"], missing_columns="fill_blank")
        assert "'skuu'" in message and "missing_everywhere: fill_blank" in message

    def test_missing_everywhere_fill_blank_gives_a_blank_column_typed_or_text(self) -> None:
        settings = {"fields": ["sku", "discount"], "missing_columns": "fill_blank", "missing_everywhere": "fill_blank"}
        assert rows(orders(A1), **settings)["discount"].dtype == pl.String
        typed = rows(orders(A1), **settings, column_types=[{"column": "discount", "type": "Decimal", "places": 2}])
        assert typed["discount"].to_list() == [None, None] and typed["discount"].dtype == pl.Decimal(38, 2)

    def test_fill_blank_and_missing_everywhere_are_refused_without_their_partner(self) -> None:
        assert "only used with 'fields'" in config_refusal(orders(A1), missing_columns="fill_blank")
        assert "missing_columns" in config_refusal(orders(A1), fields=["sku"], missing_everywhere="fill_blank")

    def test_a_field_holding_an_object_is_refused_and_a_list_of_objects_is_kept_as_text(self) -> None:
        frame = orders('[{"sku": "P1", "rate": {"v": 2}, "taxes": [{"code": "T1"}]}]')
        error = data_refusal(frame, fields=["rate"])
        assert "found an object in field 'rate'" in error.examples[0]["problem"]
        assert rows(frame, fields=["taxes"])["taxes"].to_list() == ['[{"code": "T1"}]']

    def test_column_types_must_name_a_field(self) -> None:
        assert "does not name" in config_refusal(orders(A1), fields=["sku"], column_types=[{"column": "qty", "type": "Int64"}])


class TestValueColumn:
    def test_plain_values_are_one_row_each_typed_from_the_values(self) -> None:
        out = rows(orders("[1, 2]", "[3, null]"), value_column="n", position_column="p")
        assert out.rows() == [("A-1", 1, 1), ("A-1", 2, 2), ("A-2", 1, 3), ("A-2", 2, None)]
        assert out["n"].dtype == pl.Int64

    def test_column_types_types_the_value_column(self) -> None:
        out = rows(orders("[10.50, 4]"), value_column="n", column_types=[{"column": "n", "type": "Decimal", "places": 2}])
        assert out["n"].to_list() == [Decimal("10.50"), Decimal("4.00")]

    def test_a_list_value_is_kept_as_json_text(self) -> None:
        assert rows(orders('[["a", "b"], ["c"]]'), value_column="n")["n"].to_list() == ['["a", "b"]', '["c"]']

    def test_an_object_under_value_column_is_refused(self) -> None:
        error = data_refusal(orders('[{"a": 1}]'), value_column="n")
        assert "has an object as item 1 (keys: a)" in error.examples[0]["problem"]

    def test_a_plain_value_without_value_column_is_refused(self) -> None:
        error = data_refusal(orders('["North"]'))
        assert "has text as item 1, not an object" in error.examples[0]["problem"]
        assert "value_column" in error.examples[0]["problem"]

    @pytest.mark.parametrize("value_column", [None, "n"])
    def test_a_list_mixing_both_is_refused_either_way(self, value_column: str | None) -> None:
        error = data_refusal(orders('[{"a": 1}, 2]'), value_column=value_column)
        assert "mixing objects and plain values" in error.examples[0]["problem"]


class TestRowRefusals:
    @pytest.mark.parametrize(
        ("text", "problem"),
        [
            ('[{"a": 1}', "is not valid JSON: Expecting ',' delimiter at line 1, column 10"),
            ("", "is blank, which is not valid JSON"),
            ("   ", "is blank, which is not valid JSON"),
            ('{"a": 1}', "holds an object (keys: a) where the list should be. To read each inner object as a row, give key_column"),
            ("7", "holds a whole number, not a list"),
            ('"x"', "holds text, not a list"),
            ("true", "holds true/false, not a list"),
            ('[{"a": 1, "a": 2}]', "naming the key 'a' twice"),
            ('[{"a": NaN}]', "NaN is not a number JSON allows"),
            ('[{"a": Infinity}]', "Infinity is not a number JSON allows"),
        ],
    )
    def test_a_bad_row_is_refused_naming_its_number_keep_values_and_text(self, text: str, problem: str) -> None:
        error = data_refusal(orders(A1, text))
        assert (error.offending_rows, error.total_rows) == (1, 2)
        shown = error.examples[0]
        assert (shown["input row"], shown["order_id"], shown["held"]) == (2, "A-2", text)
        assert problem in shown["problem"]
        assert "column 'lines'" in str(error)

    def test_every_bad_row_is_counted_and_the_first_five_shown(self) -> None:
        error = data_refusal(orders(*(["{}"] * 7 + [A1])))
        assert (error.offending_rows, len(error.examples)) == (7, 5)
        assert [shown["input row"] for shown in error.examples] == [1, 2, 3, 4, 5]

    def test_with_keep_empty_the_row_is_named_by_number_only(self) -> None:
        error = data_refusal(orders("{}"), keep=[])
        assert set(error.examples[0]) == {"input row", "problem", "held"}

    def test_long_text_is_shortened_saying_its_length(self) -> None:
        text = "{" + '"a": 1, ' * 20 + '"b": 2}'
        held = data_refusal(orders(text)).examples[0]["held"]
        assert held.startswith(text[:60]) and held.endswith(f"... ({len(text)} characters)")

    def test_an_item_key_clashing_with_keep_is_refused_naming_the_key_and_rows(self) -> None:
        error = data_refusal(orders(A1, '[{"order_id": "X"}]', '[{"order_id": "Y"}]'))
        assert "item key 'order_id'" in str(error) and "'keep'" in str(error)
        assert [shown["input row"] for shown in error.examples] == [2, 3]

    def test_an_item_key_clashing_with_position_column_is_refused(self) -> None:
        error = data_refusal(orders('[{"line": 1}]'), position_column="line")
        assert "item key 'line'" in str(error) and "position_column" in str(error)

    def test_a_key_named_like_an_input_column_not_kept_is_fine(self) -> None:
        assert rows(orders('[{"placed_on": "2026-02-01"}]'))["placed_on"].to_list() == ["2026-02-01"]

    def test_items_with_no_keys_and_no_column_to_show_them_are_refused(self) -> None:
        with pytest.raises(DataError, match="nothing to show"):
            run(orders("[{}, {}]"), keep=[])
        assert rows(orders("[{}, {}]"), keep=[], position_column="p")["p"].to_list() == [1, 2]


INFO_7 = '{"items": {"0": {"sku": "X-1", "cost": "1050"}, "1": {"sku": "X-2", "cost": "400"}}}'


def infos(*texts: str | None) -> pl.DataFrame:
    return pl.DataFrame({"id": list(range(7, 7 + len(texts))), "info": list(texts)}, schema={"id": pl.Int64, "info": pl.String})


def read_info(frame: pl.DataFrame, **config: Any) -> Ports:
    return run_tool(TOOL, Ports({"rows": frame}), {"column": "info", "keep": ["id"], **config})


def info_refusal(frame: pl.DataFrame, **config: Any) -> DataError:
    with pytest.raises(DataError) as caught:
        read_info(frame, **config)
    return caught.value


class TestRecordsAt:
    def test_the_object_of_objects_example(self) -> None:
        frame = infos(INFO_7, '{"items": []}', '{"other": 1}')
        out = read_info(frame, records_at="items", key_column="item_key")
        assert out["rows"].columns == ["id", "item_key", "sku", "cost"]
        assert out["rows"].rows() == [(7, "0", "X-1", "1050"), (7, "1", "X-2", "400")]
        assert out["no_items"].equals(frame.slice(1, 2))

    def test_a_list_at_the_path_gives_rows_and_a_missing_path_goes_to_no_items(self) -> None:
        out = read_info(infos('{"items": [{"a": 1}, {"a": 2}]}', '{"other": [{"a": 3}]}'), records_at="items")
        assert out["rows"].rows() == [(7, 1), (7, 2)]
        assert out["no_items"]["id"].to_list() == [8]

    @pytest.mark.parametrize("held", ["null", "[]", "{}"])
    def test_null_an_empty_list_or_an_empty_object_at_the_path_goes_to_no_items(self, held: str) -> None:
        out = read_info(infos(f'{{"items": {held}}}', '{"items": [{"a": 1}]}'), records_at="items")
        assert out["no_items"]["id"].to_list() == [7]
        assert out["rows"]["id"].to_list() == [8]

    @pytest.mark.parametrize(("held", "kind"), [('"x"', "text"), ("12", "a whole number"), ("1.5", "a decimal"), ("true", "true/false")])
    def test_a_plain_value_at_the_path_is_refused_naming_the_row(self, held: str, kind: str) -> None:
        error = info_refusal(infos('{"items": []}', f'{{"items": {held}}}'), records_at="items")
        assert error.examples[0]["input row"] == 2 and error.examples[0]["id"] == 8
        assert error.examples[0]["problem"] == f"holds {kind} at records_at 'items', not a list"

    def test_a_dotted_path_reaches_in_and_a_key_holding_dots_is_read_whole(self) -> None:
        assert read_info(infos('{"data": {"items": [{"a": 1}]}}'), records_at="data.items")["rows"]["a"].to_list() == [1]
        assert read_info(infos('{"data.items": [{"a": 2}]}'), records_at="data.items")["rows"]["a"].to_list() == [2]

    def test_json_that_is_not_an_object_has_no_such_path(self) -> None:
        assert read_info(infos('[{"a": 1}]'), records_at="items")["no_items"]["id"].to_list() == [7]

    def test_without_records_at_an_object_at_the_top_is_refused(self) -> None:
        problem = info_refusal(infos('{"items": [{"a": 1}]}')).examples[0]["problem"]
        assert "holds an object (keys: items) where the list should be" in problem

    def test_fields_and_value_column_read_at_the_path(self) -> None:
        picked = read_info(infos('{"items": [{"a": 1, "b": 2}]}'), records_at="items", fields=["b"])["rows"]
        assert picked.columns == ["id", "b"]
        assert read_info(infos('{"items": ["x", "y"]}'), records_at="items", value_column="v")["rows"]["v"].to_list() == ["x", "y"]


class TestKeyColumn:
    def test_inner_objects_are_rows_in_document_order_with_their_key_as_text(self) -> None:
        out = read_info(infos('{"b": {"n": 1}, "a": {"n": 2}}'), key_column="k", position_column="p")["rows"]
        assert out.columns == ["id", "p", "k", "n"]
        assert out.rows() == [(7, 1, "b", 1), (7, 2, "a", 2)]
        assert out["k"].dtype == pl.String

    @pytest.mark.parametrize("records_at", [None, "items"])
    def test_an_object_without_key_column_is_refused_saying_to_give_it(self, records_at: str | None) -> None:
        text = '{"items": {"0": {"a": 1}}}' if records_at else '{"0": {"a": 1}}'
        problem = info_refusal(infos(text), records_at=records_at).examples[0]["problem"]
        assert "give key_column to read an object of objects" in problem

    def test_a_list_with_key_column_is_refused_and_without_it_read(self) -> None:
        problem = info_refusal(infos('[{"a": 1}]'), key_column="k").examples[0]["problem"]
        assert "a list has no keys" in problem
        assert read_info(infos('[{"a": 1}]'))["rows"]["a"].to_list() == [1]

    @pytest.mark.parametrize("text", ["[]", "{}"])
    def test_an_empty_list_or_object_with_key_column_goes_to_no_items(self, text: str) -> None:
        out = read_info(infos(text, '{"x": {"a": 1}}'), key_column="k")
        assert out["no_items"]["id"].to_list() == [7]
        assert out["rows"].rows() == [(8, "x", 1)]

    def test_an_empty_object_at_the_top_without_key_column_is_still_refused(self) -> None:
        assert "holds an object (keys: none)" in info_refusal(infos("{}")).examples[0]["problem"]

    def test_an_inner_plain_value_is_refused_naming_its_key(self) -> None:
        problem = info_refusal(infos('{"0": "x", "1": "y"}'), key_column="k").examples[0]["problem"]
        assert problem.startswith("has text as the item under key '0', not an object")

    def test_a_mix_of_objects_and_plain_values_is_refused(self) -> None:
        problem = info_refusal(infos('{"0": {"a": 1}, "1": 2}'), key_column="k").examples[0]["problem"]
        assert "has an object mixing objects and plain values: the item under key '1' is a whole number" in problem

    def test_with_value_column_a_map_is_key_and_value_rows(self) -> None:
        out = read_info(infos('{"a": 1, "b": 2}'), key_column="k", value_column="v")["rows"]
        assert out.rows() == [(7, "a", 1), (7, "b", 2)]
        problem = info_refusal(infos('{"a": {"x": 1}}'), key_column="k", value_column="v").examples[0]["problem"]
        assert "has an object as the item under key 'a'" in problem
        mixed = info_refusal(infos('{"a": 1, "b": {"x": 1}}'), key_column="k", value_column="v").examples[0]["problem"]
        assert "mixing objects and plain values" in mixed

    def test_fields_pick_keys_of_each_inner_object(self) -> None:
        out = read_info(infos('{"0": {"a": 1, "b": 2}}'), key_column="k", fields=["b"])["rows"]
        assert out.rows() == [(7, "0", 2)]

    def test_an_item_key_named_like_the_key_column_is_refused(self) -> None:
        error = info_refusal(infos('{"0": {"k": 1}}'), key_column="k")
        assert "item key 'k'" in str(error) and "'key_column'" in str(error)

    @pytest.mark.parametrize("texts", [(), ("{}", None)], ids=["zero rows", "every parent empty"])
    def test_the_key_column_is_there_with_no_rows(self, texts: tuple[str | None, ...]) -> None:
        out = read_info(infos(*texts), key_column="k", position_column="p")["rows"]
        assert out.schema == {"id": pl.Int64, "p": pl.Int64, "k": pl.String}
        assert out.height == 0


class TestSchemaRefusals:
    @pytest.mark.parametrize("height", [0, 2])
    def test_a_column_that_is_not_text_is_refused_with_rows_or_none(self, height: int) -> None:
        frame = pl.DataFrame({"order_id": ["A-1"] * height, "lines": [1] * height}, schema={"order_id": pl.String, "lines": pl.Int64})
        message = config_refusal(frame)
        assert "'lines'" in message and "Int64" in message and "not text" in message

    @pytest.mark.parametrize("height", [0, 2])
    def test_a_missing_keep_column_or_source_is_refused_with_rows_or_none(self, height: int) -> None:
        frame = orders(*([A1] * height))
        assert "sku" in config_refusal(frame, keep=["sku"])
        assert "line" in config_refusal(frame, column="line")


class TestLoadRefusals:
    @pytest.mark.parametrize(
        ("config", "words"),
        [
            ({"keep": ["order_id", "lines"]}, "its JSON text would repeat"),
            ({"keep": ["order_id", "order_id"]}, "names 'order_id' twice"),
            ({"position_column": "lines"}, "'position_column' names 'lines', the column"),
            ({"value_column": "lines"}, "'value_column' names 'lines', the column"),
            ({"position_column": "order_id"}, "which config field 'keep' also names"),
            ({"value_column": "order_id"}, "which config field 'keep' also names"),
            ({"position_column": "n", "value_column": "n"}, "both name 'n'"),
            ({"fields": ["order_id"]}, "'fields' names 'order_id', which config field 'keep'"),
            ({"fields": ["sku"], "position_column": "sku"}, "which config field 'position_column'"),
            ({"fields": ["sku", "sku"]}, "names 'sku' twice"),
            ({"value_column": "n", "fields": ["sku"]}, "not both"),
            ({"value_column": "n", "missing_columns": "fill_blank"}, "only used with 'fields'"),
            ({"value_column": "n", "column_types": [{"column": "m", "type": "String"}]}, "that one column only"),
            ({"column_types": [{"column": "order_id", "type": "String"}]}, "which config field 'keep' names"),
            ({"position_column": " "}, "must not be blank"),
            ({"key_column": "order_id"}, "'key_column' names 'order_id', which config field 'keep' also names"),
            ({"key_column": "lines"}, "'key_column' names 'lines', the column"),
            ({"key_column": "n", "position_column": "n"}, "'position_column' and 'key_column' both name 'n'"),
            ({"key_column": "n", "value_column": "n"}, "'value_column' and 'key_column' both name 'n'"),
            ({"key_column": "k", "fields": ["k"]}, "which config field 'key_column'"),
            ({"key_column": "k", "column_types": [{"column": "k", "type": "String"}]}, "which config field 'key_column' names"),
            ({"key_column": " "}, "must not be blank"),
        ],
    )
    def test_refused_at_load(self, config: dict[str, Any], words: str) -> None:
        document = {
            "name": "x",
            "steps": [
                {"id": "typed", "tool": "list_to_rows", "config": {"text": "[]", "column": "lines"}},
                {
                    "id": "s",
                    "tool": "json_to_rows",
                    "config": {"column": "lines", "keep": ["order_id"], **config},
                    "inputs": {"rows": "typed.rows"},
                },
            ],
        }
        with pytest.raises(ConfigError) as caught:
            load_pipeline(document)
        assert words in str(caught.value)

    def test_keep_is_required_and_may_be_empty(self) -> None:
        with pytest.raises(ConfigError, match="keep"):
            run_tool(TOOL, Ports({"rows": orders(A1)}), {"column": "lines"})
        assert rows(orders(A1), keep=[]).height == 2


def test_a_hundred_thousand_parents_of_three_items_take_seconds_not_minutes() -> None:
    item = '{"sku": "P1", "qty": 2, "amount": 10.50, "rate": {"v": 1}}'
    frame = orders(*(["[" + ", ".join([item] * 3) + "]"] * 100_000), ids=[f"A-{n}" for n in range(100_000)])
    started = time.perf_counter()
    out = rows(frame, position_column="n")
    assert out.height == 300_000
    assert time.perf_counter() - started < 30


def test_the_same_through_records_at_and_key_column_takes_seconds_too() -> None:
    item = '{"sku": "P1", "qty": 2, "amount": 10.50, "rate": {"v": 1}}'
    text = '{"data": {"items": {' + ", ".join(f'"{n}": {item}' for n in range(3)) + "}}}"
    frame = orders(*([text] * 100_000), ids=[f"A-{n}" for n in range(100_000)])
    started = time.perf_counter()
    out = rows(frame, records_at="data.items", key_column="k", position_column="n")
    assert out.height == 300_000
    assert time.perf_counter() - started < 30

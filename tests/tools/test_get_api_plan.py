"""Tests for get_api's plan table ('requests_from') and its row cap ('max_rows').

Every request goes to a server on this computer. The rules pinned here, each with its mirror:

- requests_from makes one request per plan row, in the plan's order, one after another. The rows are
  stacked in that order, and 'request_column', added after the others, names each row's request.
- url_path_column adds to the address; requests_from.params add query parameters after 'params';
  body_column gives each POST its own body; with no body_column, 'body' goes with every request.
- Each request pages on its own: page_param starts again at 'start' for each.
- A plan with no rows is refused unless allow_empty, which gives column_types' columns and the
  request column, and sends nothing; JSON and CSV alike.
- A column the plan does not have, or one that is not text, is refused with rows or without. A blank
  or repeated name, a blank value, a path holding '?', and a body that is not JSON are refused naming
  the request, before any request is sent.
- request_column is needed with requests_from and refused without it; one that a record already has
  is refused. body_from, land_name, a land_name_column without land_to, and a parameter set both by
  the plan and by 'params' or paging are refused.
- The plan's port is the step's input port.
- max_rows: a request whose one answer, or whose pages together, reach the cap is refused naming it;
  one row fewer is accepted. It counts per request, not across them, and holds for one request too.
"""

from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.get_api import GetApi

PLAN = pl.DataFrame(
    {
        "week": ["2026-01 week 1", "2026-01 week 2"],
        "start": ["2026-01-01", "2026-01-08"],
        "end": ["2026-01-07", "2026-01-14"],
    }
)


def planned(**extra: Any) -> dict[str, Any]:
    return {"port": "weeks", "name_column": "week", **extra}


def run(server: Any, target: str, plan: pl.DataFrame = PLAN, **config: Any) -> Ports:
    settings = {"url": server.url(target), "requests_from": planned(), "request_column": "request", **config}
    return run_tool(GetApi(), Ports({"weeks": plan}), settings)


def refused(server: Any, target: str, plan: pl.DataFrame = PLAN, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        run(server, target, plan, **config)
    return str(caught.value)


def targets(server: Any) -> list[str]:
    return [target for _, target, _, _ in server.requests]


WINDOW_PARAMS = [{"name": "from", "column": "start"}, {"name": "to", "column": "end"}]


class TestOneRequestPerRow:
    def test_each_row_is_asked_in_order_and_the_rows_stacked_with_their_request(self, api_server: Any) -> None:
        api_server.answer("/r?from=2026-01-01&to=2026-01-07", [{"amount": 1}, {"amount": 2}])
        api_server.answer("/r?from=2026-01-08&to=2026-01-14", [{"amount": 3}])
        frame = run(api_server, "/r", requests_from=planned(params=WINDOW_PARAMS))["rows"]
        assert targets(api_server) == ["/r?from=2026-01-01&to=2026-01-07", "/r?from=2026-01-08&to=2026-01-14"]
        assert frame.columns == ["amount", "request"]
        assert frame.rows() == [(1, "2026-01 week 1"), (2, "2026-01 week 1"), (3, "2026-01 week 2")]

    def test_url_path_column_adds_to_the_address_after_params(self, api_server: Any) -> None:
        plan = pl.DataFrame({"week": ["a", "b"], "card": ["4820/query/json", "4821/query/json"]})
        api_server.answer("/api/card/4820/query/json?status=open", [{"n": 1}])
        api_server.answer("/api/card/4821/query/json?status=open", [{"n": 2}])
        frame = run(
            api_server,
            "/api/card",
            plan,
            requests_from=planned(url_path_column="card"),
            params=[{"name": "status", "value": "open"}],
        )["rows"]
        assert frame["n"].to_list() == [1, 2]

    def test_body_column_gives_each_post_its_own_body(self, api_server: Any) -> None:
        # Built without pl.format, whose brace escaping differs between polars versions.
        plan = PLAN.with_columns(body=pl.concat_str([pl.lit('{"from": "'), pl.col("start"), pl.lit('"}')]))
        api_server.answer("/q", [{"n": 1}])
        run(api_server, "/q", plan, method="post", requests_from=planned(body_column="body"))
        assert [body for _, _, _, body in api_server.requests] == [b'{"from": "2026-01-01"}', b'{"from": "2026-01-08"}']

    def test_body_goes_with_every_request_without_a_body_column(self, api_server: Any) -> None:
        api_server.answer("/q", [{"n": 1}])
        run(api_server, "/q", method="post", body='{"a": 1}')
        assert [body for _, _, _, body in api_server.requests] == [b'{"a": 1}', b'{"a": 1}']

    def test_body_and_body_column_together_are_refused(self, api_server: Any) -> None:
        plan = PLAN.with_columns(body=pl.lit("{}"))
        message = refused(api_server, "/q", plan, method="post", body="{}", requests_from=planned(body_column="body"))
        assert "one body" in message

    def test_each_request_pages_on_its_own(self, api_server: Any) -> None:
        for start in ("2026-01-01", "2026-01-08"):
            api_server.answer(f"/r?from={start}&page=1", {"data": [{"d": start}]})
            api_server.answer(f"/r?from={start}&page=2", {"data": []})
        frame = run(
            api_server,
            "/r",
            requests_from=planned(params=[{"name": "from", "column": "start"}]),
            records_at="data",
            paging={"page_param": "page"},
        )["rows"]
        assert frame["d"].to_list() == ["2026-01-01", "2026-01-08"]
        assert targets(api_server) == [
            "/r?from=2026-01-01&page=1",
            "/r?from=2026-01-01&page=2",
            "/r?from=2026-01-08&page=1",
            "/r?from=2026-01-08&page=2",
        ]

    def test_the_plan_port_is_the_steps_input_port(self) -> None:
        assert GetApi().input_ports_for({"requests_from": planned()}) == ("weeks",)


class TestAnEmptyPlan:
    EMPTY = PLAN.clear()

    def test_no_rows_is_refused_before_any_request(self, api_server: Any) -> None:
        message = refused(api_server, "/r", self.EMPTY)
        assert "holds no rows" in message and "allow_empty" in message
        assert api_server.requests == []

    @pytest.mark.parametrize("file_format", ["json", "csv"])
    def test_with_allow_empty_it_gives_the_declared_columns_and_sends_nothing(self, api_server: Any, file_format: str) -> None:
        types = [{"column": "amount", "type": "Decimal", "places": 2}, {"column": "region", "type": "String"}]
        frame = run(api_server, "/r", self.EMPTY, allow_empty=True, column_types=types, format=file_format)["rows"]
        assert frame.columns == ["amount", "region", "request"] and frame.height == 0
        assert frame.schema["amount"] == pl.Decimal(38, 2) and frame.schema["request"] == pl.String
        assert api_server.requests == []


class TestPlanRefusals:
    @pytest.mark.parametrize("plan", [PLAN, PLAN.clear()])
    def test_a_missing_column_is_refused_with_rows_or_without(self, api_server: Any, plan: pl.DataFrame) -> None:
        message = refused(api_server, "/r", plan, requests_from=planned(url_path_column="path"), allow_empty=True,
                          column_types=[{"column": "a", "type": "String"}])
        assert "path" in message and "weeks" in message

    @pytest.mark.parametrize("plan", [PLAN, PLAN.clear()])
    def test_a_column_that_is_not_text_is_refused_with_rows_or_without(self, api_server: Any, plan: pl.DataFrame) -> None:
        dated = plan.with_columns(pl.col("start").str.to_date())
        message = refused(api_server, "/r", dated, requests_from=planned(params=WINDOW_PARAMS), allow_empty=True,
                          column_types=[{"column": "a", "type": "String"}])
        assert "column 'start'" in message and "holds Date" in message and "text" in message

    @pytest.mark.parametrize(
        ("plan", "said"),
        [
            (PLAN.with_columns(week=pl.Series([" ", "b"])), "row 1 of port 'weeks' has no request name"),
            (PLAN.with_columns(week=pl.Series(["a", None])), "row 2 of port 'weeks' has no request name"),
            (PLAN.with_columns(week=pl.lit("a")), "request name 'a' in 'week' of port 'weeks' is given twice"),
        ],
    )
    def test_a_blank_or_repeated_name_is_refused(self, api_server: Any, plan: pl.DataFrame, said: str) -> None:
        assert said in refused(api_server, "/r", plan)
        assert api_server.requests == []

    def test_a_blank_parameter_is_refused_naming_the_request(self, api_server: Any) -> None:
        plan = PLAN.with_columns(end=pl.Series(["2026-01-07", None]))
        message = refused(api_server, "/r", plan, requests_from=planned(params=WINDOW_PARAMS))
        assert "request '2026-01 week 2' has no value in column 'end'" in message
        assert api_server.requests == []

    def test_a_path_holding_a_question_mark_is_refused(self, api_server: Any) -> None:
        plan = PLAN.with_columns(path=pl.Series(["a", "b?x=1"]))
        message = refused(api_server, "/r", plan, requests_from=planned(url_path_column="path"))
        assert "'b?x=1'" in message and "requests_from.params" in message

    def test_a_body_that_is_not_json_is_refused_naming_the_request(self, api_server: Any) -> None:
        plan = PLAN.with_columns(body=pl.Series(["{}", "{oops"]))
        message = refused(api_server, "/q", plan, method="post", requests_from=planned(body_column="body"))
        assert "the body of request '2026-01 week 2' is not valid JSON" in message
        assert api_server.requests == []

    def test_request_column_is_needed_with_a_plan(self, api_server: Any) -> None:
        message = refused(api_server, "/r", request_column=None)
        assert "needs 'request_column'" in message

    def test_request_column_without_a_plan_is_refused(self, api_server: Any) -> None:
        with pytest.raises(ConfigError, match="only with 'requests_from'"):
            run_tool(GetApi(), Ports({}), {"url": api_server.url("/r"), "request_column": "request"})

    def test_a_request_column_a_record_already_has_is_refused(self, api_server: Any) -> None:
        api_server.answer("/r", [{"request": 1}])
        assert "request_column" in refused(api_server, "/r")

    @pytest.mark.parametrize(
        ("config", "said"),
        [
            ({"method": "post", "body_from": {"port": "q", "column": "b"}}, "'body_from' only for one request"),
            ({"land_to": "x", "land_name": "a.json"}, "'land_name' only for one request"),
            ({"requests_from": planned(land_name_column="file")}, "land_name_column only with 'land_to'"),
            ({"requests_from": planned(params=[{"name": "s", "column": "start"}]), "params": [{"name": "s", "value": "1"}]},
             "set both by requests_from.params[0] and by params"),
            ({"requests_from": planned(params=[{"name": "page", "column": "start"}]), "paging": {"page_param": "page"}},
             "set both by requests_from.params[0] and by paging.page_param"),
        ],
    )
    def test_settings_that_do_not_go_with_a_plan_are_refused(self, api_server: Any, config: dict[str, Any], said: str) -> None:
        settings = {"url": api_server.url("/r"), "requests_from": planned(), "request_column": "request", **config}
        with pytest.raises(ConfigError) as caught:
            GetApi().validate_config(_filled(settings))
        assert said in str(caught.value)


def _filled(config: dict[str, Any]) -> dict[str, Any]:
    from dantron_etl.config import apply_defaults

    return apply_defaults(GetApi().config_template(), config)


class TestMaxRows:
    def test_one_answer_reaching_the_cap_is_refused_naming_the_request(self, api_server: Any) -> None:
        api_server.answer("/r", [{"n": 1}, {"n": 2}, {"n": 3}])
        message = refused(api_server, "/r", max_rows=3)
        assert "got 3 rows for request '2026-01 week 1', reaching max_rows (3)" in message
        assert len(api_server.requests) == 1

    def test_one_row_fewer_is_accepted(self, api_server: Any) -> None:
        api_server.answer("/r", [{"n": 1}, {"n": 2}, {"n": 3}])
        assert run(api_server, "/r", max_rows=4)["rows"].height == 6

    def test_it_counts_per_request_not_across_them(self, api_server: Any) -> None:
        api_server.answer("/r", [{"n": 1}, {"n": 2}])
        assert run(api_server, "/r", max_rows=3)["rows"].height == 4

    def test_pages_together_reaching_the_cap_are_refused(self, api_server: Any) -> None:
        api_server.answer("/r?page=1", {"data": [{"n": 1}, {"n": 2}]})
        api_server.answer("/r?page=2", {"data": [{"n": 3}]})
        api_server.answer("/r?page=3", {"data": []})
        config = {"records_at": "data", "paging": {"page_param": "page"}}
        message = refused(api_server, "/r", max_rows=3, **config)
        assert "got 3 rows for request '2026-01 week 1'" in message
        assert targets(api_server)[-1] == "/r?page=2"

    def test_one_request_is_capped_too(self, api_server: Any) -> None:
        api_server.answer("/r", [{"n": 1}, {"n": 2}])
        with pytest.raises(ConfigError, match="got 2 rows for the request, reaching max_rows"):
            run_tool(GetApi(), Ports({}), {"url": api_server.url("/r"), "max_rows": 2})
        assert run_tool(GetApi(), Ports({}), {"url": api_server.url("/r"), "max_rows": 3})["rows"].height == 2

    def test_a_cap_below_one_is_refused(self, api_server: Any) -> None:
        with pytest.raises(ConfigError, match="'max_rows' must be at least 1"):
            run_tool(GetApi(), Ports({}), {"url": api_server.url("/r"), "max_rows": 0})

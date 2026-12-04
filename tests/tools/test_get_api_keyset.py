"""Tests for get_api's keyset paging: the next page asks for the records after the last one read.

Every request goes to a server on this computer. The rules pinned here, each with its mirror:

- {after_param, after_from, after_start} sends after_start with the first request, then the value the
  last record of each page holds at after_from, and stops at the first page with no records. Left
  out, after_start means the first request goes without the parameter.
- after_from reads the record's raw value, before column_types, by a dotted path as read_json reads a
  key; a key holding dots is read whole. It reads the record as it came, before 'fields' picks keys.
  A JSON number is sent as written; text is sent as it is.
- Refused at run time, naming the page, its address and the value: a last record without the key,
  holding null, blank text, a list or an object there; a value that does not move forward. Whole
  numbers (JSON numbers or digits-only text) must grow; other values must differ from every value
  sent before. The mirrors: a value that grows, and text never sent before, are followed.
- max_pages holds as for every way of paging.
- It is one way of paging: refused with another way's settings, with only one of its own two, with a
  blank after_start, with format: csv, or with after_param also in 'params' or in the address. It
  works with a POST that reads.
- Under requests_from each request pages on its own, from after_start again.
- With land_to, each manifest entry records the value its page sent as 'after'. Without keyset
  paging, no entry has 'after'.
"""

import json
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.get_api import GetApi

KEYSET = {"after_param": "after", "after_from": "seq", "after_start": "0"}


def run(server: Any, target: str = "/e", inputs: Ports | None = None, **config: Any) -> Ports:
    settings = {"url": server.url(target), "records_at": "data", "paging": KEYSET, **config}
    return run_tool(GetApi(), inputs or Ports({}), settings)


def refused(server: Any, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        run(server, **config)
    return str(caught.value)


def asked(server: Any) -> list[str]:
    return [target for _, target, _, _ in server.requests]


def page(*seqs: Any, key: str = "seq") -> dict[str, Any]:
    return {"data": [{key: seq, "amount": 1} for seq in seqs]}


class TestFollowingTheLastRecord:
    def test_each_page_asks_after_the_last_record_and_an_empty_page_stops(self, api_server: Any) -> None:
        api_server.answer("/e?after=0", page(1, 2))
        api_server.answer("/e?after=2", page(5))
        api_server.answer("/e?after=5", page())

        rows = run(api_server)["rows"]

        assert rows["seq"].to_list() == [1, 2, 5]
        assert asked(api_server) == ["/e?after=0", "/e?after=2", "/e?after=5"]

    def test_without_after_start_the_first_request_goes_without_the_parameter(self, api_server: Any) -> None:
        api_server.answer("/e", page(1, 2))
        api_server.answer("/e?after=2", page())

        run(api_server, paging={"after_param": "after", "after_from": "seq"})

        assert asked(api_server) == ["/e", "/e?after=2"]

    def test_an_empty_first_page_stops_at_once(self, api_server: Any) -> None:
        api_server.answer("/e?after=0", page())
        config = {"allow_empty": True, "column_types": [{"column": "seq", "type": "Int64"}]}
        assert run(api_server, **config)["rows"].height == 0
        assert asked(api_server) == ["/e?after=0"]

    def test_a_nested_key_is_read_by_its_dots_and_a_key_holding_dots_whole(self, api_server: Any) -> None:
        api_server.answer("/e?after=0", {"data": [{"meta": {"seq": 3}, "id.seq": "k-9"}]})
        api_server.answer("/e?after=3", {"data": []})
        api_server.answer("/e?after=k-9", {"data": []})

        run(api_server, paging={**KEYSET, "after_from": "meta.seq"})
        run(api_server, paging={**KEYSET, "after_from": "id.seq"})

        assert asked(api_server) == ["/e?after=0", "/e?after=3", "/e?after=0", "/e?after=k-9"]

    def test_the_raw_value_is_sent_before_column_types_and_before_fields(self, api_server: Any) -> None:
        api_server.answer("/e?after=0", raw=b'{"data": [{"seq": 1.50, "amount": 1}]}')
        api_server.answer("/e?after=1.50", page())
        config = {"fields": ["amount"], "column_types": [{"column": "amount", "type": "String"}]}

        rows = run(api_server, **config)["rows"]

        assert rows.columns == ["amount"]
        assert asked(api_server) == ["/e?after=0", "/e?after=1.50"]

    def test_text_that_is_not_a_number_is_followed_while_it_is_new(self, api_server: Any) -> None:
        api_server.answer("/e", page("b7"))
        api_server.answer("/e?after=b7", page("a2"))
        api_server.answer("/e?after=a2", page())

        run(api_server, paging={"after_param": "after", "after_from": "seq"})

        assert asked(api_server) == ["/e", "/e?after=b7", "/e?after=a2"]

    def test_digits_only_text_counts_as_a_whole_number(self, api_server: Any) -> None:
        api_server.answer("/e?after=0", page("0009"))
        api_server.answer("/e?after=0009", page("0010"))
        api_server.answer("/e?after=0010", page())
        run(api_server)
        assert asked(api_server) == ["/e?after=0", "/e?after=0009", "/e?after=0010"]

    def test_it_works_with_a_post_that_reads(self, api_server: Any) -> None:
        api_server.answer("/e?after=0", page(1))
        api_server.answer("/e?after=1", page())
        run(api_server, method="post", body='{"ledger": "main"}')
        assert [(method, target) for method, target, _, _ in api_server.requests] == [
            ("POST", "/e?after=0"),
            ("POST", "/e?after=1"),
        ]


class TestRefusedWhenItCannotGoOn:
    @pytest.mark.parametrize(
        ("record", "shown"),
        [
            ({"amount": 1}, "has no such key; it has: amount"),
            ({"seq": None}, "holds null"),
            ({"seq": ""}, 'holds ""'),
            ({"seq": "   "}, 'holds "   "'),
            ({"seq": [1]}, "holds a list"),
            ({"seq": {"n": 1}}, "holds an object"),
            ({"seq": True}, "holds true"),
        ],
        ids=["missing", "null", "empty", "spaces", "list", "object", "boolean"],
    )
    def test_a_last_record_without_a_value_is_refused_naming_page_address_and_value(
        self, api_server: Any, record: dict[str, Any], shown: str
    ) -> None:
        api_server.answer("/e?after=0", {"data": [{"seq": 1}, record]})

        message = refused(api_server)

        assert "paging.after_from 'seq': the last record of page 1 (http://127.0.0.1:" in message
        assert "/e?after=...)" in message and shown in message
        assert asked(api_server) == ["/e?after=0"]

    def test_the_mirror_only_the_last_record_is_read(self, api_server: Any) -> None:
        api_server.answer("/e?after=0", {"data": [{"amount": 1}, {"seq": 4}]})
        api_server.answer("/e?after=4", page())
        assert run(api_server)["rows"].height == 2

    @pytest.mark.parametrize(
        ("second", "why"),
        [(2, "does not move forward from 2"), (1, "does not move forward from 2"), ("2", "does not move forward from 2")],
        ids=["same", "back", "same-as-text"],
    )
    def test_a_whole_number_that_does_not_grow_is_refused(self, api_server: Any, second: Any, why: str) -> None:
        api_server.answer("/e?after=0", page(1, 2))
        api_server.answer("/e?after=2", page(second))

        message = refused(api_server)

        assert "the last record of page 2 (" in message and why in message
        assert asked(api_server) == ["/e?after=0", "/e?after=2"]

    def test_the_first_page_must_move_forward_from_after_start(self, api_server: Any) -> None:
        api_server.answer("/e?after=10", page(3))
        message = refused(api_server, paging={**KEYSET, "after_start": "10"})
        assert "page 1" in message and "does not move forward from 10" in message

    def test_the_mirror_a_whole_number_that_grows_is_followed(self, api_server: Any) -> None:
        api_server.answer("/e?after=0", page(2))
        api_server.answer("/e?after=2", page(3))
        api_server.answer("/e?after=3", page())
        assert run(api_server)["rows"]["seq"].to_list() == [2, 3]

    def test_text_sent_before_is_refused_even_after_another_value(self, api_server: Any) -> None:
        api_server.answer("/e", page("a"))
        api_server.answer("/e?after=a", page("b"))
        api_server.answer("/e?after=b", page("a"))

        message = refused(api_server, paging={"after_param": "after", "after_from": "seq"})

        assert 'holds "a", a value already sent; the paging would never end' in message
        assert "page 3" in message

    def test_a_decimal_sent_before_is_refused(self, api_server: Any) -> None:
        api_server.answer("/e?after=0", {"data": [{"seq": 1.5}]})
        api_server.answer("/e?after=1.5", {"data": [{"seq": 1.5}]})
        assert "a value already sent" in refused(api_server)

    def test_max_pages_holds(self, api_server: Any) -> None:
        api_server.answer("/e?after=0", page(1))
        api_server.answer("/e?after=1", page(2))
        message = refused(api_server, max_pages=2)
        assert "reached max_pages (2)" in message

    def test_the_refusal_hides_a_secret_the_answer_holds(self, api_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("KEYSET_TOKEN", "s3cret-value")
        api_server.answer("/e?after=0", {"data": [{"seq": "s3cret-value"}]})
        api_server.answer("/e?after=s3cret-value", {"data": [{"seq": "s3cret-value"}]})
        message = refused(api_server, auth={"kind": "bearer", "token_from": "KEYSET_TOKEN"})
        assert "s3cret-value" not in message and "[hidden]" in message


class TestOneWayOfPaging:
    @pytest.mark.parametrize(
        ("paging", "said"),
        [
            ({**KEYSET, "page_param": "page"}, "paging must use exactly one way"),
            ({**KEYSET, "start": 1}, "paging must use exactly one way"),
            ({"after_param": "after"}, "also needs paging.after_from"),
            ({"after_from": "seq"}, "also needs paging.after_param"),
            ({"after_start": "0"}, "also needs paging.after_param, paging.after_from"),
            ({**KEYSET, "after_start": "  "}, "'paging.after_start' holds '  ', which is blank"),
        ],
        ids=["page", "page-start", "no-from", "no-param", "only-start", "blank-start"],
    )
    def test_settings_that_cannot_page_are_refused_before_any_request(
        self, api_server: Any, paging: dict[str, Any], said: str
    ) -> None:
        assert said in refused(api_server, paging=paging)
        assert api_server.requests == []

    def test_format_csv_is_refused(self, api_server: Any) -> None:
        settings = {"url": api_server.url("/e"), "format": "csv", "paging": KEYSET}
        with pytest.raises(ConfigError, match="cannot page by paging.after_from"):
            run_tool(GetApi(), Ports({}), settings)

    def test_after_param_in_params_or_in_the_address_is_refused(self, api_server: Any) -> None:
        assert "set both by 'params' and by paging.after_param" in refused(
            api_server, params=[{"name": "after", "value": "5"}]
        )
        assert "is in the address and is set by paging.after_param" in refused(
            api_server, url=api_server.url("/e?after=5")
        )

    def test_after_param_in_the_plan_is_refused(self, api_server: Any) -> None:
        plan = {"port": "plan", "name_column": "n", "params": [{"name": "after", "column": "a"}]}
        with pytest.raises(ConfigError, match="set both by requests_from.params\\[0\\] and by paging.after_param"):
            run(api_server, inputs=Ports({"plan": pl.DataFrame({"n": ["4000"], "a": ["1"]})}), requests_from=plan, request_column="r")
        assert api_server.requests == []


class TestPerRequestAndLanded:
    def test_each_planned_request_pages_on_its_own_from_after_start(self, api_server: Any) -> None:
        api_server.answer("/e/4000?after=0", page(1))
        api_server.answer("/e/4000?after=1", page())
        api_server.answer("/e/1000?after=0", page(7))
        api_server.answer("/e/1000?after=7", page())
        plan = pl.DataFrame({"account": ["4000", "1000"]})
        config = {"requests_from": {"port": "plan", "name_column": "account", "url_path_column": "account"}}

        rows = run(api_server, inputs=Ports({"plan": plan}), request_column="request", **config)["rows"]

        assert rows.select("seq", "request").rows() == [(1, "4000"), (7, "1000")]
        assert asked(api_server) == ["/e/4000?after=0", "/e/4000?after=1", "/e/1000?after=0", "/e/1000?after=7"]

    def test_the_manifest_records_each_page_s_after_value(self, api_server: Any, tmp_path: Any) -> None:
        api_server.answer("/e", page(1, 2))
        api_server.answer("/e?after=2", page(5))
        api_server.answer("/e?after=5", page())

        run(api_server, paging={"after_param": "after", "after_from": "seq"}, land_to=str(tmp_path / "landed"))
        manifest = json.loads((tmp_path / "landed" / "manifest.json").read_bytes())

        assert [(entry["page"], entry["after"]) for entry in manifest.values()] == [(1, None), (2, "2"), (3, "5")]

    def test_the_mirror_other_paging_records_no_after(self, api_server: Any, tmp_path: Any) -> None:
        api_server.answer("/e?page=1", page(1))
        api_server.answer("/e?page=2", page())

        run(api_server, paging={"page_param": "page"}, land_to=str(tmp_path / "landed"))
        manifest = json.loads((tmp_path / "landed" / "manifest.json").read_bytes())

        assert all("after" not in entry for entry in manifest.values())

    def test_a_replay_gives_the_rows_the_live_run_gave(self, api_server: Any, tmp_path: Any) -> None:
        api_server.answer("/e?after=0", page(1, 2))
        api_server.answer("/e?after=2", page())
        live = run(api_server, land_to=str(tmp_path / "landed"))["rows"]
        replayed = run(api_server, replay_from=str(tmp_path / "landed"))["rows"]
        assert replayed.equals(live) and len(api_server.requests) == 2

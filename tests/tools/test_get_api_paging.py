"""Tests for get_api's paging: every page is read, in order, and the paging never cuts short.

Every request goes to a server on this computer. The rules pinned here, each with its mirror:

- Left out, one request is made even when the answer names a next page.
- page_param counts from 'start' (1 unless set) and stops at the first page with no records, not at
  a short one; offset_param steps by 'limit' the same way.
- next_link follows the address each answer gives, relative or whole, and stops when it is missing,
  null or empty. A key holding dots, such as '@odata.nextLink', is read whole when present.
- link_header follows the Link header's rel="next" and stops when there is none.
- cursor_param sends back the cursor at cursor_at and stops when there is none.
- max_pages: needing one request more than it is refused, never cut short; exactly enough is read.
- A next page on another host is refused; one on the same host is followed. A next page already
  read, or a cursor already used, is refused rather than looping.
- Paging settings: no way, two ways, a way missing a setting, link_header false, a limit below 1, a
  negative start, and a paging parameter also in 'params' or in the address, are each refused.
"""

from typing import Any

import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.get_api import GetApi


def run(server: Any, target: str, **config: Any) -> Ports:
    return run_tool(GetApi(), Ports({}), {"url": server.url(target), "records_at": "data", **config})


def ids(server: Any, target: str, **config: Any) -> list[int]:
    return run(server, target, **config)["rows"]["id"].to_list()


def refused(server: Any, target: str, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        run(server, target, **config)
    return str(caught.value)


def asked(server: Any) -> list[str]:
    return [target for _, target, _, _ in server.requests]


def page(*numbers: int, **extra: Any) -> dict[str, Any]:
    return {"data": [{"id": number} for number in numbers], **extra}


class TestNoPaging:
    def test_one_request_even_when_the_answer_names_a_next_page(self, api_server: Any) -> None:
        api_server.answer("/x", page(1, next="/x?p=2"))
        assert ids(api_server, "/x") == [1]
        assert asked(api_server) == ["/x"]


class TestCountingPages:
    def test_page_param_counts_from_one_and_stops_at_the_first_empty_page(self, api_server: Any) -> None:
        api_server.answer("/x?page=1", page(1, 2))
        api_server.answer("/x?page=2", page(3))
        api_server.answer("/x?page=3", page())
        assert ids(api_server, "/x", paging={"page_param": "page"}) == [1, 2, 3]
        assert asked(api_server) == ["/x?page=1", "/x?page=2", "/x?page=3"]

    def test_page_param_counts_from_start(self, api_server: Any) -> None:
        api_server.answer("/x?page=0", page(1))
        api_server.answer("/x?page=1", page())
        assert ids(api_server, "/x", paging={"page_param": "page", "start": 0}) == [1]

    def test_offset_steps_by_limit_and_a_short_page_does_not_stop_it(self, api_server: Any) -> None:
        # The server caps a page at one record though two were asked for; a short page is not the end.
        api_server.answer("/x?offset=0&limit=2", page(1))
        api_server.answer("/x?offset=2&limit=2", page(2))
        api_server.answer("/x?offset=4&limit=2", page())
        paging = {"offset_param": "offset", "limit_param": "limit", "limit": 2}
        assert ids(api_server, "/x", paging=paging) == [1, 2]

    def test_paging_parameters_follow_the_params(self, api_server: Any) -> None:
        api_server.answer("/x?status=open&page=1", page(1))
        api_server.answer("/x?status=open&page=2", page())
        result = ids(api_server, "/x", params=[{"name": "status", "value": "open"}], paging={"page_param": "page"})
        assert result == [1]


class TestFollowingLinks:
    def test_next_link_follows_relative_and_whole_addresses_and_stops_when_missing(self, api_server: Any) -> None:
        api_server.answer("/x", page(1, links={"next": "/x/2"}))
        api_server.answer("/x/2", page(2, links={"next": api_server.url("/x/3")}))
        api_server.answer("/x/3", page(3, links={}))
        assert ids(api_server, "/x", paging={"next_link": "links.next"}) == [1, 2, 3]

    @pytest.mark.parametrize("last", [None, ""])
    def test_next_link_stops_at_null_or_empty(self, api_server: Any, last: Any) -> None:
        api_server.answer("/x", page(1, links={"next": "/x/2"}))
        api_server.answer("/x/2", page(2, links={"next": last}))
        assert ids(api_server, "/x", paging={"next_link": "links.next"}) == [1, 2]

    def test_an_odata_next_link_is_read_whole(self, api_server: Any) -> None:
        api_server.answer("/x", {"value": [{"id": 1}], "@odata.nextLink": api_server.url("/x?$skiptoken=2")})
        api_server.answer("/x?$skiptoken=2", {"value": [{"id": 2}]})
        config = {"records_at": "value", "paging": {"next_link": "@odata.nextLink"}}
        assert run_tool(GetApi(), Ports({}), {"url": api_server.url("/x"), **config})["rows"]["id"].to_list() == [1, 2]

    def test_link_header_follows_rel_next(self, api_server: Any) -> None:
        last = '</x?page=1>; rel="first", </x?page=1>; rel="prev"'
        api_server.answer("/x", page(1), headers={"Link": '</x?page=2>; rel="next", </x?page=9>; rel="last"'})
        api_server.answer("/x?page=2", page(2), headers={"Link": last})
        assert ids(api_server, "/x", paging={"link_header": True}) == [1, 2]
        assert asked(api_server) == ["/x", "/x?page=2"]

    def test_link_header_stops_without_one(self, api_server: Any) -> None:
        api_server.answer("/x", page(1))
        assert ids(api_server, "/x", paging={"link_header": True}) == [1]

    def test_a_cursor_is_sent_back_until_there_is_none(self, api_server: Any) -> None:
        api_server.answer("/x", page(1, meta={"next_cursor": "abc"}))
        api_server.answer("/x?cursor=abc", page(2, meta={"next_cursor": None}))
        paging = {"cursor_param": "cursor", "cursor_at": "meta.next_cursor"}
        assert ids(api_server, "/x", paging=paging) == [1, 2]
        assert asked(api_server) == ["/x", "/x?cursor=abc"]

    def test_a_cursor_already_used_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", page(1, meta={"next_cursor": "abc"}))
        api_server.answer("/x?cursor=abc", page(2, meta={"next_cursor": "abc"}))
        paging = {"cursor_param": "cursor", "cursor_at": "meta.next_cursor"}
        assert "cursor already used" in refused(api_server, "/x", paging=paging)

    def test_a_next_page_already_read_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", page(1, next="/x/2"))
        api_server.answer("/x/2", page(2, next="/x"))
        assert "already read" in refused(api_server, "/x", paging={"next_link": "next"})

    def test_a_next_page_on_another_host_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", page(1, next="http://localhost:1/x/2"))
        message = refused(api_server, "/x", paging={"next_link": "next"})
        assert "another host" in message and "not followed" in message
        assert asked(api_server) == ["/x"]

    def test_a_next_page_over_plain_http_elsewhere_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", page(1, next="http://example.com/x/2"))
        assert "plain http://" in refused(api_server, "/x", paging={"next_link": "next"})

    def test_a_next_link_that_is_not_text_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x", page(1, next={"href": "/x/2"}))
        assert "holds an object on page 1" in refused(api_server, "/x", paging={"next_link": "next"})


class TestMaxPages:
    def test_needing_one_page_more_is_refused(self, api_server: Any) -> None:
        api_server.answer("/x?page=1", page(1))
        api_server.answer("/x?page=2", page(2))
        api_server.answer("/x?page=3", page())
        message = refused(api_server, "/x", paging={"page_param": "page"}, max_pages=2)
        assert "reached max_pages (2)" in message and "never cut short" in message

    def test_exactly_enough_pages_are_read(self, api_server: Any) -> None:
        api_server.answer("/x?page=1", page(1))
        api_server.answer("/x?page=2", page(2))
        api_server.answer("/x?page=3", page())
        assert ids(api_server, "/x", paging={"page_param": "page"}, max_pages=3) == [1, 2]

    def test_max_pages_below_one_is_refused(self, api_server: Any) -> None:
        assert "'max_pages' must be at least 1" in refused(api_server, "/x", max_pages=0)


class TestPagingSettings:
    @pytest.mark.parametrize(
        ("paging", "expected"),
        [
            ({}, "exactly one way, and has none"),
            ({"page_param": "page", "next_link": "next"}, "has settings from 2"),
            ({"offset_param": "offset", "limit": 10}, "also needs paging.limit_param"),
            ({"cursor_param": "cursor"}, "also needs paging.cursor_at"),
            ({"start": 1}, "also needs paging.page_param"),
            ({"link_header": False}, "pages nothing"),
            ({"offset_param": "o", "limit_param": "l", "limit": 0}, "'paging.limit' must be at least 1"),
            ({"page_param": "page", "start": -1}, "must not be negative"),
        ],
    )
    def test_a_bad_paging_setting_is_refused(self, api_server: Any, paging: dict[str, Any], expected: str) -> None:
        assert expected in refused(api_server, "/x", paging=paging)
        assert api_server.requests == []

    def test_a_paging_parameter_also_in_params_is_refused(self, api_server: Any) -> None:
        message = refused(api_server, "/x", params=[{"name": "page", "value": "1"}], paging={"page_param": "page"})
        assert "'page' is set both by 'params' and by paging.page_param" in message

    def test_a_paging_parameter_already_in_the_address_is_refused(self, api_server: Any) -> None:
        message = refused(api_server, "/x?page=1", paging={"page_param": "page"})
        assert "'page' is in the address" in message
        assert api_server.requests == []

"""Tests for get_api's total_at: the rows read must come to the number the source says it has.

Every request goes to a server on this computer. The rules pinned here, each with its mirror:

- The first answer of a request states the total; once every page is read, the request's rows must
  equal it. Fewer rows are refused, and so are more, naming the request, both numbers and total_at.
  Equal rows over several pages are read.
- Later pages' totals are ignored: a later page stating another number, or none, changes nothing.
- With requests_from, each request is checked against its own first answer: one request short is
  refused, naming it; requests with different totals that each match are read.
- Refused on the first answer: no total there; a total with a fraction (41250.5, and 3.0 too); a
  true/false; text, even "3"; a negative number; null; an object. A whole number of 0 or more is
  accepted.
- total_at with format: csv is refused.
- max_rows and total_at never hide each other: a total above max_rows with rows reaching max_rows is
  refused by max_rows; with rows below max_rows and short of the total, by the total; rows that
  match a total below max_rows are read.
- A total of 0 with no rows and allow_empty gives the empty table; a total of 0 with rows is refused;
  a total of 0 with no rows and no allow_empty is refused as any empty answer is.
- A refused total lands nothing. With land_to, every manifest entry of a request records its total
  as 'total', and landing.json keeps total_at; without total_at neither appears.
- replay_from checks the total again from the landed answers: an answer that lost a record (with a
  manifest made to agree) is refused; one left alone replays. A manifest whose 'total' disagrees with
  the answer, or holds something other than a count, is refused. A replay without the total_at the
  answers were landed with is refused.
"""

import hashlib
import json
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.get_api import GetApi


def entries(start: int, count: int) -> list[dict[str, Any]]:
    return [{"id": number, "amount": 1.5} for number in range(start, start + count)]


def odata(server: Any, stated: Any, pages: list[int], *, later: Any = "same") -> None:
    """Serve an OData collection over ``pages`` pages of the given sizes, the first stating ``stated``."""
    start = 1
    for number, size in enumerate(pages, start=1):
        body: dict[str, Any] = {"value": entries(start, size)}
        if number == 1:
            body["@odata.count"] = stated
        elif later != "same":
            if later is not None:
                body["@odata.count"] = later
        else:
            body["@odata.count"] = stated
        if number < len(pages):
            body["@odata.nextLink"] = server.url(f"/Entries?$count=true&$skiptoken={number + 1}")
        target = "/Entries?$count=true" if number == 1 else f"/Entries?$count=true&$skiptoken={number}"
        server.answer(target, body)
        start += size


def config(server: Any, **extra: Any) -> dict[str, Any]:
    return {
        "url": server.url("/Entries?$count=true"),
        "records_at": "value",
        "paging": {"next_link": "@odata.nextLink"},
        "total_at": "@odata.count",
        **extra,
    }


def run(settings: dict[str, Any], inputs: Ports | None = None) -> pl.DataFrame:
    return run_tool(GetApi(), inputs or Ports({}), settings)["rows"]


def refused(settings: dict[str, Any], inputs: Ports | None = None) -> str:
    with pytest.raises(ConfigError) as caught:
        run(settings, inputs)
    return str(caught.value)


class TestTheCount:
    def test_rows_matching_the_total_over_several_pages_are_read(self, api_server: Any) -> None:
        odata(api_server, 5, [2, 2, 1])
        assert run(config(api_server))["id"].to_list() == [1, 2, 3, 4, 5]

    @pytest.mark.parametrize(("stated", "got"), [(6, 5), (4, 5)])
    def test_rows_short_of_or_beyond_the_total_are_refused(self, api_server: Any, stated: int, got: int) -> None:
        odata(api_server, stated, [2, 2, 1])
        message = refused(config(api_server))
        assert f"got {got} rows for the request over 3 page(s)" in message
        assert f"total_at '@odata.count' that the source has {stated}" in message

    @pytest.mark.parametrize("later", [99, None])
    def test_later_pages_totals_are_ignored(self, api_server: Any, later: Any) -> None:
        odata(api_server, 3, [2, 1], later=later)
        assert run(config(api_server)).height == 3

    def test_a_later_page_does_not_rescue_a_wrong_first_total(self, api_server: Any) -> None:
        odata(api_server, 9, [2, 1], later=3)
        assert "the source has 9" in refused(config(api_server))


class TestPerRequest:
    def plan(self, server: Any, sizes: dict[str, tuple[int, int]]) -> tuple[dict[str, Any], Ports]:
        for week, (stated, size) in sizes.items():
            server.answer(f"/Entries?$count=true&w={week}", {"@odata.count": stated, "value": entries(1, size)})
        settings = config(
            server,
            paging=None,
            requests_from={"port": "weeks", "name_column": "week", "params": [{"name": "w", "column": "week"}]},
            request_column="week",
        )
        return settings, Ports({"weeks": pl.DataFrame({"week": list(sizes)})})

    def test_each_request_is_checked_against_its_own_total(self, api_server: Any) -> None:
        settings, weeks = self.plan(api_server, {"a": (2, 2), "b": (3, 3)})
        assert run(settings, weeks)["week"].to_list() == ["a", "a", "b", "b", "b"]

    def test_one_request_short_of_its_total_is_refused_naming_it(self, api_server: Any) -> None:
        settings, weeks = self.plan(api_server, {"a": (2, 2), "b": (3, 2)})
        message = refused(settings, weeks)
        assert "got 2 rows for request 'b' over 1 page(s)" in message and "the source has 3" in message


class TestTheValue:
    def test_no_total_on_the_first_answer_is_refused(self, api_server: Any) -> None:
        api_server.answer("/Entries?$count=true", {"value": entries(1, 2)})
        message = refused(config(api_server, paging=None))
        assert "found no '@odata.count' (total_at) on page 1" in message and "the answer has: value" in message

    @pytest.mark.parametrize(
        ("stated", "said"),
        [
            (41250.5, "found 41250.5 (a decimal)"),
            (3.0, "found 3.0 (a decimal)"),
            (True, "found true (true/false)"),
            ("3", 'found "3" (text)'),
            (-1, "found -1 (a whole number)"),
            (None, "found null (null)"),
            ({"n": 3}, "found an object (an object)"),
        ],
    )
    def test_a_total_that_is_not_a_whole_count_is_refused(self, api_server: Any, stated: Any, said: str) -> None:
        odata(api_server, stated, [3])
        message = refused(config(api_server))
        assert said in message and "a total is a whole number of records" in message

    def test_a_whole_number_is_accepted(self, api_server: Any) -> None:
        odata(api_server, 3, [3])
        assert run(config(api_server)).height == 3

    def test_total_at_with_csv_is_refused(self, api_server: Any) -> None:
        message = refused({"url": api_server.url("/x"), "format": "csv", "total_at": "count"})
        assert "with format: csv has no 'total_at'" in message


class TestWithMaxRows:
    def test_a_total_above_max_rows_with_rows_reaching_it_is_refused_by_max_rows(self, api_server: Any) -> None:
        odata(api_server, 5, [2, 2, 1])
        message = refused(config(api_server, max_rows=3))
        assert "reaching max_rows (3)" in message

    def test_a_total_above_max_rows_with_rows_below_it_is_refused_by_the_total(self, api_server: Any) -> None:
        odata(api_server, 5, [2])
        message = refused(config(api_server, max_rows=3))
        assert "got 2 rows" in message and "the source has 5" in message

    def test_rows_matching_a_total_below_max_rows_are_read(self, api_server: Any) -> None:
        odata(api_server, 3, [2, 1])
        assert run(config(api_server, max_rows=4)).height == 3


class TestNoRows:
    TYPES = [{"column": "id", "type": "Int64"}, {"column": "amount", "type": "Float64"}]

    def test_a_total_of_0_with_no_rows_and_allow_empty_is_the_empty_table(self, api_server: Any) -> None:
        odata(api_server, 0, [0])
        frame = run(config(api_server, allow_empty=True, column_types=self.TYPES))
        assert frame.height == 0 and frame.columns == ["id", "amount"]

    def test_a_total_of_0_with_rows_is_refused(self, api_server: Any) -> None:
        odata(api_server, 0, [2])
        assert "got 2 rows for the request over 1 page(s)" in refused(config(api_server, allow_empty=True, column_types=self.TYPES))

    def test_a_total_of_0_with_no_rows_and_no_allow_empty_is_refused_as_empty(self, api_server: Any) -> None:
        odata(api_server, 0, [0])
        assert "got no records" in refused(config(api_server))


class TestLandingAndReplay:
    def landed(self, server: Any, folder: Path, **extra: Any) -> dict[str, Any]:
        odata(server, 3, [2, 1])
        settings = config(server, land_to=str(folder), **extra)
        run(settings)
        return settings

    def replaying(self, settings: dict[str, Any]) -> dict[str, Any]:
        replay = {key: value for key, value in settings.items() if key != "land_to"}
        return {**replay, "replay_from": settings["land_to"]}

    def test_a_refused_total_lands_nothing(self, api_server: Any, tmp_path: Path) -> None:
        odata(api_server, 4, [2, 1])
        folder = tmp_path / "landed"
        assert "the source has 4" in refused(config(api_server, land_to=str(folder)))
        assert not folder.exists()

    def test_every_manifest_entry_records_the_total(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        self.landed(api_server, folder)
        manifest = json.loads((folder / "manifest.json").read_bytes())
        assert [entry["total"] for entry in manifest.values()] == [3, 3]
        assert list(manifest["page-0001.json"])[-1] == "total"
        assert json.loads((folder / "landing.json").read_bytes())["total_at"] == "@odata.count"

    def test_without_total_at_no_total_is_recorded(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        self.landed(api_server, folder, total_at=None)
        manifest = json.loads((folder / "manifest.json").read_bytes())
        assert all("total" not in entry for entry in manifest.values())
        assert "total_at" not in json.loads((folder / "landing.json").read_bytes())

    def test_a_replay_left_alone_gives_the_live_rows(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        settings = self.landed(api_server, folder)
        assert run(self.replaying(settings))["id"].to_list() == [1, 2, 3]

    def test_a_landed_answer_that_lost_a_record_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        settings = self.landed(api_server, folder)
        # Drop a record from page 2 and make the manifest agree, so only the total can catch it.
        page = folder / "page-0002.json"
        body = json.loads(page.read_bytes())
        body["value"] = []
        tampered = json.dumps(body).encode()
        page.write_bytes(tampered)
        manifest = json.loads((folder / "manifest.json").read_bytes())
        manifest["page-0002.json"].update(bytes=len(tampered), sha256=hashlib.sha256(tampered).hexdigest(), rows=0)
        (folder / "manifest.json").write_bytes(json.dumps(manifest).encode())
        message = refused(self.replaying(settings))
        assert "got 2 rows for the request over 2 page(s)" in message and "the source has 3" in message

    @pytest.mark.parametrize(("total", "said"), [(4, "its manifest says 4"), ("3", "holds '3' as total, not a count"), (-1, "not a count")])
    def test_a_manifest_total_that_disagrees_or_is_not_a_count_is_refused(
        self, api_server: Any, tmp_path: Path, total: Any, said: str
    ) -> None:
        folder = tmp_path / "landed"
        settings = self.landed(api_server, folder)
        manifest = json.loads((folder / "manifest.json").read_bytes())
        manifest["page-0002.json"]["total"] = total
        (folder / "manifest.json").write_bytes(json.dumps(manifest).encode())
        assert said in refused(self.replaying(settings))

    def test_a_replay_without_total_at_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        settings = self.landed(api_server, folder)
        message = refused({**self.replaying(settings), "total_at": None})
        assert "landed with total_at '@odata.count', and this step has total_at None" in message

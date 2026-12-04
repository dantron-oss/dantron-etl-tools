"""Tests for get_api's on_error: record: a planned request that fails is left out and recorded.

Every request goes to a server on this computer. The rules pinned here, each with its mirror:

- on_error: record with requests_from carries on past a request that gets an error status after its
  retries (404, 500 after retries, 403), or no answer (a timeout or a lost connection). The request
  goes on `failures`, one row: request, url (query values hidden; url_from named for its value),
  status (null when no answer came) and error. The others are on `rows`, and a note counts the
  failures. The mirror: under stop, the default, the first failure stops the run exactly as before.
- A request is all or nothing: one that fails on page 2 loses its page 1 rows too.
- Still stops under record: a 401 on one of three; every planned request failing, 403s included,
  saying how many and showing the first; an answer with a success status that cannot be read (not
  JSON, records_at missing); max_rows; a name that does not resolve; a Retry-After past max_wait.
  The mirror: a 403 on one of three is recorded.
- `failures` always has its columns: zero rows under stop, and under record with nothing failed.
- record without requests_from is refused at load; stop without it loads.
- With land_to: only the requests that worked are landed; the manifest lists each failure as
  'failed: <name>' with no file; replay_from under record gives the same `rows` and `failures`;
  under stop a landing with failures is refused. A manifest giving a request no page and no failure
  is refused, and so is one giving a failed request pages.
- A secret never appears on `failures`.
- A flow that never reads `failures` still loads and runs; one that reads it gets the rows.
"""

import json
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl import load_pipeline, run_pipeline
from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools import _http
from dantron_etl.tools.get_api import GetApi

ACCOUNTS = pl.DataFrame({"account": ["4000", "1000", "2000"]})
SCHEMA = {"request": pl.String, "url": pl.String, "status": pl.Int64, "error": pl.String}


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []
    monkeypatch.setattr(_http, "sleep", waited.append)
    return waited


def settings(server: Any, **config: Any) -> dict[str, Any]:
    return {
        "url": server.url("/b"),
        "requests_from": {"port": "accounts", "name_column": "account", "params": [{"name": "id", "column": "account"}]},
        "request_column": "account",
        "on_error": "record",
        **config,
    }


def run(server: Any, plan: pl.DataFrame = ACCOUNTS, **config: Any) -> Ports:
    return run_tool(GetApi(), Ports({"accounts": plan}), settings(server, **config))


def refused(server: Any, plan: pl.DataFrame = ACCOUNTS, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        run(server, plan, **config)
    return str(caught.value)


def answer_all(server: Any, failing: dict[str, dict[str, Any]] | None = None) -> None:
    """Answer each account with one balance, except the ones in ``failing``, answered as given."""
    for account in ACCOUNTS["account"]:
        if failing and account in failing:
            server.answer(f"/b?id={account}", **failing[account])
        else:
            server.answer(f"/b?id={account}", [{"balance": int(account)}])


class TestRecorded:
    def test_a_404_is_left_out_and_recorded_and_the_others_kept(self, api_server: Any) -> None:
        answer_all(api_server, {"1000": {"body": {"error": "no account 1000"}, "status": 404}})

        result = run(api_server)

        assert result["rows"].rows() == [(4000, "4000"), (2000, "2000")]
        assert result["failures"].schema == pl.Schema(SCHEMA)
        assert result["failures"].rows() == [
            ("1000", f"{api_server.base}/b?id=...", 404, 'HTTP 404 Not Found: {"error": "no account 1000"}')
        ]
        assert result.notes == ("1 of 3 request(s) failed and were left out of 'rows'; each is a row on 'failures'",)

    def test_a_server_failure_is_recorded_after_its_retries(self, api_server: Any, waits: list[float]) -> None:
        answer_all(api_server, {"1000": {"body": {"error": "down"}, "status": 500}})

        failures = run(api_server, retries=2)["failures"]

        assert failures["status"].to_list() == [500]
        assert failures["error"].to_list() == ['HTTP 500 Internal Server Error after 3 tries: {"error": "down"}']
        assert waits == [1.0, 2.0]

    def test_a_403_on_one_of_three_is_recorded(self, api_server: Any) -> None:
        answer_all(api_server, {"2000": {"body": {"error": "restricted"}, "status": 403}})
        result = run(api_server)
        assert result["failures"]["status"].to_list() == [403]
        assert result["rows"]["account"].to_list() == ["4000", "1000"]

    def test_a_timeout_is_recorded_with_no_status(self, api_server: Any) -> None:
        answer_all(api_server, {"1000": {"body": [{"balance": 1}], "delay": 1.5}})

        failures = run(api_server, timeout=0.3)["failures"]

        assert failures["status"].to_list() == [None]
        assert failures["error"].to_list() == ["no answer within 0.3 seconds (timeout)"]

    def test_a_timeout_after_its_retries_is_recorded_with_the_count(self, api_server: Any) -> None:
        answer_all(api_server, {"1000": {"body": [{"balance": 1}], "delay": 1.5}})
        failures = run(api_server, timeout=0.3, retries=1, retry_on_timeout=True)["failures"]
        assert failures["error"][0].startswith("it timed out 2 times in 2 tries")

    def test_a_lost_connection_is_recorded_with_no_status(self, api_server: Any) -> None:
        answer_all(api_server, {"1000": {"drop": "close"}})

        failures = run(api_server, retries=1, retry_on_connection_error=True)["failures"]

        assert failures["status"].to_list() == [None]
        assert failures["error"][0].startswith("the connection was lost 2 times in 2 tries")

    def test_a_request_is_all_or_nothing(self, api_server: Any) -> None:
        api_server.answer("/b?id=4000&page=1", [{"balance": 1}])
        api_server.answer("/b?id=4000&page=2", [])
        api_server.answer("/b?id=1000&page=1", [{"balance": 2}])
        api_server.answer("/b?id=1000&page=2", {"error": "gone"}, status=410)
        api_server.answer("/b?id=2000&page=1", [])

        result = run(api_server, paging={"page_param": "page"})

        assert result["rows"].rows() == [(1, "4000")]
        assert result["failures"]["request"].to_list() == ["1000"]

    def test_url_from_is_named_for_its_value(self, api_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LEDGER_API_URL", api_server.base + "/")
        answer_all(api_server, {"1000": {"body": {}, "status": 404}})
        config = {"url": None, "url_from": "LEDGER_API_URL", "url_path": "b"}
        assert run(api_server, **config)["failures"]["url"].to_list() == ["${LEDGER_API_URL}/b?id=..."]

    def test_a_secret_never_appears_on_failures(self, api_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LEDGER_TOKEN", "t0ken-value")
        answer_all(api_server, {"1000": {"body": {"echo": "Bearer t0ken-value"}, "status": 400}})
        failures = run(api_server, auth={"kind": "bearer", "token_from": "LEDGER_TOKEN"})["failures"]
        assert "t0ken-value" not in str(failures.rows()) and "[hidden]" in failures["error"][0]

    def test_nothing_failed_gives_failures_with_its_columns_and_no_rows(self, api_server: Any) -> None:
        answer_all(api_server)
        result = run(api_server)
        assert result["failures"].schema == pl.Schema(SCHEMA) and result["failures"].height == 0
        assert result.notes == ()


class TestStillStops:
    def test_the_mirror_under_stop_the_first_failure_stops_as_before(self, api_server: Any) -> None:
        answer_all(api_server, {"1000": {"body": {"error": "no account 1000"}, "status": 404}})
        message = refused(api_server, on_error="stop")
        assert message == (
            f"get_api got HTTP 404 Not Found for page 1 of request '1000' from {api_server.base}/b?id=...: "
            '{"error": "no account 1000"}'
        )

    def test_under_stop_failures_has_its_columns_and_no_rows(self, api_server: Any) -> None:
        answer_all(api_server)
        failures = run(api_server, on_error="stop")["failures"]
        assert failures.schema == pl.Schema(SCHEMA) and failures.height == 0

    def test_a_401_on_one_of_three_stops(self, api_server: Any) -> None:
        answer_all(api_server, {"1000": {"body": {"error": "bad token"}, "status": 401}})
        message = refused(api_server)
        assert "HTTP 401" in message and "request '1000'" in message
        assert len(api_server.requests) == 2

    def test_a_403_on_every_request_stops_by_the_every_request_rule(self, api_server: Any) -> None:
        for account in ACCOUNTS["account"]:
            api_server.answer(f"/b?id={account}", {"error": "no access"}, status=403)
        message = refused(api_server)
        assert "every one of the 3 planned request(s) failed" in message
        assert f"The first, request '4000', failed at {api_server.base}/b?id=...: HTTP 403 Forbidden" in message

    def test_every_request_failing_stops(self, api_server: Any) -> None:
        message = refused(api_server)
        assert "got nothing: every one of the 3 planned request(s) failed" in message and "HTTP 404" in message

    def test_the_mirror_an_empty_plan_is_not_every_request_failing(self, api_server: Any) -> None:
        empty = ACCOUNTS.clear()
        config = {"allow_empty": True, "column_types": [{"column": "balance", "type": "Int64"}]}
        result = run(api_server, empty, **config)
        assert result["rows"].height == 0 and result["failures"].height == 0

    @pytest.mark.parametrize(
        ("failing", "said"),
        [
            ({"raw": b"<html>oops</html>"}, "that is not JSON"),
            ({"body": {"items": []}}, "found no 'data' (records_at)"),
        ],
        ids=["not-json", "records-at-missing"],
    )
    def test_an_answer_that_cannot_be_read_stops(self, api_server: Any, failing: dict[str, Any], said: str) -> None:
        for account in ACCOUNTS["account"]:
            api_server.answer(f"/b?id={account}", {"data": [{"balance": 1}]})
        api_server.routes.pop("/b?id=1000")
        api_server.answer("/b?id=1000", **failing)
        assert said in refused(api_server, records_at="data")

    def test_max_rows_stops(self, api_server: Any) -> None:
        answer_all(api_server)
        assert "reaching max_rows (1)" in refused(api_server, max_rows=1)

    def test_a_name_that_does_not_resolve_stops(self, api_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        import socket

        def unresolved(*args: Any, **kwargs: Any) -> Any:
            raise socket.gaierror(-2, "Name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", unresolved)
        message = refused(api_server, url="https://ledger.example.invalid/b")
        assert "Name or service not known" in message and "every one" not in message

    def test_a_wait_past_max_wait_stops(self, api_server: Any) -> None:
        answer_all(api_server, {"1000": {"body": {}, "status": 429, "headers": {"Retry-After": "120"}}})
        assert "more than max_wait (60)" in refused(api_server)

    def test_record_without_requests_from_is_refused_at_load(self, api_server: Any) -> None:
        with pytest.raises(ConfigError) as caught:
            run_tool(GetApi(), Ports({}), {"url": api_server.url("/b"), "on_error": "record"})
        assert "on_error: record only with 'requests_from'" in str(caught.value)
        assert api_server.requests == []

    def test_the_mirror_stop_without_requests_from_loads(self, api_server: Any) -> None:
        api_server.answer("/b", [{"balance": 1}])
        result = run_tool(GetApi(), Ports({}), {"url": api_server.url("/b"), "on_error": "stop"})
        assert result["rows"].height == 1 and result["failures"].height == 0


class TestLandedAndReplayed:
    def test_only_the_successes_land_and_the_manifest_lists_the_failure(self, api_server: Any, tmp_path: Path) -> None:
        answer_all(api_server, {"1000": {"body": {"error": "no account 1000"}, "status": 404}})
        folder = tmp_path / "landed"

        live = run(api_server, land_to=str(folder))
        manifest = json.loads((folder / "manifest.json").read_bytes())
        landing = json.loads((folder / "landing.json").read_bytes())

        assert sorted(path.name for path in folder.iterdir()) == ["landing.json", "manifest.json", "page-0001.json", "page-0002.json"]
        assert list(manifest) == ["page-0001.json", "page-0002.json", "failed: 1000"]
        failed = manifest["failed: 1000"]
        assert (failed["request"], failed["status"], failed["bytes"], failed["page"]) == ("1000", 404, None, None)
        assert failed["error"] == 'HTTP 404 Not Found: {"error": "no account 1000"}'
        assert [entry["name"] for entry in landing["requests"]] == ["4000", "1000", "2000"]

        replay = {"replay_from": str(folder), "land_to": None}
        replayed = run(api_server, **replay)
        assert replayed["rows"].equals(live["rows"]) and replayed["failures"].equals(live["failures"])
        assert len(api_server.requests) == 3

    def test_under_stop_a_landing_with_failures_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        answer_all(api_server, {"1000": {"body": {}, "status": 404}})
        run(api_server, land_to=str(tmp_path / "landed"))
        message = refused(api_server, replay_from=str(tmp_path / "landed"), on_error="stop")
        assert "lists 1 request(s) that failed" in message and "on_error: record" in message

    def test_a_landing_overwritten_keeps_no_failure_entry_as_a_file(self, api_server: Any, tmp_path: Path) -> None:
        answer_all(api_server, {"1000": {"body": {}, "status": 404}})
        folder = tmp_path / "landed"
        run(api_server, land_to=str(folder))
        run(api_server, land_to=str(folder), overwrite=True)
        assert "failed: 1000" in json.loads((folder / "manifest.json").read_bytes())

    def test_a_manifest_giving_a_request_no_page_and_no_failure_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        answer_all(api_server, {"1000": {"body": {}, "status": 404}})
        folder = tmp_path / "landed"
        run(api_server, land_to=str(folder))
        manifest = json.loads((folder / "manifest.json").read_bytes())
        del manifest["failed: 1000"]
        (folder / "manifest.json").write_bytes(json.dumps(manifest).encode())

        message = refused(api_server, replay_from=str(folder))

        assert "lists no page for request '1000', and does not list it as failed" in message

    def test_a_manifest_giving_a_failed_request_pages_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        answer_all(api_server, {"1000": {"body": {}, "status": 404}})
        folder = tmp_path / "landed"
        run(api_server, land_to=str(folder))
        manifest = json.loads((folder / "manifest.json").read_bytes())
        manifest["failed: 4000"] = {**manifest["failed: 1000"], "request": "4000"}
        (folder / "manifest.json").write_bytes(json.dumps(manifest).encode())

        assert "lists request '4000' as failed and also lists pages for it" in refused(api_server, replay_from=str(folder))


class TestInAFlow:
    def flow(self, server: Any, tmp_path: Path, read_failures: bool) -> dict[str, Any]:
        (tmp_path / "accounts.csv").write_bytes(b"account\n4000\n1000\n2000\n")
        steps: list[dict[str, Any]] = [
            {"id": "accounts", "tool": "read_csv", "config": {"path": str(tmp_path / "accounts.csv"), "column_types": [{"column": "account", "type": "String"}]}},
            {"id": "balances", "tool": "get_api", "config": settings(server), "inputs": {"accounts": "accounts.rows"}},
            {"id": "save", "tool": "write_csv", "config": {"path": str(tmp_path / "balances.csv")}, "inputs": {"rows": "balances.rows"}},
        ]
        if read_failures:
            steps.append(
                {"id": "save_failures", "tool": "write_csv", "config": {"path": str(tmp_path / "failed.csv")}, "inputs": {"rows": "balances.failures"}}
            )
        return {"name": "balances", "steps": steps}

    def test_a_flow_that_never_reads_failures_loads_and_runs(self, api_server: Any, tmp_path: Path) -> None:
        answer_all(api_server, {"1000": {"body": {}, "status": 404}})
        run_pipeline(load_pipeline(self.flow(api_server, tmp_path, read_failures=False)))
        assert (tmp_path / "balances.csv").read_bytes().splitlines()[1:] == [b"4000,4000", b"2000,2000"]

    def test_a_flow_that_reads_failures_gets_them(self, api_server: Any, tmp_path: Path) -> None:
        answer_all(api_server, {"1000": {"body": {}, "status": 404}})
        run_pipeline(load_pipeline(self.flow(api_server, tmp_path, read_failures=True)))
        lines = (tmp_path / "failed.csv").read_bytes().splitlines()
        assert lines[0] == b"request,url,status,error" and lines[1].startswith(b"1000,")

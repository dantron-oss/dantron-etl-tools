"""Tests for get_api's landing ('land_to') and replay ('replay_from'): answers kept as they came, read back later.

Every request goes to a server on this computer. The rules pinned here, each with its mirror:

- land_to saves every answer byte for byte, as page-0001.json, page-0002.json ... counted over the
  whole step; land_name names one request's file; land_name_column names each plan request's file;
  a named request's later pages are 'name.p0002.json'. CSV answers end in .csv.
- manifest.json is keyed by file name, so read_json with key_column reads it as one row per file. Each
  entry has exactly: request, source, method, status, received_at, bytes, sha256, rows, page.
  'source' keeps the parameter names and loses their values. landing.json keeps method, format,
  records_at, and each request's name and body SHA-256.
- A landed name that cannot be a file name, has the wrong ending, is kept for the landing, looks like
  a later page, or names the same file as another (capitals ignored) is refused before any request.
- A folder holding a manifest is refused before any request unless overwrite: true; overwrite
  replaces it and removes a file the old manifest listed that this run does not land. A folder whose
  parent is missing, and a land_to that is a file, are refused.
- A run refused part way lands nothing; a failure while landing leaves no manifest. A preview lands
  in its own run folder, never in land_to: tests/viewer/test_preview_lands_in_run_folder.py.
- No secret reaches a landed file or a message: a bearer token, an x-api-key from header_from, an
  oauth2 client secret and issued token, and a key in the query. An answer echoing a secret is
  refused and nothing is landed.
- replay_from reads the landed files and gives exactly the frame the live call gave: JSON with
  Decimals, CSV, a plan with paging, and oauth2; it opens no socket and needs no variable set.
- Replay refuses: a folder with no manifest, a changed file (naming it), a missing file, another
  method, format or records_at, another plan (count, name, body), a manifest whose rows disagree, a
  manifest naming a file outside the folder, and land_to with replay_from. max_rows holds in replay.
- Landing and replay work in S3 (moto, in memory).
- '@odata.nextLink' naming a page already read is refused.
"""

import hashlib
import json
import socket
import urllib.request
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools import _api_landing
from dantron_etl.tools.get_api import GetApi
from dantron_etl.tools.read_json import ReadJson

TOKEN = "tok-5f1c9e0a7b"
API_KEY = "key-0e2f4a6c8b"
CLIENT_SECRET = "cs-3a9b7c5d1e"
ISSUED = "issued-7d5c3b1a9f"
QUERY_KEY = "qk-77aa55cc33"
SECRETS = (TOKEN, API_KEY, CLIENT_SECRET, ISSUED, QUERY_KEY)
FIELDS = ["request", "source", "method", "status", "received_at", "bytes", "sha256", "rows", "page"]

PAGE_1 = b'{"data": [{"invoice": "INV-1", "amount": 1234.56}, {"invoice": "INV-2", "amount": 0.10}]}'
PAGE_2 = b'{"data": [{"invoice": "INV-3", "amount": 100.1}]}'
PAGE_3 = b'{"data": []}'
TYPES = [{"column": "amount", "type": "Decimal", "places": 2}]


@pytest.fixture
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_TOKEN", TOKEN)
    monkeypatch.setenv("API_KEY", API_KEY)
    monkeypatch.setenv("CLIENT_ID", "client-a")
    monkeypatch.setenv("CLIENT_SECRET", CLIENT_SECRET)


def run(config: dict[str, Any], inputs: Ports | None = None) -> Ports:
    return run_tool(GetApi(), inputs or Ports({}), config)


def refused(config: dict[str, Any], inputs: Ports | None = None, error: type[Exception] = ConfigError) -> str:
    with pytest.raises(error) as caught:
        run(config, inputs)
    return str(caught.value)


def paged(server: Any, folder: Path, **extra: Any) -> dict[str, Any]:
    server.answer("/invoices?status=open&page=1", raw=PAGE_1)
    server.answer("/invoices?status=open&page=2", raw=PAGE_2)
    server.answer("/invoices?status=open&page=3", raw=PAGE_3)
    return {
        "url": server.url("/invoices"),
        "params": [{"name": "status", "value": "open"}],
        "records_at": "data",
        "paging": {"page_param": "page"},
        "column_types": TYPES,
        "land_to": str(folder),
        **extra,
    }


def replaying(config: dict[str, Any]) -> dict[str, Any]:
    replay = {key: value for key, value in config.items() if key not in ("land_to", "overwrite")}
    return {**replay, "replay_from": config["land_to"]}


def manifest(folder: Path) -> dict[str, Any]:
    return json.loads((folder / "manifest.json").read_bytes())


def every_byte(folder: Path) -> bytes:
    return b"".join(path.read_bytes() for path in sorted(folder.iterdir()))


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Make every socket and every urllib request fail, so a replay that reached for the network would fail."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a replay opened a connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)
    yield


class TestLanding:
    def test_each_answer_is_saved_byte_for_byte_and_listed(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        run(paged(api_server, folder))
        assert (folder / "page-0001.json").read_bytes() == PAGE_1
        assert (folder / "page-0002.json").read_bytes() == PAGE_2
        assert (folder / "page-0003.json").read_bytes() == PAGE_3
        entries = manifest(folder)
        assert list(entries) == ["page-0001.json", "page-0002.json", "page-0003.json"]
        first = entries["page-0001.json"]
        assert list(first) == FIELDS
        assert first["request"] is None and first["method"] == "GET" and first["status"] == 200
        assert first["source"] == f"{api_server.url('/invoices')}?status=...&page=..."
        assert first["bytes"] == len(PAGE_1) and first["sha256"] == hashlib.sha256(PAGE_1).hexdigest()
        assert [entry["rows"] for entry in entries.values()] == [2, 1, 0]
        assert [entry["page"] for entry in entries.values()] == [1, 2, 3]
        assert first["received_at"].endswith("Z") and first["received_at"][4] == "-"

    def test_landing_json_keeps_the_settings_a_replay_must_match(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        run(paged(api_server, folder))
        settings = json.loads((folder / "landing.json").read_bytes())
        assert settings["method"] == "get" and settings["format"] == "json" and settings["records_at"] == "data"
        assert settings["requests"] == [{"name": None, "body_sha256": None}]

    def test_read_json_with_key_column_reads_the_manifest_as_one_row_per_file(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        run(paged(api_server, folder))
        frame = run_tool(ReadJson(), Ports({}), {"path": str(folder / "manifest.json"), "key_column": "file"})["rows"]
        assert frame.columns == ["file", *FIELDS]
        assert frame["file"].to_list() == ["page-0001.json", "page-0002.json", "page-0003.json"]

    def test_land_name_names_the_file_and_later_pages_take_their_number(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        run(paged(api_server, folder, land_name="invoices.json"))
        assert sorted(path.name for path in folder.iterdir()) == [
            "invoices.json", "invoices.p0002.json", "invoices.p0003.json", "landing.json", "manifest.json"
        ]
        assert (folder / "invoices.p0002.json").read_bytes() == PAGE_2
        config = paged(api_server, folder, land_name="invoices.json")
        assert run(replaying(config))["rows"].height == 3

    def test_land_name_column_names_each_requests_file(self, api_server: Any, tmp_path: Path) -> None:
        api_server.answer("/api/card/4820/query/csv", raw=b"region,amount\nNorth,1.00\n", headers={"Content-Type": "text/csv"})
        api_server.answer("/api/card/4821/query/csv", raw=b"region,amount\nSouth,2.00\n", headers={"Content-Type": "text/csv"})
        plan = pl.DataFrame({"card": ["4820", "4821"], "path": ["4820/query/csv", "4821/query/csv"], "file": ["card_4820.csv", "card_4821.csv"]})
        folder = tmp_path / "landed"
        config = {
            "url": api_server.url("/api/card"),
            "method": "post",
            "format": "csv",
            "requests_from": {"port": "cards", "name_column": "card", "url_path_column": "path", "land_name_column": "file"},
            "request_column": "card",
            "land_to": str(folder),
        }
        run(config, Ports({"cards": plan}))
        entries = manifest(folder)
        assert list(entries) == ["card_4820.csv", "card_4821.csv"]
        assert [entry["request"] for entry in entries.values()] == ["4820", "4821"]
        assert entries["card_4820.csv"]["method"] == "POST"
        assert (folder / "card_4821.csv").read_bytes() == b"region,amount\nSouth,2.00\n"

    def test_a_csv_answer_without_a_name_ends_in_csv(self, api_server: Any, tmp_path: Path) -> None:
        api_server.answer("/x", raw=b"a\n1\n", headers={"Content-Type": "text/csv"})
        run({"url": api_server.url("/x"), "format": "csv", "land_to": str(tmp_path / "landed")})
        assert list(manifest(tmp_path / "landed")) == ["page-0001.csv"]

    @pytest.mark.parametrize(
        ("name", "said"),
        [
            ("a/b.json", "holds '/'"),
            ("rates.csv", "does not end in '.json'"),
            ("manifest.json", "keeps for itself"),
            ("landing.json", "keeps for itself"),
            ("rates.p0002.json", "later page"),
            (".rates.json", "starts with a full stop"),
        ],
    )
    def test_a_bad_land_name_is_refused(self, api_server: Any, tmp_path: Path, name: str, said: str) -> None:
        assert said in refused({"url": api_server.url("/x"), "land_to": str(tmp_path / "landed"), "land_name": name})
        assert api_server.requests == []

    def test_two_requests_naming_one_file_are_refused_before_any_request(self, api_server: Any, tmp_path: Path) -> None:
        plan = pl.DataFrame({"week": ["a", "b"], "file": ["Week.json", "week.json"]})
        config = {
            "url": api_server.url("/x"),
            "requests_from": {"port": "weeks", "name_column": "week", "land_name_column": "file"},
            "request_column": "week",
            "land_to": str(tmp_path / "landed"),
        }
        message = refused(config, Ports({"weeks": plan}), DataError)
        assert "'Week.json' and 'week.json'" in message
        assert api_server.requests == []

    def test_a_plan_name_with_the_wrong_ending_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        plan = pl.DataFrame({"week": ["a"], "file": ["week.csv"]})
        config = {
            "url": api_server.url("/x"),
            "requests_from": {"port": "weeks", "name_column": "week", "land_name_column": "file"},
            "request_column": "week",
            "land_to": str(tmp_path / "landed"),
        }
        assert "does not end in '.json'" in refused(config, Ports({"weeks": plan}))


class TestTheFolder:
    def test_a_folder_holding_a_manifest_is_refused_before_any_request(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        run(paged(api_server, folder))
        asked = len(api_server.requests)
        message = refused(paged(api_server, folder))
        assert "already holds a manifest.json" in message and "overwrite: true" in message
        assert len(api_server.requests) == asked

    def test_overwrite_replaces_it_and_removes_a_page_no_longer_landed(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        run(paged(api_server, folder))
        (folder / "notes.txt").write_bytes(b"kept")
        api_server.routes.clear()
        api_server.answer("/x", raw=PAGE_2)
        run({"url": api_server.url("/x"), "records_at": "data", "land_to": str(folder), "overwrite": True})
        assert sorted(path.name for path in folder.iterdir()) == ["landing.json", "manifest.json", "notes.txt", "page-0001.json"]
        assert (folder / "page-0001.json").read_bytes() == PAGE_2

    def test_a_folder_without_a_manifest_is_landed_in(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        folder.mkdir()
        run(paged(api_server, folder))
        assert (folder / "manifest.json").is_file()

    def test_a_folder_whose_parent_is_missing_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        message = refused({"url": api_server.url("/x"), "land_to": str(tmp_path / "no" / "landed")})
        assert "does not exist" in message and api_server.requests == []

    def test_a_land_to_that_is_a_file_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        (tmp_path / "landed").write_bytes(b"")
        assert "is a file, not a folder" in refused({"url": api_server.url("/x"), "land_to": str(tmp_path / "landed")})

    @pytest.mark.parametrize(("field", "value"), [("land_name", "a.json"), ("overwrite", True)])
    def test_a_landing_setting_without_land_to_is_refused(self, api_server: Any, field: str, value: Any) -> None:
        assert "only with 'land_to'" in refused({"url": api_server.url("/x"), field: value})

    def test_overwrite_with_replay_from_is_refused(self, tmp_path: Path) -> None:
        message = refused({"url": "https://example.com/x", "replay_from": str(tmp_path), "overwrite": True})
        assert "'overwrite' only with 'land_to'" in message

    def test_land_to_with_replay_from_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        message = refused({"url": api_server.url("/x"), "land_to": str(tmp_path / "a"), "replay_from": str(tmp_path / "b")})
        assert "'land_to' or 'replay_from', not both" in message

    def test_s3_encryption_without_an_s3_folder_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        message = refused({"url": api_server.url("/x"), "land_to": str(tmp_path / "a"), "s3_encryption": "AES256"})
        assert "'s3_encryption'" in message and "not an 's3://' address" in message


class TestNothingHalfLanded:
    def test_a_run_refused_part_way_lands_nothing(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        api_server.answer("/x?page=1", raw=PAGE_1)
        api_server.answer("/x?page=2", raw=b'{"data": [{"invoice": 3, "amount": "text"}]}')
        api_server.answer("/x?page=3", raw=PAGE_3)
        config = {"url": api_server.url("/x"), "records_at": "data", "paging": {"page_param": "page"}, "land_to": str(folder)}
        refused(config, error=DataError)
        assert not folder.exists()

    def test_a_failure_while_landing_leaves_no_manifest(self, api_server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        folder = tmp_path / "landed"
        run(paged(api_server, folder))
        real = _api_landing._write

        def failing(tool: str, path: str, data: bytes, *args: Any, **kwargs: Any) -> None:
            if path.endswith("landing.json"):
                raise OSError("disk full")
            real(tool, path, data, *args, **kwargs)

        monkeypatch.setattr(_api_landing, "_write", failing)
        with pytest.raises(Exception, match="disk full"):
            run(paged(api_server, folder, overwrite=True))
        assert not (folder / "manifest.json").exists()


class TestNoSecretIsLanded:
    def auth_config(self, server: Any, folder: Path) -> dict[str, Any]:
        server.answer("/token", {"access_token": ISSUED, "token_type": "Bearer"})
        server.answer(f"/x?key={QUERY_KEY}", [{"amount": 1.5}])
        return {
            "url": server.url(f"/x?key={QUERY_KEY}"),
            "auth": {
                "kind": "oauth2_client_credentials",
                "token_url": server.url("/token"),
                "client_id_from": "CLIENT_ID",
                "client_secret_from": "CLIENT_SECRET",
            },
            "header_from": [{"name": "x-api-key", "env": "API_KEY"}],
            "land_to": str(folder),
        }

    def test_oauth2_an_api_key_and_a_query_key_never_reach_a_landed_file(
        self, api_server: Any, tmp_path: Path, secrets: None
    ) -> None:
        folder = tmp_path / "landed"
        run(self.auth_config(api_server, folder))
        sent = {name.lower(): value for name, value in api_server.requests[-1][2].items()}
        assert sent["authorization"] == f"Bearer {ISSUED}" and sent["x-api-key"] == API_KEY
        landed = every_byte(folder)
        assert all(secret.encode() not in landed for secret in SECRETS)
        assert b"Bearer" not in landed and b"Authorization" not in landed and b"x-api-key" not in landed
        assert manifest(folder)["page-0001.json"]["source"].endswith("/x?key=...")

    def test_a_bearer_token_never_reaches_a_landed_file(self, api_server: Any, tmp_path: Path, secrets: None) -> None:
        folder = tmp_path / "landed"
        run(paged(api_server, folder, auth={"kind": "bearer", "token_from": "API_TOKEN"}))
        assert TOKEN.encode() not in every_byte(folder)

    def test_an_answer_echoing_a_secret_is_refused_and_nothing_is_landed(
        self, api_server: Any, tmp_path: Path, secrets: None
    ) -> None:
        folder = tmp_path / "landed"
        api_server.answer("/x", [{"seen": API_KEY}])
        config = {"url": api_server.url("/x"), "header_from": [{"name": "x-api-key", "env": "API_KEY"}], "land_to": str(folder)}
        message = refused(config)
        assert "holds a secret value" in message and API_KEY not in message
        assert not folder.exists()

    def test_oauth2_lands_and_replays_the_same_rows(self, api_server: Any, tmp_path: Path, secrets: None, monkeypatch: pytest.MonkeyPatch) -> None:
        folder = tmp_path / "landed"
        config = self.auth_config(api_server, folder)
        live = run(config)["rows"]
        for name in ("API_KEY", "CLIENT_ID", "CLIENT_SECRET"):
            monkeypatch.delenv(name)
        assert run(replaying(config))["rows"].equals(live)


class TestReplay:
    def test_replay_gives_the_live_frame_exactly_and_opens_no_socket(
        self, api_server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        folder = tmp_path / "landed"
        config = paged(api_server, folder)
        live = run(config)["rows"]
        assert live["amount"].to_list() == [Decimal("1234.56"), Decimal("0.10"), Decimal("100.10")]
        monkeypatch.setattr(socket.socket, "connect", _no_connection)
        monkeypatch.setattr(urllib.request.OpenerDirector, "open", _no_connection)
        replayed = run(replaying(config))
        assert replayed["rows"].equals(live) and replayed["rows"].schema == live.schema
        assert [read.sha256 for read in replayed.files_read] == [hashlib.sha256(page).hexdigest() for page in (PAGE_1, PAGE_2, PAGE_3)]

    def test_the_no_socket_guard_does_catch_a_live_call(self, api_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        api_server.answer("/x", [{"a": 1}])
        monkeypatch.setattr(urllib.request.OpenerDirector, "open", _no_connection)
        with pytest.raises(Exception, match="opened a connection"):
            run({"url": api_server.url("/x")})

    def test_replay_needs_no_variable(self, api_server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secrets: None) -> None:
        monkeypatch.setenv("INVOICES_URL", api_server.url(""))
        folder = tmp_path / "landed"
        config = paged(api_server, folder, auth={"kind": "bearer", "token_from": "API_TOKEN"})
        config = {**{k: v for k, v in config.items() if k != "url"}, "url_from": "INVOICES_URL", "url_path": "invoices"}
        live = run(config)["rows"]
        monkeypatch.delenv("INVOICES_URL")
        monkeypatch.delenv("API_TOKEN")
        assert run(replaying(config))["rows"].equals(live)

    def test_a_plan_with_paging_and_csv_replays_to_the_same_stacked_rows(self, api_server: Any, tmp_path: Path) -> None:
        csv = {"Content-Type": "text/csv"}
        for card, pages in (("4820", [b"region,amount\nNorth,1234.56\n", b"region,amount\nSouth,0.10\n"]), ("4821", [b"region,amount\nWest,7.00\n"])):
            for number, body in enumerate([*pages, b"region,amount\n"], start=1):
                api_server.answer(f"/api/card/{card}/query/csv?page={number}", raw=body, headers=csv)
        plan = pl.DataFrame({"card": ["4820", "4821"], "path": ["4820/query/csv", "4821/query/csv"], "file": ["c_4820.csv", "c_4821.csv"]})
        folder = tmp_path / "landed"
        config = {
            "url": api_server.url("/api/card"),
            "method": "post",
            "body": '{"parameters": []}',
            "format": "csv",
            "paging": {"page_param": "page"},
            "requests_from": {"port": "cards", "name_column": "card", "url_path_column": "path", "land_name_column": "file"},
            "request_column": "card",
            "column_types": TYPES,
            "land_to": str(folder),
        }
        live = run(config, Ports({"cards": plan}))["rows"]
        assert live["card"].to_list() == ["4820", "4820", "4821"]
        assert sorted(manifest(folder)) == ["c_4820.csv", "c_4820.p0002.csv", "c_4820.p0003.csv", "c_4821.csv", "c_4821.p0002.csv"]
        replayed = run(replaying(config), Ports({"cards": plan}))["rows"]
        assert replayed.equals(live) and replayed.schema == live.schema

    def test_a_changed_file_is_refused_naming_it(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        config = paged(api_server, folder)
        run(config)
        (folder / "page-0002.json").write_bytes(PAGE_2.replace(b"100.1", b"900.1"))
        message = refused(replaying(config))
        assert "'page-0002.json'" in message and "has changed since it was landed" in message

    def test_a_missing_file_is_refused_naming_it(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        config = paged(api_server, folder)
        run(config)
        (folder / "page-0003.json").unlink()
        assert "holds no 'page-0003.json'" in refused(replaying(config))

    def test_a_folder_with_no_manifest_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "landed").mkdir()
        message = refused({"url": "https://example.com/x", "replay_from": str(tmp_path / "landed")})
        assert "holds no manifest.json" in message

    @pytest.mark.parametrize(
        ("change", "said"),
        [
            ({"method": "post"}, "landed with method 'get'"),
            ({"records_at": "items"}, "landed with records_at 'data'"),
            ({"format": "csv", "records_at": None, "column_types": None}, "landed with format 'json'"),
            ({"method": "post", "body": "{}"}, "landed with method 'get'"),
        ],
    )
    def test_other_settings_are_refused(self, api_server: Any, tmp_path: Path, change: dict[str, Any], said: str) -> None:
        folder = tmp_path / "landed"
        config = paged(api_server, folder)
        run(config)
        changed = {**replaying(config), **change}
        if changed.get("method") == "post":
            changed["paging"] = {"page_param": "page"}
        assert said in refused(changed)

    def test_another_body_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        config = paged(api_server, folder, method="post", body='{"period": "2026-01"}')
        run(config)
        message = refused({**replaying(config), "body": '{"period": "2026-02"}'})
        assert "another body" in message
        assert run(replaying(config))["rows"].height == 3

    def test_another_plan_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        api_server.answer("/x?w=a", [{"n": 1}])
        api_server.answer("/x?w=b", [{"n": 2}])
        plan = pl.DataFrame({"week": ["a", "b"]})
        folder = tmp_path / "landed"
        config = {
            "url": api_server.url("/x"),
            "requests_from": {"port": "weeks", "name_column": "week", "params": [{"name": "w", "column": "week"}]},
            "request_column": "week",
            "land_to": str(folder),
        }
        run(config, Ports({"weeks": plan}))
        replay = replaying(config)
        assert "answers to 2 request(s), and this step makes 1" in refused(replay, Ports({"weeks": plan.head(1)}))
        assert "request 2 was landed as 'b'" in refused(replay, Ports({"weeks": pl.DataFrame({"week": ["a", "c"]})}))
        assert run(replay, Ports({"weeks": plan}))["rows"]["week"].to_list() == ["a", "b"]

    def test_a_manifest_whose_rows_disagree_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        config = paged(api_server, folder)
        run(config)
        entries = manifest(folder)
        entries["page-0001.json"]["rows"] = 5
        (folder / "manifest.json").write_bytes(json.dumps(entries).encode())
        assert "its manifest says it gave 5" in refused(replaying(config))

    def test_a_manifest_naming_a_file_elsewhere_is_refused(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        config = paged(api_server, folder)
        run(config)
        entries = manifest(folder)
        entries["../page-0001.json"] = entries.pop("page-0001.json")
        (folder / "manifest.json").write_bytes(json.dumps(entries).encode())
        assert "not a plain file name" in refused(replaying(config))

    def test_max_rows_holds_in_a_replay(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        config = paged(api_server, folder)
        run(config)
        assert "reaching max_rows (3)" in refused({**replaying(config), "max_rows": 3})
        assert run({**replaying(config), "max_rows": 4})["rows"].height == 3


def _no_connection(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("a replay opened a connection")


def test_an_odata_next_link_already_read_is_refused(api_server: Any) -> None:
    api_server.answer("/x", {"value": [{"id": 1}], "@odata.nextLink": api_server.url("/x")})
    message = refused({"url": api_server.url("/x"), "records_at": "value", "paging": {"next_link": "@odata.nextLink"}})
    assert "names a next page already read" in message


class TestS3:
    @pytest.fixture
    def bucket(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
        boto3 = pytest.importorskip("boto3", reason="the S3 tests need the dev extra: boto3 and moto")
        moto = pytest.importorskip("moto", reason="the S3 tests need the dev extra: boto3 and moto")
        for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        (tmp_path / "aws_config").write_bytes(b"[default]\nregion = us-east-1\n")
        monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws_config"))
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws_credentials"))
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        with moto.mock_aws():
            client = boto3.client("s3", region_name="us-east-1")
            client.create_bucket(Bucket="example-bucket")
            yield client

    def test_land_and_replay_in_s3(self, api_server: Any, bucket: Any) -> None:
        config = paged(api_server, Path("unused"), land_to="s3://example-bucket/landed/2026-01")
        live = run(config)["rows"]
        keys = sorted(item["Key"] for item in bucket.list_objects_v2(Bucket="example-bucket")["Contents"])
        assert keys == [f"landed/2026-01/{name}" for name in ("landing.json", "manifest.json", "page-0001.json", "page-0002.json", "page-0003.json")]
        assert bucket.get_object(Bucket="example-bucket", Key="landed/2026-01/page-0001.json")["Body"].read() == PAGE_1
        assert "already holds a manifest.json" in refused(config)
        assert run(replaying(config))["rows"].equals(live)

    def test_a_replay_folder_in_s3_with_no_manifest_is_refused(self, bucket: Any) -> None:
        message = refused({"url": "https://example.com/x", "replay_from": "s3://example-bucket/empty"})
        assert "holds no manifest.json" in message


class TestAnotherStepsFile:
    """A file another step landed in the folder is never written over by get_api."""

    def test_a_name_land_files_used_is_refused_and_another_name_lands(self, api_server: Any, tmp_path: Path) -> None:
        from dantron_etl.tools.land_files import LandFiles

        folder = tmp_path / "landed"
        source = tmp_path / "tracker.json"
        source.write_bytes(b'{"issue": 27}')
        files = pl.DataFrame({"path": [str(source)], "name": ["invoices.json"]})
        run_tool(LandFiles(), Ports({"files": files}), {"folder": str(folder), "manifest": "files.json"})
        before = (folder / "invoices.json").read_bytes()
        for overwrite in (False, True):
            with pytest.raises(ConfigError, match="already there"):
                run({**paged(api_server, folder, land_name="invoices.json"), "overwrite": overwrite})
            assert (folder / "invoices.json").read_bytes() == before
        run(paged(api_server, folder, land_name="answers.json"))
        assert (folder / "answers.json").exists() and (folder / "invoices.json").read_bytes() == before

    def test_its_own_file_is_replaced_with_overwrite(self, api_server: Any, tmp_path: Path) -> None:
        folder = tmp_path / "landed"
        run(paged(api_server, folder, land_name="invoices.json"))
        run({**paged(api_server, folder, land_name="invoices.json"), "overwrite": True})
        assert "invoices.json" in manifest(folder)

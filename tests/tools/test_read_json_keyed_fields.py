"""Manifests that stack: read_json's 'fields' with 'key_column', and get_api manifests whose entries share keys.

The rules pinned here, each with its mirror:

- read_json takes 'fields' with 'key_column': the key column first, as text, then only the keys
  named, from each inner object, in the order of 'fields'. Keys not named are not read, so one
  that clashes with the key column is not refused (it is without 'fields'). A field an inner object
  lacks is refused, naming the record and its keys; with missing_columns: fill_blank it is null.
  A field no record of any file has is refused unless missing_everywhere: fill_blank. 'fields'
  naming the key_column is refused at load; a column_types entry for the key column is refused, as
  the key is always text. An empty object under allow_empty gives the key column and the fields.
- get_api's manifest gives every entry the same keys, null where one does not apply. Under
  on_error: record every entry has 'error' (null on a page that came back), whether or not a request
  failed; a failed request's entry carries the setting-dependent keys, such as 'total', as null. The
  mirror: under on_error: stop no entry has 'error'. A failed entry never loses its error, whatever
  the caller says.
- Three nights' manifests from one step, one night with a failed request, stack with read_json's
  paths_matching and key_column into one table, file_column naming the night.
- Manifests in the shape 0.27 wrote (a failed entry with 'error' and the pages without it) are
  refused when stacked by key_column alone, naming the differing columns, and read as one table
  with 'fields' and missing_columns: fill_blank. replay_from still replays a landing in that shape,
  giving the same rows and failures as the run that landed it.
"""

import json
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from dantron_etl import get_tool
from dantron_etl.authoring import ConfigError, DataError, Ports, run_tool
from dantron_etl.tools import _http
from dantron_etl.tools._api_landing import Answer, Failure, land
from dantron_etl.tools.get_api import GetApi

ACCOUNTS = pl.DataFrame({"account": ["4000", "1000", "2000"]})
MANIFEST_FIELDS = ["request", "status", "bytes", "rows", "page", "error"]


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_http, "sleep", lambda seconds: None)


def _read(folder: Path, content: Any, **config: Any) -> pl.DataFrame:
    path = folder / "in.json"
    path.write_bytes(json.dumps(content).encode())
    return run_tool(get_tool("read_json"), Ports({}), {"path": str(path), "key_column": "file", **config})["rows"]


def _refused(folder: Path, content: Any, **config: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        _read(folder, content, **config)
    return str(caught.value)


class TestFieldsWithKeyColumn:
    def test_the_key_comes_first_then_only_the_fields_named_in_their_order(self, tmp_path: Path) -> None:
        content = {"a.csv": {"rows": 3, "note": "x", "sha256": "ab12"}, "b.csv": {"sha256": "cd34", "rows": 5}}

        frame = _read(tmp_path, content, fields=["sha256", "rows"])

        assert frame.columns == ["file", "sha256", "rows"]
        assert frame.rows() == [("a.csv", "ab12", 3), ("b.csv", "cd34", 5)]
        assert frame.schema["file"] == pl.String

    def test_a_key_not_named_is_not_read_so_it_cannot_clash_with_the_key_column(self, tmp_path: Path) -> None:
        content = {"a.csv": {"rows": 3, "file": "other"}}
        assert _read(tmp_path, content, fields=["rows"]).rows() == [("a.csv", 3)]
        assert "key_column 'file' clashes with field 'file'" in _refused(tmp_path, content)

    def test_a_missing_field_is_refused_naming_the_record(self, tmp_path: Path) -> None:
        message = _refused(tmp_path, {"a.csv": {"rows": 3}, "b.csv": {"bytes": 9}}, fields=["rows"])
        assert "found no 'rows' (fields) in record 2" in message and "the record has: bytes" in message

    def test_the_mirror_fill_blank_makes_it_null(self, tmp_path: Path) -> None:
        frame = _read(tmp_path, {"a.csv": {"rows": 3}, "b.csv": {"bytes": 9}}, fields=["rows"], missing_columns="fill_blank")
        assert frame.rows() == [("a.csv", 3), ("b.csv", None)]

    def test_a_field_no_record_has_is_refused_unless_missing_everywhere(self, tmp_path: Path) -> None:
        content = {"a.csv": {"rows": 3}}
        message = _refused(tmp_path, content, fields=["rows", "eror"], missing_columns="fill_blank")
        assert "found no 'eror' (fields) in any record" in message
        frame = _read(
            tmp_path, content, fields=["rows", "eror"], missing_columns="fill_blank", missing_everywhere="fill_blank"
        )
        assert frame.rows() == [("a.csv", 3, None)]

    def test_column_types_types_a_field(self, tmp_path: Path) -> None:
        frame = _read(tmp_path, {"a.csv": {"rows": "3"}}, fields=["rows"], column_types=[{"column": "rows", "type": "Int64"}])
        assert frame.schema == pl.Schema({"file": pl.String, "rows": pl.Int64})

    def test_fields_naming_the_key_column_is_refused(self, tmp_path: Path) -> None:
        message = _refused(tmp_path, {"a.csv": {"rows": 3}}, fields=["file", "rows"])
        assert "config field 'fields' names 'file', which config field 'key_column' also names" in message

    def test_column_types_for_the_key_column_is_refused_as_it_is_always_text(self, tmp_path: Path) -> None:
        message = _refused(
            tmp_path, {"a.csv": {"rows": 3}}, fields=["rows"], column_types=[{"column": "file", "type": "String"}]
        )
        assert "column_types for column(s) file that 'fields' does not name" in message

    def test_an_empty_object_under_allow_empty_gives_the_key_and_the_fields(self, tmp_path: Path) -> None:
        frame = _read(
            tmp_path, {}, fields=["rows"], allow_empty=True, column_types=[{"column": "rows", "type": "Int64"}]
        )
        assert frame.height == 0 and frame.schema == pl.Schema({"file": pl.String, "rows": pl.Int64})


def _answer(server: Any, failing: str | None = None) -> None:
    """Answer each account with one balance, and ``failing`` with HTTP 404."""
    for account in ACCOUNTS["account"]:
        if account == failing:
            server.answer(f"/b?id={account}", {"error": f"no account {account}"}, status=404)
        else:
            server.answer(f"/b?id={account}", {"total": 1, "items": [{"balance": 1234.56}]})


def _land(server: Any, folder: Path, **config: Any) -> Ports:
    settings = {
        "url": server.url("/b"),
        "requests_from": {"port": "accounts", "name_column": "account", "params": [{"name": "id", "column": "account"}]},
        "request_column": "account",
        "records_at": "items",
        "on_error": "record",
        "land_to": str(folder),
        "make_folders": True,
        **config,
    }
    return run_tool(GetApi(), Ports({"accounts": ACCOUNTS}), settings)


def _manifest(folder: Path) -> dict[str, dict[str, Any]]:
    return json.loads((folder / "manifest.json").read_bytes())


def _stacked(root: Path, **config: Any) -> pl.DataFrame:
    settings = {"paths_matching": str(root / "*" / "manifest.json"), "key_column": "file", "file_column": "night", **config}
    return run_tool(get_tool("read_json"), Ports({}), settings)["rows"]


class TestGetApiManifestsShareKeys:
    def test_under_record_every_entry_has_the_same_keys_failed_or_not(self, api_server: Any, tmp_path: Path) -> None:
        _answer(api_server, failing="1000")
        _land(api_server, tmp_path / "failed")
        api_server.routes.clear()
        _answer(api_server)
        _land(api_server, tmp_path / "clean")

        failed, clean = _manifest(tmp_path / "failed"), _manifest(tmp_path / "clean")

        assert list(failed) == ["page-0001.json", "page-0002.json", "failed: 1000"]
        keys = {tuple(entry) for entry in [*failed.values(), *clean.values()]}
        assert len(keys) == 1
        assert next(iter(keys))[-1] == "error"
        assert failed["page-0001.json"]["error"] is None and clean["page-0001.json"]["error"] is None
        assert failed["failed: 1000"]["bytes"] is None and failed["failed: 1000"]["error"].startswith("HTTP 404")

    def test_a_failed_entry_carries_the_keys_a_setting_adds_as_null(self, api_server: Any, tmp_path: Path) -> None:
        _answer(api_server, failing="1000")
        _land(api_server, tmp_path / "landed", total_at="total")

        manifest = _manifest(tmp_path / "landed")

        assert manifest["page-0001.json"]["total"] == 1
        assert "total" in manifest["failed: 1000"] and manifest["failed: 1000"]["total"] is None
        assert len({tuple(entry) for entry in manifest.values()}) == 1

    def test_the_mirror_under_stop_no_entry_has_error(self, api_server: Any, tmp_path: Path) -> None:
        _answer(api_server)
        _land(api_server, tmp_path / "landed", on_error="stop")
        assert all("error" not in entry for entry in _manifest(tmp_path / "landed").values())

    def test_a_failed_entry_never_loses_its_error(self, tmp_path: Path) -> None:
        at = "2026-01-31T00:00:00Z"
        answer = Answer(0, "4000", 1, "GET", "http://127.0.0.1/b?id=...", 200, at, b"[]", 0)
        failure = Failure(1, "1000", "GET", "http://127.0.0.1/b?id=...", 404, at, "HTTP 404 Not Found")

        land("get_api", str(tmp_path / "landed"), [answer], ["page-0001.json"], {}, {}, [failure])

        manifest = _manifest(tmp_path / "landed")
        assert manifest["failed: 1000"]["error"] == "HTTP 404 Not Found"
        assert manifest["page-0001.json"]["error"] is None

    def test_three_nights_one_with_a_failure_stack_into_one_table(self, api_server: Any, tmp_path: Path) -> None:
        for night, failing in (("2026-01-29", None), ("2026-01-30", "1000"), ("2026-01-31", None)):
            api_server.routes.clear()
            _answer(api_server, failing)
            _land(api_server, tmp_path / "landed" / night)

        frame = _stacked(tmp_path / "landed")

        assert frame.height == 3 + 3 + 3
        assert frame.columns[0] == "file" and frame.columns[-2:] == ["error", "night"]
        failed = frame.filter(pl.col("file") == "failed: 1000")
        assert failed["night"].to_list() == ["2026-01-30/manifest.json"]
        assert failed["error"][0].startswith("HTTP 404") and failed["bytes"][0] is None
        assert frame.filter(pl.col("error").is_null()).height == 8


def _old_shape(manifest: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """A manifest as 0.27 wrote it: 'error' only on a failed entry, and no setting's keys there."""
    old: dict[str, dict[str, Any]] = {}
    for name, entry in manifest.items():
        if name.startswith("failed: "):
            old[name] = {key: entry[key] for key in (*list(entry)[:9], "error")}
        else:
            old[name] = {key: value for key, value in entry.items() if key != "error"}
    return old


class TestManifestsWrittenBefore:
    @pytest.fixture
    def nights(self, api_server: Any, tmp_path: Path) -> Path:
        """Three nights' landings rewritten in the 0.27 shape; the second has a failed request."""
        root = tmp_path / "landed"
        for night, failing in (("2026-01-29", None), ("2026-01-30", "1000"), ("2026-01-31", None)):
            api_server.routes.clear()
            _answer(api_server, failing)
            _land(api_server, root / night)
            old = _old_shape(_manifest(root / night))
            (root / night / "manifest.json").write_bytes(json.dumps(old, indent=2).encode())
        return root

    def test_stacked_by_key_column_alone_they_are_refused_naming_the_columns(self, nights: Path) -> None:
        with pytest.raises(DataError) as caught:
            _stacked(nights)
        assert "'error'" in str(caught.value) and "columns differ" in str(caught.value)

    def test_the_mirror_fields_with_fill_blank_reads_them_as_one_table(self, nights: Path) -> None:
        frame = _stacked(nights, fields=MANIFEST_FIELDS, missing_columns="fill_blank")

        assert frame.columns == ["file", *MANIFEST_FIELDS, "night"]
        assert frame.height == 9
        assert frame.filter(pl.col("error").is_not_null())["file"].to_list() == ["failed: 1000"]

    def test_replay_reads_a_landing_in_the_old_shape(self, api_server: Any, tmp_path: Path) -> None:
        _answer(api_server, failing="1000")
        folder = tmp_path / "landed"
        live = _land(api_server, folder, total_at="total")
        (folder / "manifest.json").write_bytes(json.dumps(_old_shape(_manifest(folder))).encode())
        assert "error" not in _manifest(folder)["page-0001.json"]
        assert "total" not in _manifest(folder)["failed: 1000"]
        asked = len(api_server.requests)

        replayed = _land(api_server, folder, total_at="total", land_to=None, make_folders=False, replay_from=str(folder))

        assert replayed["rows"].equals(live["rows"]) and replayed["failures"].equals(live["failures"])
        assert len(api_server.requests) == asked

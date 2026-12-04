"""Tests for get_api's omit_when_blank: a query parameter with a blank value is not sent at all.

Every request goes to a server on this computer. The rules pinned here, each with its mirror:

- params[].omit_when_blank: true leaves the parameter out when its value is empty or only spaces.
  The mirror: a value that is not blank is sent exactly as before; and without the setting, a blank
  value is sent as it is, as before.
- requests_from.params[].omit_when_blank: true leaves the parameter out for each request whose
  value is null, empty or only spaces, and sends it for the others. The mirror: without the
  setting, a null or empty value is refused naming the request, and only spaces is sent, as before.
- It goes per parameter: another parameter in the same request is still sent.
- With land_to, each manifest entry lists the parameters its request left out, as 'params_left_out'
  (an empty list when none was). The mirror: with no parameter set to omit_when_blank, no entry has
  'params_left_out'.
- A replay of such a landing gives the rows the live run gave.
- headers[].omit_when_blank: true leaves a header out when its value is blank, and each manifest entry
  names it in 'headers_left_out'. The mirror: a header that is not blank is sent; without the setting a
  blank header is sent empty, as before, and no entry has 'headers_left_out'.
"""

import json
from typing import Any

import polars as pl
import pytest

from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.tools.get_api import GetApi


def run(server: Any, inputs: Ports | None = None, **config: Any) -> Ports:
    return run_tool(GetApi(), inputs or Ports({}), {"url": server.url("/e"), **config})


def asked(server: Any) -> list[str]:
    return [target for _, target, _, _ in server.requests]


def param(value: str, **extra: Any) -> list[dict[str, Any]]:
    return [{"name": "status", "value": "open"}, {"name": "from_date", "value": value, **extra}]


class TestTheStepsOwnParams:
    @pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
    def test_a_blank_value_is_not_sent(self, api_server: Any, blank: str) -> None:
        api_server.answer("/e?status=open", [{"amount": 1}])
        run(api_server, params=param(blank, omit_when_blank=True))
        assert asked(api_server) == ["/e?status=open"]

    def test_the_mirror_a_value_that_is_not_blank_is_sent_as_before(self, api_server: Any) -> None:
        api_server.answer("/e?status=open&from_date=2026-11-01", [{"amount": 1}])
        run(api_server, params=param("2026-11-01", omit_when_blank=True))
        assert asked(api_server) == ["/e?status=open&from_date=2026-11-01"]

    @pytest.mark.parametrize(("blank", "target"), [("", "/e?status=open&from_date="), ("  ", "/e?status=open&from_date=++")])
    def test_the_mirror_without_it_a_blank_value_is_sent_as_it_is(self, api_server: Any, blank: str, target: str) -> None:
        api_server.answer(target, [{"amount": 1}])
        run(api_server, params=param(blank))
        assert asked(api_server) == [target]

    def test_false_is_the_same_as_left_out(self, api_server: Any) -> None:
        api_server.answer("/e?status=open&from_date=", [{"amount": 1}])
        run(api_server, params=param("", omit_when_blank=False))
        assert asked(api_server) == ["/e?status=open&from_date="]


PLAN = pl.DataFrame({"window": ["full", "since November", "spaces"], "since": [None, "2026-11-01", "  "]})


def planned(**extra: Any) -> dict[str, Any]:
    entry = {"name": "from_date", "column": "since", **extra}
    return {"requests_from": {"port": "plan", "name_column": "window", "params": [entry]}, "request_column": "request"}


class TestThePlansParams:
    def test_each_request_with_a_blank_value_leaves_it_out_and_the_others_send_it(self, api_server: Any) -> None:
        api_server.answer("/e", [{"amount": 1}])
        api_server.answer("/e?from_date=2026-11-01", [{"amount": 2}])

        rows = run(api_server, Ports({"plan": PLAN}), **planned(omit_when_blank=True))["rows"]

        assert asked(api_server) == ["/e", "/e?from_date=2026-11-01", "/e"]
        assert rows["request"].to_list() == ["full", "since November", "spaces"]

    @pytest.mark.parametrize("blank", [None, ""], ids=["null", "empty"])
    def test_the_mirror_without_it_a_null_or_empty_value_is_refused(self, api_server: Any, blank: Any) -> None:
        plan = pl.DataFrame({"window": ["full"], "since": [blank]}, schema={"window": pl.String, "since": pl.String})
        with pytest.raises(ConfigError) as caught:
            run(api_server, Ports({"plan": plan}), **planned())
        assert "request 'full' has no value in column 'since'" in str(caught.value)
        assert "omit_when_blank: true" in str(caught.value)
        assert api_server.requests == []

    def test_the_mirror_without_it_only_spaces_is_sent_as_before(self, api_server: Any) -> None:
        api_server.answer("/e?from_date=++", [{"amount": 1}])
        plan = pl.DataFrame({"window": ["spaces"], "since": ["  "]})
        run(api_server, Ports({"plan": plan}), **planned())
        assert asked(api_server) == ["/e?from_date=++"]

    def test_another_parameter_of_the_same_request_is_still_sent(self, api_server: Any) -> None:
        api_server.answer("/e?account=4000", [{"amount": 1}])
        plan = pl.DataFrame({"window": ["full"], "since": [None], "account": ["4000"]}, schema_overrides={"since": pl.String})
        settings = planned(omit_when_blank=True)
        settings["requests_from"]["params"].append({"name": "account", "column": "account"})
        run(api_server, Ports({"plan": plan}), **settings)
        assert asked(api_server) == ["/e?account=4000"]


class TestTheManifest:
    def test_each_entry_lists_the_parameters_its_request_left_out(self, api_server: Any, tmp_path: Any) -> None:
        api_server.answer("/e?status=open", [{"amount": 1}])
        api_server.answer("/e?status=open&from_date=2026-11-01", [{"amount": 2}])
        folder = tmp_path / "landed"
        params = [{"name": "status", "value": "open"}, {"name": "region", "value": "", "omit_when_blank": True}]
        config = {**planned(omit_when_blank=True), "params": params, "land_to": str(folder)}

        live = run(api_server, Ports({"plan": PLAN}), **config)["rows"]
        manifest = json.loads((folder / "manifest.json").read_bytes())

        assert [entry["params_left_out"] for entry in manifest.values()] == [
            ["region", "from_date"],
            ["region"],
            ["region", "from_date"],
        ]
        replay = {key: value for key, value in config.items() if key != "land_to"}
        replayed = run(api_server, Ports({"plan": PLAN}), **replay, replay_from=str(folder))["rows"]
        assert replayed.equals(live) and len(api_server.requests) == 3

    def test_an_entry_whose_request_left_nothing_out_lists_none(self, api_server: Any, tmp_path: Any) -> None:
        api_server.answer("/e?from_date=2026-11-01", [{"amount": 2}])
        plan = pl.DataFrame({"window": ["since November"], "since": ["2026-11-01"]})
        run(api_server, Ports({"plan": plan}), **planned(omit_when_blank=True), land_to=str(tmp_path / "landed"))
        manifest = json.loads((tmp_path / "landed" / "manifest.json").read_bytes())
        assert [entry["params_left_out"] for entry in manifest.values()] == [[]]

    def test_the_mirror_without_the_setting_no_entry_has_it(self, api_server: Any, tmp_path: Any) -> None:
        api_server.answer("/e?from_date=2026-11-01", [{"amount": 2}])
        plan = pl.DataFrame({"window": ["since November"], "since": ["2026-11-01"]})
        run(api_server, Ports({"plan": plan}), **planned(), land_to=str(tmp_path / "landed"))
        manifest = json.loads((tmp_path / "landed" / "manifest.json").read_bytes())
        assert all("params_left_out" not in entry for entry in manifest.values())


class TestHeaders:
    @staticmethod
    def sent(server: Any) -> dict[str, str]:
        return {name.casefold(): value for name, value in server.requests[-1][2].items()}

    @pytest.mark.parametrize("value", ["", "  "])
    def test_a_blank_header_is_not_sent_and_the_manifest_names_it(self, api_server: Any, tmp_path: Any, value: str) -> None:
        api_server.answer("/e", [{"amount": 1}])
        headers = [{"name": "If-Modified-Since", "value": value, "omit_when_blank": True}, {"name": "Accept-Language", "value": "en"}]
        run(api_server, headers=headers, land_to=str(tmp_path / "landed"))
        assert "if-modified-since" not in self.sent(api_server) and self.sent(api_server)["accept-language"] == "en"
        manifest = json.loads((tmp_path / "landed" / "manifest.json").read_bytes())
        assert [entry["headers_left_out"] for entry in manifest.values()] == [["If-Modified-Since"]]

    def test_mirror_a_header_that_is_not_blank_is_sent_and_named_nowhere(self, api_server: Any, tmp_path: Any) -> None:
        api_server.answer("/e", [{"amount": 1}])
        headers = [{"name": "If-Modified-Since", "value": "2026-11-01T00:00:00", "omit_when_blank": True}]
        run(api_server, headers=headers, land_to=str(tmp_path / "landed"))
        assert self.sent(api_server)["if-modified-since"] == "2026-11-01T00:00:00"
        landed = (tmp_path / "landed" / "manifest.json").read_bytes()
        assert [entry["headers_left_out"] for entry in json.loads(landed).values()] == [[]]
        assert b"2026-11-01T00:00:00" not in landed

    def test_mirror_without_the_setting_a_blank_header_is_sent_empty(self, api_server: Any, tmp_path: Any) -> None:
        api_server.answer("/e", [{"amount": 1}])
        run(api_server, headers=[{"name": "If-Modified-Since", "value": ""}], land_to=str(tmp_path / "landed"))
        assert self.sent(api_server)["if-modified-since"] == ""
        manifest = json.loads((tmp_path / "landed" / "manifest.json").read_bytes())
        assert all("headers_left_out" not in entry for entry in manifest.values())

"""A table tool's 'connection' written as the parts of a Postgres address, built from the environment.

The rules pinned here, each with its mirror:

- The string form (one variable holding the address) behaves as before: read from the variable,
  unchecked at load. The mapping form is checked at load, before any variable is read.
- Each place part (host, port, database) may be written or named by a variable ('_from'), not both;
  the user and the password only ever by a variable. Password and port are optional; host, database
  and user are not. An unknown key is refused, listing the keys it takes. Only a Postgres scheme.
- A written port is a whole number from 1 to 65535; so is one read from a variable, refused by the
  variable's name. A variable not set, or blank, is refused by its name, never its value.
- Each part is quoted when the address is built: a password holding @ / : % reaches the driver whole.
- No credential (user or password) appears anywhere: a refusal, a failed connection (even when the
  driver's own message quotes the address), describe_connection, a saved run's files and record, a
  failed run's record, the digest a real run confirms. Place parts read from a variable are shown,
  as the string form shows them, unless the password is written inside one.
- The chain hand-offs: two steps naming the same parts meet; another database, or the string form,
  does not.
- The same tools work end to end on the test Postgres in the mapping form (read, write, publish).
"""

import os
import sys
import traceback
import types
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import polars as pl
import pytest

from dantron_etl import db, load_pipeline
from dantron_etl.authoring import ConfigError, Ports, run_tool
from dantron_etl.chains.handoffs import touches
from dantron_etl.registry import REGISTRY
from dantron_etl.viewer.project import load_project
from dantron_etl.viewer.runs import execute, writes, writes_digest

# Distinctive stand-ins for a login, checked for absence everywhere. The password holds every
# character an address gives a meaning to.
USER = "Zq9userQx"
PASSWORD = "Zq9pw@/:%?#Qx"
PIECES = ("Zq9pw", "Qx")

PARTS = {"host_from": "PARTS_HOST", "port_from": "PARTS_PORT", "database": "sales", "user_from": "PARTS_USER", "password_from": "PARTS_PASS"}


@pytest.fixture
def login(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARTS_HOST", "db.example.internal")
    monkeypatch.setenv("PARTS_PORT", "5433")
    monkeypatch.setenv("PARTS_USER", USER)
    monkeypatch.setenv("PARTS_PASS", PASSWORD)


def secret_free(text: str) -> None:
    assert USER not in text, text
    for piece in (PASSWORD, *PIECES):
        assert piece not in text, text


def refusal(setting: Any) -> str:
    with pytest.raises(ConfigError) as caught:
        db.check_connection_setting(setting)
    return str(caught.value)


class TestTheShapeIsCheckedAtLoad:
    def test_well_formed_parts_pass_written_or_named_and_with_the_optional_parts_left_out(self) -> None:
        db.check_connection_setting(PARTS)
        db.check_connection_setting({"host": "db.example.internal", "port": 5432, "database_from": "DB_NAME", "user_from": "U"})
        db.check_connection_setting({"host": "h", "database": "d", "user_from": "U", "scheme": "postgres"})

    def test_the_string_form_is_not_checked_here_as_before(self) -> None:
        db.check_connection_setting("not a variable name!")

    def test_an_unknown_key_is_refused_listing_the_keys_it_takes(self) -> None:
        message = refusal({**PARTS, "hots": "x"})
        assert "'hots'" in message
        for key in ("host", "host_from", "port", "port_from", "database", "database_from", "user_from", "password_from", "scheme"):
            assert key in message

    @pytest.mark.parametrize("secret", ["user", "password"])
    def test_a_user_or_password_written_in_the_file_is_refused_without_repeating_it(self, secret: str) -> None:
        message = refusal({**{k: v for k, v in PARTS.items() if not k.startswith(secret)}, secret: PASSWORD if secret == "password" else USER})
        assert f"{secret}_from" in message and "pipeline file" in message
        secret_free(message)

    @pytest.mark.parametrize("part", ["host", "port", "database"])
    def test_a_part_written_and_named_by_a_variable_is_refused(self, part: str) -> None:
        message = refusal({**PARTS, f"{part}_from": "SOME_VAR", part: 5432 if part == "port" else "x"})
        assert f"'{part}'" in message and f"'{part}_from'" in message

    @pytest.mark.parametrize("part", ["host", "database", "user"])
    def test_a_missing_host_database_or_user_is_refused(self, part: str) -> None:
        message = refusal({key: value for key, value in PARTS.items() if not key.startswith(part)})
        assert f"no {part}" in message

    @pytest.mark.parametrize("part", ["port", "password"])
    def test_a_missing_port_or_password_is_fine(self, part: str) -> None:
        db.check_connection_setting({key: value for key, value in PARTS.items() if not key.startswith(part)})

    @pytest.mark.parametrize("named", ["host_from", "user_from", "password_from"])
    def test_a_from_that_is_not_a_variable_name_is_refused_without_repeating_it(self, named: str) -> None:
        message = refusal({**PARTS, named: PASSWORD})
        assert named in message
        secret_free(message)

    @pytest.mark.parametrize("port", [0, 65536, -1, "5432", True, 5432.0])
    def test_a_written_port_must_be_a_whole_number_from_1_to_65535(self, port: Any) -> None:
        settings = {key: value for key, value in PARTS.items() if key != "port_from"}
        assert "1 to 65535" in refusal({**settings, "port": port})

    @pytest.mark.parametrize("port", [1, 65535])
    def test_the_ends_of_the_port_range_pass(self, port: int) -> None:
        db.check_connection_setting({**{key: value for key, value in PARTS.items() if key != "port_from"}, "port": port})

    @pytest.mark.parametrize("scheme", ["sqlite", "file", "mysql"])
    def test_only_a_postgres_scheme_is_taken(self, scheme: str) -> None:
        message = refusal({**PARTS, "scheme": scheme})
        assert "Postgres only" in message and "sqlite:///" in message

    @pytest.mark.parametrize("part", ["host", "database"])
    def test_a_blank_written_part_is_refused(self, part: str) -> None:
        settings = {key: value for key, value in PARTS.items() if not key.startswith(part)}
        assert "blank" in refusal({**settings, part: "  "})

    @pytest.mark.parametrize("tool", ["read_table", "write_table", "publish_tables"])
    def test_every_table_tool_refuses_bad_parts_when_the_pipeline_loads(self, tool: str) -> None:
        config: dict[str, Any] = {"connection": {**PARTS, "password": PASSWORD}}
        inputs: dict[str, str] = {}
        if tool == "read_table":
            config["table"] = "orders"
        elif tool == "write_table":
            config.update(table="orders", mode="replace")
            inputs = {"rows": "source.rows"}
        else:
            config["tables"] = [{"port": "totals", "table": "totals", "mode": "replace"}]
            inputs = {"totals": "source.rows"}
        steps: list[dict[str, Any]] = [{"id": "step", "tool": tool, "config": config, **({"inputs": inputs} if inputs else {})}]
        if inputs:
            steps.insert(0, {"id": "source", "tool": "read_csv", "config": {"path": "in.csv"}})
        with pytest.raises(ConfigError) as caught:
            load_pipeline({"name": "a flow", "steps": steps})
        assert "password_from" in str(caught.value)
        secret_free(str(caught.value))

    def test_the_template_takes_a_name_or_parts_on_every_table_tool(self) -> None:
        for tool in ("read_table", "write_table", "publish_tables"):
            field = REGISTRY.get(tool).config_template()["connection"]
            assert field.type == "string_or_object" and field.required and field.non_empty


class TestTheAddressIsBuilt:
    def test_the_string_form_reads_the_variable_as_before(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PARTS_WHOLE", "sqlite:///somewhere.db")
        assert db.connection_uri("PARTS_WHOLE") == "sqlite:///somewhere.db"

    def test_every_part_is_quoted_and_read_back_whole(self, login: None) -> None:
        uri = db.connection_uri(PARTS)
        parsed = urlparse(uri)
        from urllib.parse import unquote

        assert parsed.scheme == "postgresql"
        assert (unquote(parsed.username or ""), unquote(parsed.password or "")) == (USER, PASSWORD)
        assert (parsed.hostname, parsed.port, parsed.path) == ("db.example.internal", 5433, "/sales")
        where = db._postgres_where(uri)  # read as the driver reads it
        assert (where.host, where.port, where.database) == ("db.example.internal", "5433", "sales")

    def test_written_parts_and_no_port_or_password_make_a_plain_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PARTS_USER", "reader")
        uri = db.connection_uri({"host": "db.example.internal", "database": "sales", "user_from": "PARTS_USER", "scheme": "postgres"})
        assert uri == "postgres://reader@db.example.internal/sales"

    @pytest.mark.parametrize("value", [None, "", "   "])
    @pytest.mark.parametrize("named", ["host_from", "user_from", "password_from", "port_from"])
    def test_a_variable_not_set_or_blank_is_refused_by_its_name(
        self, login: None, monkeypatch: pytest.MonkeyPatch, named: str, value: str | None
    ) -> None:
        if value is None:
            monkeypatch.delenv(PARTS[named])
        else:
            monkeypatch.setenv(PARTS[named], value)
        with pytest.raises(ConfigError) as caught:
            db.connection_uri(PARTS)
        message = str(caught.value)
        assert PARTS[named] in message and ("not set" if value is None else "blank") in message
        secret_free(message)

    @pytest.mark.parametrize("port", ["0", "65536", "54x", "5432.0", "٥٤"])
    def test_a_port_read_from_a_variable_must_be_a_port_and_is_refused_by_the_variable(
        self, login: None, monkeypatch: pytest.MonkeyPatch, port: str
    ) -> None:
        monkeypatch.setenv("PARTS_PORT", port)
        with pytest.raises(ConfigError) as caught:
            db.connection_uri(PARTS)
        assert "PARTS_PORT" in str(caught.value) and port not in str(caught.value)

    def test_a_port_read_from_a_variable_may_have_spaces_around_it(self, login: None, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PARTS_PORT", " 6543 ")
        assert urlparse(db.connection_uri(PARTS)).port == 6543


@pytest.fixture
def leaky_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    """A driver whose own error quotes the whole address, login and all, as some drivers do."""

    def connect(uri: str) -> None:
        raise RuntimeError(f"could not connect with {uri}")

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=connect))


class TestNoCredentialIsShown:
    def test_a_failed_connection_names_the_place_and_not_the_login(self, login: None, leaky_driver: None) -> None:
        with pytest.raises(ConfigError) as caught:
            run_tool(REGISTRY.get("read_table"), Ports({}), {"connection": PARTS, "table": "orders"})
        message = str(caught.value)
        assert "db.example.internal" in message and "'sales'" in message and "RuntimeError" in message
        secret_free(message)
        secret_free("".join(traceback.format_exception(caught.value)))

    def test_describe_names_the_place_and_every_variable_and_no_login(self, login: None) -> None:
        described = db.describe_connection(PARTS)
        assert "'sales'" in described and "db.example.internal" in described and "5433" in described
        for name in ("PARTS_HOST", "PARTS_PORT", "PARTS_USER", "PARTS_PASS"):
            assert name in described
        secret_free(described)

    def test_describe_with_a_variable_not_set_says_so(self, login: None, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("PARTS_HOST")
        described = db.describe_connection(PARTS)
        assert "PARTS_HOST, which is not set" in described
        secret_free(described)

    def test_describe_shows_no_place_when_the_password_is_written_in_one(self, login: None, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PARTS_HOST", f"{PASSWORD}.example")
        described = db.describe_connection(PARTS)
        assert "password is also written" in described
        secret_free(described)

    def test_describe_of_parts_that_cannot_work_does_not_repeat_them(self) -> None:
        described = db.describe_connection({**PARTS, "password": PASSWORD})
        assert "cannot name" in described
        secret_free(described)

    def test_the_digest_changes_with_the_host_variable_as_it_does_for_the_string_form(
        self, login: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        spec = load_pipeline(
            {
                "name": "a flow",
                "steps": [
                    {"id": "read", "tool": "read_csv", "config": {"path": "in.csv"}},
                    {"id": "load", "tool": "write_table", "config": {"connection": PARTS, "table": "t", "mode": "replace"}, "inputs": {"rows": "read.rows"}},
                ],
            }
        )
        first = writes_digest(writes(spec, tmp_path))
        secret_free(repr(writes(spec, tmp_path)))
        monkeypatch.setenv("PARTS_HOST", "db2.example.internal")
        assert writes_digest(writes(spec, tmp_path)) != first

    def test_a_saved_run_and_its_failed_record_hold_no_login(
        self, login: None, leaky_driver: None, tmp_path: Path
    ) -> None:
        pipeline = (
            "name: Parts\n"
            "steps:\n"
            "  - id: read\n"
            "    tool: read_table\n"
            "    config:\n"
            "      table: orders\n"
            "      connection: {host_from: PARTS_HOST, port_from: PARTS_PORT, database: sales,\n"
            "                   user_from: PARTS_USER, password_from: PARTS_PASS}\n"
            "  - id: save\n"
            "    tool: write_table\n"
            "    inputs: {rows: read.rows}\n"
            "    config:\n"
            "      table: copied\n"
            "      mode: replace\n"
            "      connection: {host_from: PARTS_HOST, database: sales, user_from: PARTS_USER, password_from: PARTS_PASS}\n"
        )
        (tmp_path / "pipelines").mkdir()
        (tmp_path / "pipelines" / "parts.yaml").write_text(pipeline, encoding="utf8")
        project = load_project(tmp_path)
        record = execute(project, project.pipelines["parts"], "preview")
        assert record.outcome != "finished" and "could not connect" in (record.message or "")
        assert "db.example.internal" in (record.message or "")
        saved = [path for path in tmp_path.rglob("*") if path.is_file()]
        assert any(path.suffix == ".json" for path in saved)
        for path in saved:
            text = path.read_bytes().decode("utf8", errors="replace")
            secret_free(text)
        secret_free(str(record))


def _parts_target(**parts: Any) -> Any:
    return {"connection": {"user_from": "U", **parts}, "table": "totals"}


class TestHandOffs:
    def _touches(self, write: dict[str, Any], read: dict[str, Any], tmp_path: Path) -> tuple[Any, Any]:
        spec = load_pipeline(
            {
                "name": "a flow",
                "steps": [
                    {"id": "read", "tool": "read_table", "config": read},
                    {"id": "write", "tool": "write_table", "config": {**write, "mode": "replace"}, "inputs": {"rows": "read.rows"}},
                ],
            }
        )
        reads, written, unknown = touches(spec, tmp_path)
        assert unknown == ()
        return reads[0].target, written[0].target

    def test_two_steps_naming_the_same_parts_meet_whatever_the_login_and_port(self, tmp_path: Path) -> None:
        read, written = self._touches(
            _parts_target(host_from="DB_HOST", database="sales", port=5432),
            {"connection": {"host_from": "DB_HOST", "database": "Sales", "user_from": "OTHER", "password_from": "P"}, "table": "totals"},
            tmp_path,
        )
        assert read.matches(written) and written.matches(read)
        assert "DB_HOST" in read.shown and "sales" in read.where.casefold()

    @pytest.mark.parametrize(
        "other",
        [
            pytest.param({"host_from": "DB_HOST", "database": "archive"}, id="another_database"),
            pytest.param({"host": "DB_HOST", "database": "sales"}, id="a_host_written_not_named"),
            pytest.param({"host_from": "OTHER_HOST", "database": "sales"}, id="another_host_variable"),
        ],
    )
    def test_another_database_does_not_meet(self, tmp_path: Path, other: dict[str, Any]) -> None:
        read, written = self._touches(_parts_target(host_from="DB_HOST", database="sales"), _parts_target(**other), tmp_path)
        assert not read.matches(written)

    def test_the_string_form_does_not_meet_the_parts_form(self, tmp_path: Path) -> None:
        read, written = self._touches(_parts_target(host_from="DB_HOST", database="sales"), {"connection": "DB_HOST", "table": "totals"}, tmp_path)
        assert not read.matches(written)

    def test_the_string_form_still_meets_itself(self, tmp_path: Path) -> None:
        read, written = self._touches({"connection": "TARGET_URL", "table": "totals"}, {"connection": "TARGET_URL", "table": "totals"}, tmp_path)
        assert read.matches(written) and read.shown == "table totals (TARGET_URL)"


class TestOnPostgres:
    """The mapping form end to end on the test server. Runs where DANTRON_TEST_POSTGRES names one."""

    @pytest.fixture
    def parts(self, postgres_dsn: str, monkeypatch: pytest.MonkeyPatch, postgres_scratch: Any) -> Any:
        """Parts reaching the test server as a login made for the test, with the distinctive password."""
        address = urlparse(postgres_dsn)
        session = postgres_scratch("db_connection_parts")
        session.execute("drop table if exists db_connection_parts.totals, db_connection_parts.copied")
        session.execute("create table db_connection_parts.totals (region text, amount numeric(12,2))")
        session.execute("insert into db_connection_parts.totals values ('North', 1234.56)")
        session.execute("create table db_connection_parts.copied (region text, amount numeric(12,2))")
        _drop_role(session, USER)
        session.execute(f"create role \"{USER}\" login password '{PASSWORD}'")
        session.execute(f"grant usage on schema db_connection_parts to \"{USER}\"")
        session.execute(f"grant select, insert, delete, truncate on all tables in schema db_connection_parts to \"{USER}\"")
        monkeypatch.setenv("PG_PARTS_HOST", address.hostname or "localhost")
        monkeypatch.setenv("PG_PARTS_USER", USER)
        monkeypatch.setenv("PG_PARTS_PASS", PASSWORD)
        written: dict[str, Any] = {
            "host_from": "PG_PARTS_HOST",
            "database": address.path.lstrip("/"),
            "user_from": "PG_PARTS_USER",
            "password_from": "PG_PARTS_PASS",
        }
        if address.port:
            written["port"] = address.port
        yield written
        _drop_role(session, USER)

    def test_read_write_and_publish_reach_the_server_through_parts(self, parts: dict[str, Any], postgres_scratch: Any) -> None:
        rows = run_tool(REGISTRY.get("read_table"), Ports({}), {"connection": parts, "schema": "db_connection_parts", "table": "totals"})["rows"]
        assert rows["region"].to_list() == ["North"]
        run_tool(
            REGISTRY.get("write_table"),
            Ports({"rows": rows}),
            {"connection": parts, "schema": "db_connection_parts", "table": "copied", "mode": "replace"},
        )
        run_tool(
            REGISTRY.get("publish_tables"),
            Ports({"totals": rows}),
            {"connection": parts, "schema": "db_connection_parts", "tables": [{"port": "totals", "table": "copied", "mode": "append"}]},
        )
        session = postgres_scratch("db_connection_parts")
        assert session.execute("select count(*) from db_connection_parts.copied").fetchone() == (2,)

    def test_a_preview_through_parts_saves_its_rows_and_no_login(
        self, parts: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        connection = ", ".join(f"{key}: {value}" for key, value in parts.items())
        pipeline = (
            "name: Parts\n"
            "steps:\n"
            "  - id: read\n"
            "    tool: read_table\n"
            f"    config: {{schema: db_connection_parts, table: totals, connection: {{{connection}}}}}\n"
            "  - id: save\n"
            "    tool: write_table\n"
            "    inputs: {rows: read.rows}\n"
            f"    config: {{schema: db_connection_parts, table: copied, mode: replace, connection: {{{connection}}}}}\n"
        )
        (tmp_path / "pipelines").mkdir()
        (tmp_path / "pipelines" / "parts.yaml").write_text(pipeline, encoding="utf8")
        project = load_project(tmp_path)
        record = execute(project, project.pipelines["parts"], "preview")
        assert record.outcome == "finished", record.message
        saved = [path for path in tmp_path.rglob("*") if path.is_file() and path.suffix != ".yaml"]
        assert any(path.suffix == ".parquet" for path in saved)
        for path in saved:
            secret_free(path.read_bytes().decode("utf8", errors="replace"))
        secret_free(str(record))

    def test_a_wrong_password_names_the_place_and_not_the_password(
        self, parts: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PG_PARTS_PASS", f"{PIECES[0]}-wrong-{PIECES[1]}")
        with pytest.raises(ConfigError) as caught:
            run_tool(REGISTRY.get("read_table"), Ports({}), {"connection": parts, "schema": "db_connection_parts", "table": "totals"})
        message = str(caught.value)
        assert "could not connect" in message
        secret_free(message)
        secret_free("".join(traceback.format_exception(caught.value)))


def _drop_role(session: Any, role: str) -> None:
    if session.execute("select 1 from pg_roles where rolname = %s", (role,)).fetchone():
        session.execute(f'drop owned by "{role}"')
        session.execute(f'drop role "{role}"')


def test_no_test_here_left_a_variable_behind() -> None:
    assert not any(name.startswith(("PARTS_", "PG_PARTS_")) for name in os.environ)
    assert pl.DataFrame is not None

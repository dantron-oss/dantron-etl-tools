"""What a pipeline needs where a scheduler runs it: the environment variables it reads, and the extras.

The rules pinned here, each with its mirror case:

- Every setting that names an environment variable is listed by its name: a table tool's
  ``connection`` (one name, or the names its parts give), a web tool's ``url_from``, each ``auth``
  member and each ``header_from`` entry's ``env``. A setting that holds a column name, even one
  ending in ``_from`` (``names_from``), is not listed. A pipeline that names none lists nothing.
- A value is never listed, even when the variable is set in the environment.
- An 's3://' address anywhere in a step's settings adds the AWS sign-in variables and the 's3' extra;
  a local path adds neither.
- A connection is Postgres, so it needs the 'postgres' extra, when it is written as parts, or names a
  variable that is not set here or holds a Postgres address. A variable holding a SQLite address
  needs nothing.
- Every tool setting whose description says it holds an environment variable is one the helper reads,
  so a new such setting cannot be missed quietly.
"""

from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from dantron_etl import REGISTRY
from dantron_etl.config import ConfigField
from dantron_etl.scheduling import environment_names, extras_needed
from dantron_etl.scheduling.needs import AWS_VARIABLES, CONNECTION, ENV, HEADER_FROM, NAMING_SETTINGS, aws_profiles
from dantron_etl.spec import Pipeline, PortRef, Step


def pipeline(*configs: tuple[str, Mapping[str, Any]]) -> Pipeline:
    """A pipeline built in code: one step per (tool, settings). Never run; only read."""
    steps = tuple(Step(id=f"s{at}", tool=tool, config=config, inputs={}) for at, (tool, config) in enumerate(configs))
    return Pipeline(name="p", steps=steps)


class TestNames:
    def test_a_connection_naming_one_variable_is_listed(self) -> None:
        assert environment_names(pipeline(("read_table", {"connection": "SOURCE_DB", "table": "ledger"}))) == ("SOURCE_DB",)

    def test_a_connection_written_as_parts_lists_each_variable_it_names(self) -> None:
        parts = {"host_from": "DB_HOST", "port": 5432, "database": "sales", "user_from": "DB_USER", "password_from": "DB_PASS"}
        assert environment_names(pipeline(("write_table", {"connection": parts, "table": "t"}))) == (
            "DB_HOST", "DB_PASS", "DB_USER",
        )

    def test_a_web_tools_address_credentials_and_headers_are_listed(self) -> None:
        config = {
            "url_from": "RATES_API_URL",
            "auth": {"kind": "oauth2_client_credentials", "token_url": "https://example.com/token",
                     "client_id_from": "API_ID", "client_secret_from": "API_SECRET"},
            "header_from": [{"name": "X-Key", "env": "API_KEY"}],
        }
        assert environment_names(pipeline(("get_api", config))) == ("API_ID", "API_KEY", "API_SECRET", "RATES_API_URL")

    def test_a_setting_holding_a_column_name_is_not_listed(self) -> None:
        """The mirror: names_from and sum_from end in _from but name columns, not variables."""
        config = {"names_from": "region", "values_from": "amount", "path": "out/a.csv"}
        assert environment_names(pipeline(("cross_tab", config), ("write_csv", {"path": "out/b.csv"}))) == ()

    def test_names_are_listed_once_across_steps_sorted(self) -> None:
        found = environment_names(pipeline(
            ("read_table", {"connection": "B_DB"}), ("write_table", {"connection": "A_DB"}), ("read_table", {"connection": "B_DB"}),
        ))
        assert found == ("A_DB", "B_DB")

    def test_a_value_set_in_the_environment_is_never_listed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SOURCE_DB", "postgresql://user:hunter2@db.example.internal/sales")
        found = environment_names(pipeline(("read_table", {"connection": "SOURCE_DB"})))
        assert found == ("SOURCE_DB",)
        assert not any("hunter2" in one for one in found)


class TestStorageAndExtras:
    def test_an_s3_address_adds_the_aws_variables_and_the_s3_extra(self) -> None:
        spec = pipeline(("read_csv", {"path": "s3://bucket/in/ledger.csv", "aws_profile": "reports"}))
        assert set(AWS_VARIABLES) <= set(environment_names(spec))
        assert extras_needed(spec, {}) == ("s3",)
        assert aws_profiles(spec) == ("reports",)

    def test_an_s3_address_inside_a_list_counts_too(self) -> None:
        spec = pipeline(("write_excel", {"sheets": [{"sheet": "a", "port": "a"}], "path": "S3://bucket/out.xlsx"}))
        assert extras_needed(spec, {}) == ("s3",)

    def test_a_local_path_needs_no_aws_and_no_extra(self) -> None:
        spec = pipeline(("read_csv", {"path": "inbox/ledger.csv"}))
        assert environment_names(spec) == ()
        assert extras_needed(spec, {}) == ()
        assert aws_profiles(spec) == ()

    @pytest.mark.parametrize(
        ("held", "extras"),
        [
            (None, ("postgres",)),
            ("postgresql://db.example.internal/sales", ("postgres",)),
            ("sqlite:///data/ledger.db", ()),
            ("file:data/ledger.db?mode=ro", ()),
        ],
    )
    def test_a_named_connection_needs_postgres_unless_it_holds_a_sqlite_address(
        self, held: str | None, extras: tuple[str, ...]
    ) -> None:
        environ = {} if held is None else {"SOURCE_DB": held}
        assert extras_needed(pipeline(("read_table", {"connection": "SOURCE_DB"})), environ) == extras

    def test_a_connection_written_as_parts_needs_postgres(self) -> None:
        parts = {"host": "db.example.internal", "database": "sales", "user_from": "DB_USER"}
        assert extras_needed(pipeline(("read_table", {"connection": parts})), {}) == ("postgres",)


def _fields(template: Mapping[str, ConfigField], prefix: str = "") -> Iterator[tuple[str, str, ConfigField]]:
    """Every (path, last name, field) of a template, nested fields included."""
    for name, spec in template.items():
        path = f"{prefix}{name}"
        yield path, name, spec
        if spec.items is not None and spec.items.fields:
            yield from _fields(spec.items.fields, f"{path}[].")
        if spec.fields:
            yield from _fields(spec.fields, f"{path}.")


#: Settings whose description mentions an environment variable but that hold no variable's name.
_NOT_A_NAME = {
    "aws_profile",  # an AWS profile's name; AWS_PROFILE is only mentioned as the fallback
    "header_from",  # a list; each entry's 'env' holds the name
    "auth",  # a group; its members hold the names
}


def test_every_setting_said_to_hold_a_variable_is_read() -> None:
    """A tool setting described as naming an environment variable must be one the helper lists."""
    read = NAMING_SETTINGS | {CONNECTION, ENV}
    missed = [
        f"{tool.name}: {path}"
        for tool in (REGISTRY.get(name) for name in REGISTRY.names())
        for path, last, spec in _fields(tool.config_template())
        if "environment variable" in spec.description.lower() and last not in read and last not in _NOT_A_NAME
    ]
    assert not missed, f"settings that name an environment variable, which environment_names does not read: {missed}"
    assert HEADER_FROM in _NOT_A_NAME


def test_the_registry_walk_finds_the_settings_it_reads() -> None:
    """Guard against the walk above finding nothing: the known settings are there."""
    found = {
        last
        for tool in (REGISTRY.get(name) for name in REGISTRY.names())
        for _, last, spec in _fields(tool.config_template())
        if "environment variable" in spec.description.lower()
    }
    assert {"connection", "url_from", "token_from", "env"} <= found


def test_the_helper_reads_loaded_pipelines(tmp_path: Path) -> None:
    """environment_names reads a pipeline as the loader gives it, with ${rules.*} filled in."""
    from dantron_etl import read_pipeline

    path = tmp_path / "p.yaml"
    path.write_bytes(
        b"name: p\nsteps:\n"
        b"  - {id: read, tool: read_table, config: {connection: '${rules.db}', table: ledger}}\n"
        b"  - {id: write, tool: write_csv, config: {path: out.csv}, inputs: {rows: read.rows}}\n"
    )
    spec = read_pipeline(path, rules={"db": "LEDGER_DB"})
    assert environment_names(spec) == ("LEDGER_DB",)
    assert PortRef("read", "rows") in spec.step("write").inputs.values()

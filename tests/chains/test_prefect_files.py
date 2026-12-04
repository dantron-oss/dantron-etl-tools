"""`prefect <name>` writes a Prefect flow and its deployment, as text, into the project folder.

The rules pinned here, each with its mirror case:

- A chain gets ``<chain>_flow.py`` with entrypoint ``run_chain``; a pipeline gets ``<pipeline>_flow.py``
  with ``run_flow``. Both compile. A chain's flow has one keyword per chain parameter with the chain
  file's default, plus ``as_of`` unless the chain has an ``as_of`` parameter of its own. A parameter
  name that is not a Python name gets one made from it, and the flow maps it back.
- A chain with values taken from a pipeline gets the step that takes them; one without does not.
- ``prefect.yaml`` reads back as YAML, names the pool, the pool's type and the entrypoint. Pools that
  run an image build and push one and run it; the others build nothing. A managed pool installs the
  package with pip_packages and clones the code from git, a placeholder when no repository is given;
  a process pool runs in the project folder unless a repository is given.
- Every environment variable the pipelines read is listed by name, its value coming from a Prefect
  Secret block. No value is ever written, even when the variable is set while the files are written.
- The package to install names this version and the extras the pipelines need.
- Refused before anything is written: an unknown name (naming the chains and pipelines there are), an
  unknown pool, a repository address holding a password, a chain that cannot run, and a file already
  there, unless --overwrite, which replaces both.
- The command prints the files and the next commands; a refusal exits with 1; a pool argparse does not
  know exits with 2. Its list of pools is the library's.
"""

import ast
import os
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from dantron_etl import __version__
from dantron_etl.cli import PREFECT_POOLS, main
from dantron_etl.scheduling import POOLS, write_prefect
from dantron_etl.scheduling.prefect_files import PLACEHOLDER, _annotation, _literal, _python_names
from dantron_etl.viewer.project import ProjectError

SECRET = "hunter2-not-for-files"


def closing(chain_project: Any, *, settings: str = "") -> Any:
    """load copies inbox/ledger.csv to stage/; report reads it with a database step and writes reports/out_<period>.csv."""
    chain_project.source("inbox/ledger.csv", rows=3)
    chain_project.copy("load", ["inbox/ledger.csv"], "stage/ledger.csv")
    chain_project.copy(
        "report", ["stage/ledger.csv"], "reports/out_${rules.period}.csv",
        more_steps=[{"id": "publish", "tool": "write_table", "config": {"connection": "TARGET_DB", "table": "ledger",
                                                                         "mode": "replace"},
                     "inputs": {"rows": "read_0.rows"}}],
    )
    chain_project.chain(
        "close",
        "title: Close\nparameters:\n  period: '2026-11'\nmax_parallel: 3\n"
        "pipelines:\n  - name: load\n  - name: report\n    after: [load]\n",
    )
    if settings:
        chain_project.settings(settings)
    return chain_project


def written(chain_project: Any, name: str = "close", **options: Any) -> tuple[dict[str, Any], str, str]:
    files = write_prefect(chain_project.root, name, **options)
    deployment = (chain_project.root / "prefect.yaml").read_text(encoding="utf8")
    flow = (chain_project.root / f"{name}_flow.py").read_text(encoding="utf8")
    assert [path.name for path in files.written] == [f"{name}_flow.py", "prefect.yaml"]
    return yaml.safe_load(deployment), deployment, flow


class TestTheFlow:
    def test_a_chains_flow_compiles_and_takes_each_parameter(self, chain_project: Any) -> None:
        _, _, flow = written(closing(chain_project))
        tree = ast.parse(flow)
        runner = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_chain")
        assert [argument.arg for argument in runner.args.args] == ["period", "as_of"]
        assert 'def run_chain(period: str = "2026-11", as_of: date | None = None)' in flow
        assert 'parameters: dict[str, Any] = {"period": period}' in flow
        assert "ThreadPoolTaskRunner(max_workers=3)" in flow
        assert 'CHAIN = "close"' in flow and "from dantron_etl.chains import load_chain\n" in flow
        assert "take_value" not in flow
        assert "wait_for=[started[before] for before in plan.after(name)]" in flow

    def test_a_pipelines_flow_compiles_and_runs_the_one_pipeline(self, chain_project: Any) -> None:
        parsed, _, flow = written(closing(chain_project), "load")
        ast.parse(flow)
        assert 'PIPELINE = "load"' in flow and "def run_flow(as_of: date | None = None)" in flow
        assert parsed["deployments"][0]["entrypoint"] == "load_flow.py:run_flow"
        assert "chain=" not in flow

    def test_a_chain_taking_a_value_gets_the_step_that_takes_it(self, chain_project: Any) -> None:
        chain_project.source("inbox/dates.csv")
        chain_project.copy("find_as_at", ["inbox/dates.csv"], "out/as_at.csv")
        chain_project.source("inbox/ledger.csv")
        chain_project.copy("report", ["inbox/ledger.csv"], "reports/report_${rules.as_at}.csv")
        chain_project.chain(
            "c",
            "from_pipelines:\n  as_at:\n    pipeline: find_as_at\n    file: out/as_at.csv\n    column: id\n    example: 7\n"
            "pipelines:\n  - name: find_as_at\n  - name: report\n    after: [find_as_at]\n",
        )
        _, _, flow = written(chain_project, "c")
        ast.parse(flow)
        assert "from dantron_etl.chains import load_chain, take_value\n" in flow
        assert "parameters[rule.name] = take_value(ROOT, rule)" in flow
        assert "def run_chain(as_of: date | None = None)" in flow

    def test_odd_parameter_names_get_python_names_and_map_back(self, chain_project: Any) -> None:
        chain_project.source("inbox/ledger.csv")
        chain_project.copy("report", ["inbox/ledger.csv"], "reports/${rules.fiscal-year}_${rules.class}_${rules.as_of}_${rules.2nd}.csv")
        chain_project.chain(
            "odd",
            "parameters:\n  fiscal-year: 2026\n  class: A\n  as_of: 2026-11-30\n  2nd: North\n"
            "pipelines:\n  - name: report\n",
        )
        _, _, flow = written(chain_project, "odd")
        ast.parse(flow)
        assert (
            'def run_chain(fiscal_year: int = 2026, p_class: str = "A", as_of: date = date.fromisoformat("2026-11-30"), '
            'p_2nd: str = "North")'
        ) in flow
        assert '{"fiscal-year": fiscal_year, "class": p_class, "as_of": as_of, "2nd": p_2nd}' in flow

    def test_python_names_never_collide(self) -> None:
        names = _python_names(["a-b", "a_b", "a b", "parameters", "for"])
        assert len(set(names.values())) == 5
        assert all(name.isidentifier() for name in names.values())
        assert names["for"] == "p_for" and names["parameters"] == "p_parameters"

    def test_a_list_default_is_a_list_of_its_values(self) -> None:
        assert _literal(["North", 2, date(2026, 11, 30)]) == '["North", 2, date.fromisoformat("2026-11-30")]'
        assert _annotation(["North"]) == "list[Any]" and _annotation(True) == "bool" and _annotation(1.5) == "float"


class TestTheDeployment:
    @pytest.mark.parametrize("pool", list(POOLS))
    def test_it_names_the_pool_its_type_and_the_entrypoint(self, chain_project: Any, pool: str) -> None:
        parsed, text, _ = written(closing(chain_project), pool=pool)
        deployment = parsed["deployments"][0]
        assert deployment["name"] == "close"
        assert deployment["entrypoint"] == "close_flow.py:run_chain"
        assert deployment["work_pool"]["name"] == f"{pool}-pool"
        assert f"prefect work-pool create {pool}-pool --type {POOLS[pool].type}\n" in text
        variables = deployment["work_pool"]["job_variables"]
        if POOLS[pool].image:
            assert parsed["build"][0]["prefect_docker.deployments.steps.build_docker_image"]["id"] == "build_image"
            assert "prefect_docker.deployments.steps.push_docker_image" in parsed["push"][0]
            assert variables["image"] == "{{ build_image.image }}"
            assert variables["env"]["EXTRA_PIP_PACKAGES"].startswith("dantron-etl-tools")
        else:
            assert parsed["build"] is None and parsed["push"] is None and "image" not in variables
            assert "EXTRA_PIP_PACKAGES" not in variables["env"]
        assert ("pip_packages" in variables) == (pool == "managed")
        assert ("prefect worker start" in text) == POOLS[pool].worker

    def test_each_variable_comes_from_a_secret_block_and_no_value_is_written(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TARGET_DB", f"postgresql://user:{SECRET}@db.example.internal/ledger")
        parsed, text, flow = written(closing(chain_project), pool="managed")
        assert parsed["deployments"][0]["work_pool"]["job_variables"]["env"] == {
            "TARGET_DB": "{{ prefect.blocks.secret.target-db }}"
        }
        assert SECRET not in text and SECRET not in flow
        assert "db.example.internal" not in text

    def test_the_package_names_this_version_and_the_extras_needed(self, chain_project: Any) -> None:
        parsed, _, _ = written(closing(chain_project), pool="managed")
        assert parsed["deployments"][0]["work_pool"]["job_variables"]["pip_packages"] == [
            f"dantron-etl-tools[postgres]=={__version__}"
        ]

    def test_a_pipeline_needing_nothing_installs_the_package_alone(self, chain_project: Any) -> None:
        parsed, _, _ = written(closing(chain_project), "load", pool="managed")
        job = parsed["deployments"][0]["work_pool"]["job_variables"]
        assert job["pip_packages"] == [f"dantron-etl-tools=={__version__}"] and job["env"] == {}

    def test_a_managed_pool_clones_a_placeholder_until_a_repository_is_given(self, chain_project: Any) -> None:
        parsed, text, _ = written(closing(chain_project), pool="managed")
        clone = parsed["pull"][0]["prefect.deployments.steps.git_clone"]
        assert clone["repository"].startswith(PLACEHOLDER)
        parsed, _, _ = written(chain_project, pool="managed", repository="https://example.com/team/reports.git", overwrite=True)
        assert parsed["pull"][0]["prefect.deployments.steps.git_clone"]["repository"] == "https://example.com/team/reports.git"

    def test_a_process_pool_runs_in_the_project_folder_unless_a_repository_is_given(self, chain_project: Any) -> None:
        parsed, _, _ = written(closing(chain_project))
        assert parsed["pull"] == [
            {"prefect.deployments.steps.set_working_directory": {"directory": str(chain_project.root.resolve())}}
        ]
        parsed, _, _ = written(chain_project, repository="git@example.com:team/reports.git", overwrite=True)
        assert "prefect.deployments.steps.git_clone" in parsed["pull"][0]

    def test_an_image_runs_in_the_folder_the_image_holds(self, chain_project: Any) -> None:
        parsed, _, _ = written(closing(chain_project), pool="kubernetes")
        assert parsed["pull"][0]["prefect.deployments.steps.set_working_directory"]["directory"] == (
            f"/opt/prefect/{chain_project.root.name}"
        )

    def test_a_project_below_the_top_of_its_repository_works_in_its_own_folder(self, chain_project: Any) -> None:
        (chain_project.root.parent / ".git").mkdir()
        parsed, _, _ = written(closing(chain_project), pool="managed", repository="https://example.com/r.git")
        assert parsed["pull"][1]["prefect.deployments.steps.set_working_directory"]["directory"] == (
            "{{ clone.directory }}/" + chain_project.root.name
        )

    def test_where_runs_are_kept_is_said_for_each_kind_of_pool(self, chain_project: Any) -> None:
        _, process, _ = written(closing(chain_project))
        assert "runs folder there is fine" in process
        _, docker, _ = written(chain_project, pool="docker", overwrite=True)
        assert "mounted" in docker and "s3://" in docker
        _, ecs, _ = written(chain_project, pool="ecs", overwrite=True)
        assert "s3://bucket/runs on AWS" in ecs and "gs://" in ecs and "az://" in ecs
        assert "This project keeps them in output_files/runs now." in ecs
        assert "dantron-etl view --run" in ecs


class TestRefusals:
    def test_an_unknown_name_names_the_chains_and_pipelines(self, chain_project: Any) -> None:
        closing(chain_project)
        with pytest.raises(ProjectError, match=r"no chain or pipeline 'clos'.*did you mean 'close'.*close, load, report"):
            write_prefect(chain_project.root, "clos")
        assert not (chain_project.root / "prefect.yaml").exists()

    def test_an_unknown_pool_is_refused_naming_the_kinds(self, chain_project: Any) -> None:
        closing(chain_project)
        with pytest.raises(ProjectError, match=r"--pool is 'dockr'.*did you mean 'docker'"):
            write_prefect(chain_project.root, "close", pool="dockr")

    def test_a_repository_holding_a_password_is_refused(self, chain_project: Any) -> None:
        closing(chain_project)
        with pytest.raises(ProjectError, match="password or token") as refused:
            write_prefect(chain_project.root, "close", repository=f"https://user:{SECRET}@example.com/r.git")
        assert SECRET not in str(refused.value)
        assert not (chain_project.root / "close_flow.py").exists()

    def test_a_chain_that_cannot_run_is_refused(self, chain_project: Any) -> None:
        closing(chain_project)
        chain_project.chain("bad", "pipelines:\n  - name: report\n  - name: load\n")
        with pytest.raises(ProjectError, match="Chain 'bad' cannot run as it is"):
            write_prefect(chain_project.root, "bad")
        assert not (chain_project.root / "bad_flow.py").exists()

    @pytest.mark.parametrize("there", ["prefect.yaml", "close_flow.py"])
    def test_a_file_already_there_is_refused_and_nothing_is_written(self, chain_project: Any, there: str) -> None:
        closing(chain_project)
        (chain_project.root / there).write_bytes(b"mine\n")
        with pytest.raises(ProjectError, match=rf"{there} is already in .*--overwrite"):
            write_prefect(chain_project.root, "close")
        assert (chain_project.root / there).read_bytes() == b"mine\n"
        other = {"prefect.yaml", "close_flow.py"} - {there}
        assert not (chain_project.root / other.pop()).exists()

    def test_overwrite_replaces_both(self, chain_project: Any) -> None:
        closing(chain_project)
        for name in ("prefect.yaml", "close_flow.py"):
            (chain_project.root / name).write_bytes(b"mine\n")
        write_prefect(chain_project.root, "close", overwrite=True)
        assert all((chain_project.root / name).read_bytes() != b"mine\n" for name in ("prefect.yaml", "close_flow.py"))


class TestTheCommand:
    def test_it_writes_and_prints_the_next_commands(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        closing(chain_project)
        monkeypatch.chdir(chain_project.root)
        assert main(["prefect", "close", "--pool", "docker"]) == 0
        out = capsys.readouterr().out
        assert "close_flow.py\n" in out and "prefect.yaml\n" in out
        assert "TARGET_DB" in out and f"dantron-etl-tools[postgres]=={__version__}" in out
        assert "prefect deploy --name close" in out and "prefect deployment run 'close/close'" in out

    def test_a_refusal_exits_with_1(
        self, chain_project: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        closing(chain_project)
        monkeypatch.chdir(chain_project.root)
        (chain_project.root / "prefect.yaml").write_bytes(b"mine\n")
        assert main(["prefect", "close"]) == 1
        assert "prefect.yaml is already in" in capsys.readouterr().err
        assert main(["prefect", "close", "--overwrite"]) == 0

    def test_an_unknown_pool_exits_with_2(self, chain_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        closing(chain_project)
        monkeypatch.chdir(chain_project.root)
        with pytest.raises(SystemExit) as stopped:
            main(["prefect", "close", "--pool", "dockr"])
        assert stopped.value.code == 2

    def test_the_commands_pools_are_the_librarys(self) -> None:
        assert PREFECT_POOLS == tuple(POOLS)

    def test_help_names_the_command_without_importing_the_library_parts(self) -> None:
        """--help stays quick: building the parser does not load the scheduling package."""
        code = "import sys; from dantron_etl.cli import _parser; _parser(); print('dantron_etl.scheduling' in sys.modules)"
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
        found = subprocess.run([os.sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
        assert found.stdout.strip() == "False", found.stderr


def test_a_date_default_survives(chain_project: Any) -> None:
    """The mirror of the text default: a date default is written as a date, not as text."""
    chain_project.source("inbox/ledger.csv")
    chain_project.copy("report", ["inbox/ledger.csv"], "reports/${rules.day}.csv")
    chain_project.chain("d", "parameters:\n  day: 2026-11-30\npipelines:\n  - name: report\n")
    _, _, flow = written(chain_project, "d")
    assert 'day: date = date.fromisoformat("2026-11-30")' in flow
    assert date.fromisoformat("2026-11-30")

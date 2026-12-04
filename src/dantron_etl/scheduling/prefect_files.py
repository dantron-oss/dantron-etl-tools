"""Writing a Prefect flow and its deployment for one of a project's chains or pipelines.

``prefect <name>`` writes two text files into the project folder: ``<name>_flow.py``, the flow, and
``prefect.yaml``, the deployment for one kind of Prefect work pool. They are the user's to change. A
file already there is never replaced unless asked. The library never imports Prefect: the flow is
text, from the templates in ``prefect_templates/`` beside this module.

The templates hold ``@@package@@``, ``@@command@@`` and ``@@name@@``, and the chain's flow holds
``@@signature@@``, ``@@parameters@@``, ``@@max_parallel@@``, ``@@chain_imports@@`` and ``@@take_values@@``.
"""

from __future__ import annotations

import json
import keyword
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from importlib import metadata, resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .. import __version__
from ..chains.chain_file import ChainError
from ..chains.plan import ChainPlan, load_chain, open_project
from ..errors import ToolError, name_choices
from ..expr import ExpressionError
from ..loader import AS_OF_RULE
from ..spec import Pipeline
from ..viewer.project import Project, ProjectError, load_entry
from .needs import AZURE_VARIABLES, GOOGLE_VARIABLES, aws_profiles, environment_names, extras_needed

__all__ = ["DEPLOYMENT_FILE", "POOLS", "Pool", "PrefectFiles", "prefect_texts", "write_prefect"]

PACKAGE = __package__.split(".")[0]
COMMAND = PACKAGE.replace("_", "-")
TEMPLATES = "prefect_templates"
DEPLOYMENT_FILE = "prefect.yaml"
FLOW_SUFFIX = "_flow.py"
#: Where Prefect's own Dockerfile puts the folder it is built from: /opt/prefect/<the folder's name>.
IMAGE_FOLDER = "/opt/prefect"
PLACEHOLDER = "CHANGE-ME"


@dataclass(frozen=True)
class Pool:
    """One kind of Prefect work pool: its type, whether it runs an image, and where its runs should be kept."""

    name: str
    #: What ``prefect work-pool create --type`` takes.
    type: str
    #: Whether each flow run starts from a container image this deployment builds and pushes.
    image: bool
    #: Whether a worker of your own must be running for the pool, rather than Prefect or the cloud starting runs.
    worker: bool
    #: Where the saved runs should be kept, in a sentence or two.
    runs: str


_CLOUD_RUNS = (
    "A machine that runs one flow and is then gone keeps nothing. Keep runs in cloud storage: set runs_folder in "
    "etl-project.yaml to an address such as s3://bucket/runs on AWS, gs://bucket/runs on Google Cloud or "
    "az://container/runs on Azure."
)
_CONTAINER_RUNS = (
    "A container's own folders are gone when it ends. Keep runs on a volume mounted into every container (set "
    "runs_folder in etl-project.yaml to a folder on it), or in cloud storage: s3://bucket/runs, gs://bucket/runs "
    "or az://container/runs."
)

#: Every kind of work pool the command writes for, by the name --pool takes.
POOLS: Mapping[str, Pool] = {
    pool.name: pool
    for pool in (
        Pool(
            "process", "process", image=False, worker=True,
            runs="The worker runs each flow on its own machine, so the project's runs folder there is fine.",
        ),
        Pool("docker", "docker", image=True, worker=True, runs=_CONTAINER_RUNS),
        Pool("kubernetes", "kubernetes", image=True, worker=True, runs=_CONTAINER_RUNS),
        Pool("managed", "prefect:managed", image=False, worker=False, runs=_CLOUD_RUNS),
        Pool("ecs", "ecs:push", image=True, worker=False, runs=_CLOUD_RUNS),
        Pool("cloud-run", "cloud-run:push", image=True, worker=False, runs=_CLOUD_RUNS),
        Pool("aci", "azure-container-instance:push", image=True, worker=False, runs=_CLOUD_RUNS),
    )
}


@dataclass(frozen=True)
class PrefectFiles:
    """What :func:`write_prefect` wrote, and what to run next."""

    name: str
    #: 'chain' or 'pipeline'.
    kind: str
    pool: Pool
    written: tuple[Path, ...]
    #: The environment variables the pipelines read, by name: each must be set where the flow runs.
    variables: tuple[str, ...]
    #: The package to install where the flow runs, with the extras the pipelines need.
    requirement: str
    #: The commands to run next, in order.
    next_commands: tuple[str, ...]


def write_prefect(
    where: Project | Path | str,
    name: str,
    *,
    pool: str = "process",
    repository: str | None = None,
    overwrite: bool = False,
) -> PrefectFiles:
    """Write ``<name>_flow.py`` and ``prefect.yaml`` into the project for a chain or a pipeline.

    ``name`` is one of the project's chains or pipelines; a chain is looked for first. ``pool`` is one
    of :data:`POOLS`. ``repository`` is the git address the flow's code is cloned from where it runs.
    Refused with a ProjectError, before anything is written: an unknown name or pool, a chain or
    pipeline that does not load, a repository address holding a password, and a file already there
    unless ``overwrite``.
    """
    project = open_project(where)
    texts, details = prefect_texts(project, name, pool=pool, repository=repository)
    there = [path for path in texts if path.exists() or path.is_symlink()]
    if there and not overwrite:
        listed = ", ".join(path.name for path in there)
        raise ProjectError(
            f"{listed} {'is' if len(there) == 1 else 'are'} already in {project.root}. Nothing was written. Use "
            f"--overwrite to replace {'it' if len(there) == 1 else 'them'}, or move {'it' if len(there) == 1 else 'them'} "
            f"aside first."
        )
    for path, text in texts.items():
        path.write_bytes(text.encode("utf-8"))
    return PrefectFiles(written=tuple(texts), **details)


def prefect_texts(
    project: Project, name: str, *, pool: str = "process", repository: str | None = None
) -> tuple[dict[Path, str], dict[str, Any]]:
    """The two files' texts, by where they go, and what :class:`PrefectFiles` says of them. Writes nothing."""
    if pool not in POOLS:
        raise ProjectError(f"--pool is {pool!r}, which is not a kind of work pool this writes for; {name_choices(pool, POOLS, 'the kinds')}")
    chosen = POOLS[pool]
    _check_repository(repository)
    if name in project.chains:
        plan = _plan(project, name)
        specs = _chain_specs(project, plan)
        flow_text = _chain_flow(plan)
        kind, entry_function = "chain", "run_chain"
    elif name in project.pipelines:
        specs = [_pipeline_spec(project, name)]
        flow_text = _filled(_template("pipeline_flow.txt"), name)
        kind, entry_function = "pipeline", "run_flow"
    else:
        known = [*project.chains, *project.pipelines]
        raise ProjectError(
            f"There is no chain or pipeline {name!r} in the project at {project.root}; "
            f"{name_choices(name, known, 'its chains and pipelines')}."
        )
    # Where the runs are kept counts too: a run saved to storage signs in to it, as a step does.
    store = project.runs_store
    variables = tuple(sorted({one for spec in specs for one in environment_names(spec, store)}))
    extras = tuple(sorted({one for spec in specs for one in extras_needed(spec, runs_store=store)}))
    profiles = {one for spec in specs for one in aws_profiles(spec)}
    if project.runs_storage.get("aws_profile"):
        profiles.add(project.runs_storage["aws_profile"])
    profiles = tuple(sorted(profiles))
    requirement = _requirement(extras)
    flow_file = project.root / f"{name}{FLOW_SUFFIX}"
    deployment = _deployment(
        project, name, kind, chosen, repository, variables, requirement, profiles, f"{flow_file.name}:{entry_function}"
    )
    details = {
        "name": name,
        "kind": kind,
        "pool": chosen,
        "variables": variables,
        "requirement": requirement,
        "next_commands": _next_commands(name, chosen),
    }
    return {flow_file: flow_text, project.root / DEPLOYMENT_FILE: deployment}, details


# ---------------------------------------------------------------------------
# Loading what the flow will run
# ---------------------------------------------------------------------------


def _plan(project: Project, name: str) -> ChainPlan:
    try:
        return load_chain(project, name)
    except ChainError as refusal:
        raise ProjectError(f"Chain '{name}' cannot run as it is, so no flow was written for it: {refusal}") from None


def _load_errors() -> tuple[type[BaseException], ...]:
    """What loading a pipeline refuses with."""
    import yaml

    return (ToolError, ExpressionError, yaml.YAMLError, OSError, ProjectError)


def _chain_specs(project: Project, plan: ChainPlan) -> list[Pipeline]:
    """Each pipeline of the chain, loaded with the chain's values, to read what it needs."""
    specs = []
    for member in plan.order:
        entry = project.pipelines[member]
        try:
            specs.append(
                load_entry(project, entry, plan.members[member].given, plan.as_of or date.today(), plan.run_started)
            )
        except _load_errors() as refusal:
            raise ProjectError(f"Pipeline {member} of chain '{plan.name}' does not load, so no flow was written: {refusal}") from None
    return specs


def _pipeline_spec(project: Project, name: str) -> Pipeline:
    try:
        return load_entry(project, project.pipelines[name], None, date.today())
    except _load_errors() as refusal:
        raise ProjectError(f"Pipeline {name} does not load, so no flow was written for it: {refusal}") from None


# ---------------------------------------------------------------------------
# The flow
# ---------------------------------------------------------------------------


def _template(file: str) -> str:
    return (resources.files(__package__) / TEMPLATES / file).read_text(encoding="utf-8")


def _filled(text: str, name: str, **more: str) -> str:
    for key, value in more.items():
        text = text.replace(f"@@{key}@@", value)
    return text.replace("@@package@@", PACKAGE).replace("@@command@@", COMMAND).replace("@@name@@", name)


_TAKE_VALUES = '''\
        # A value taken from a pipeline's one-row file: wait until that pipeline has finished, read the
        # value, and check the chain again with it, before a pipeline that uses it starts.
        for rule in plan.chain.from_pipelines.values():
            if rule.name in plan.uses(name) and rule.name not in parameters:
                started[rule.pipeline].result()
                parameters[rule.name] = take_value(ROOT, rule)
                plan = load_chain(ROOT, CHAIN, parameters, as_of=as_of, run_started=run_started)
'''


def _chain_flow(plan: ChainPlan) -> str:
    """The chain's flow: one keyword per parameter, with the chain file's default."""
    names = _python_names(plan.chain.parameters)
    arguments = [f"{names[key]}: {_annotation(value)} = {_literal(value)}" for key, value in plan.chain.parameters.items()]
    if AS_OF_RULE not in plan.chain.parameters:
        arguments.append("as_of: date | None = None")
    pairs = ", ".join(f"{json.dumps(key)}: {names[key]}" for key in plan.chain.parameters)
    taking = bool(plan.chain.from_pipelines)
    return _filled(
        _template("chain_flow.txt"),
        plan.name,
        signature=", ".join(arguments),
        parameters="{" + pairs + "}",
        max_parallel=str(plan.max_parallel),
        chain_imports="load_chain, take_value" if taking else "load_chain",
        take_values=_TAKE_VALUES if taking else "",
    )


def _python_names(parameters: Iterable[str]) -> dict[str, str]:
    """A Python name for each parameter: the name itself where it is one, else one made from it.

    The chain's ``as_of`` keeps its name, as the date the flow gives today(). No two parameters share a name.
    """
    taken = {"as_of", "parameters", "run_started", "plan", "day", "started", "name", "rule"}
    found: dict[str, str] = {}
    for key in parameters:
        if key == AS_OF_RULE:
            found[key] = key
            continue
        made = re.sub(r"\W+", "_", key, flags=re.ASCII).strip("_") or "value"
        if made[0].isdigit() or keyword.iskeyword(made) or made in taken:
            made = f"p_{made}"
        candidate, count = made, 2
        while candidate in taken:
            candidate, count = f"{made}_{count}", count + 1
        taken.add(candidate)
        found[key] = candidate
    return found


def _annotation(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, date):
        return "date"
    if isinstance(value, list | tuple):
        return "list[Any]"
    return "str"


def _literal(value: Any) -> str:
    """A parameter's default as Python source."""
    if isinstance(value, datetime):
        return f"datetime.fromisoformat({json.dumps(value.isoformat())})"
    if isinstance(value, date):
        return f"date.fromisoformat({json.dumps(value.isoformat())})"
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_literal(item) for item in value) + "]"
    if isinstance(value, str):
        return json.dumps(value)
    return repr(value)


# ---------------------------------------------------------------------------
# The deployment
# ---------------------------------------------------------------------------


def _requirement(extras: Sequence[str]) -> str:
    """What to install where the flow runs: this package, at this version, with the extras named."""
    try:
        distribution = metadata.packages_distributions().get(PACKAGE, [f"{COMMAND}-tools"])[0]
    except (ValueError, IndexError):
        distribution = f"{COMMAND}-tools"
    return f"{distribution}{'[' + ','.join(extras) + ']' if extras else ''}=={__version__}"


def _block(variable: str) -> str:
    """The Prefect Secret block a variable's value comes from: its name in lowercase, with dashes."""
    return variable.lower().replace("_", "-").strip("-") or "value"


def _check_repository(repository: str | None) -> None:
    if repository is None:
        return
    if not repository.strip() or any(character.isspace() for character in repository):
        raise ProjectError(f"--repository is {repository!r}. Give the git address, such as https://github.com/team/reports.git")
    try:
        password = urlsplit(repository).password
    except ValueError:
        password = None
    if password:
        raise ProjectError(
            "--repository holds a password or token after the user name. prefect.yaml is committed and shared, so a "
            "credential never goes in it. Give the address without it; a private repository's token comes from a "
            "Prefect Secret block (see the comment under git_clone in the file). Nothing was written."
        )


def _quoted(text: str) -> str:
    """A text as a YAML scalar that reads back as the same text."""
    return json.dumps(text)


def _comment(text: str, indent: str = "") -> list[str]:
    """A paragraph as comment lines of up to about 100 characters."""
    lines: list[str] = []
    line = ""
    for word in text.split():
        if line and len(indent) + 2 + len(line) + 1 + len(word) > 100:
            lines.append(f"{indent}# {line}")
            line = word
        else:
            line = f"{line} {word}" if line else word
    if line:
        lines.append(f"{indent}# {line}")
    return lines


def _runs_now(project: Project) -> str:
    folder = str(project.runs_folder)
    try:
        return Path(folder).relative_to(project.root).as_posix()
    except ValueError:
        return folder


def _git_root(folder: Path) -> Path | None:
    for at in (folder, *folder.parents):
        if (at / ".git").exists():
            return at
    return None


def _deployment(
    project: Project,
    name: str,
    kind: str,
    pool: Pool,
    repository: str | None,
    variables: Sequence[str],
    requirement: str,
    profiles: Sequence[str],
    entrypoint: str,
) -> str:
    """prefect.yaml, as text with its comments."""
    pool_name = f"{pool.name}-pool"
    lines = [
        f"# A Prefect deployment for the {kind} {name}, written by `{COMMAND} prefect {name} --pool {pool.name}`.",
        "# It is yours to change.",
        "#",
        f"# Work pool: a '{pool.name}' pool. Make it once, with: prefect work-pool create {pool_name} --type {pool.type}",
    ]
    if pool.worker:
        lines.append(f"# and keep a worker running for it: prefect worker start --pool {pool_name}")
    lines += ["#", "# Where runs are kept:"]
    lines += _comment(pool.runs)
    lines += _comment(f"This project keeps them in {_runs_now(project)} now.")
    lines += _comment(
        f"Open a run in the viewer with `{COMMAND} view --run <its folder or address>`: the artifact each "
        f"task posts in Prefect gives the exact line."
    )
    lines += ["#", "# Credentials:"]
    lines += _comment(
        "Never write a value in this file: it is committed and shared. Each environment variable below takes "
        "its value from a Prefect Secret block, named after it in lowercase with dashes (DB_URL comes from "
        "the block db-url). Make each block once, in the Prefect UI (Blocks, Secret), or from Python: "
        "Secret(value=...).save(\"db-url\"). Prefect sets the variables when a flow run starts."
    )
    if not variables:
        lines += _comment("The pipelines read no environment variable now.")
    if profiles:
        lines += _comment(
            f"Steps name the AWS profile {', '.join(profiles)}. A profile is read from the AWS files on the machine "
            f"that runs the flow; on a machine without them, leave aws_profile out and use the AWS_ variables or a "
            f"role instead."
        )
    if any(one.startswith("AWS_") for one in variables) and pool.image:
        lines += _comment(
            "On AWS, a role given to the task or the machine is better than keys: then delete the AWS_ lines."
        )
    if any(one in GOOGLE_VARIABLES for one in variables):
        lines += _comment(
            f"{GOOGLE_VARIABLES[0]} names a key file, which must be on the machine that runs the flow. On Google "
            f"Cloud, the machine's own service account is better: then delete that line."
        )
    if any(one in AZURE_VARIABLES for one in variables):
        lines += _comment(
            f"On Azure, a managed identity is better than {AZURE_VARIABLES[0]}: then replace that line with "
            f"AZURE_STORAGE_ACCOUNT_NAME, the storage account's name."
        )
    lines += ["", f"name: {_quoted(project.root.name)}", ""]
    lines += _build_and_push(name, pool)
    lines += _pull(project, pool, repository)
    lines += [
        "deployments:",
        f"- name: {_quoted(name)}",
        f"  description: {_quoted(f'Runs the {kind} {name} for real and saves each run.')}",
        f"  entrypoint: {_quoted(entrypoint)}",
        "  # Values here replace the defaults of the flow's parameters for every run.",
        "  parameters: {}",
        "  # When it runs, for example every weekday at six in the morning:",
        "  # schedules:",
        "  #   - cron: \"0 6 * * 1-5\"",
        "  #     timezone: \"America/New_York\"",
        "  work_pool:",
        f"    name: {_quoted(pool_name)}",
        "    job_variables:",
    ]
    if pool.image:
        lines.append("      image: \"{{ build_image.image }}\"")
    if pool.name == "managed":
        lines += ["      pip_packages:", f"        - {_quoted(requirement)}"]
    env = [f"        {variable}: {_quoted('{{ prefect.blocks.secret.' + _block(variable) + ' }}')}" for variable in variables]
    if pool.image:
        env.append("        # Installed when each container starts. To build it into the image instead, put the same")
        env.append("        # line in a requirements.txt in this folder and delete this one.")
        env.append(f"        EXTRA_PIP_PACKAGES: {_quoted(requirement)}")
    if env:
        lines += ["      env:", *env]
    else:
        lines.append("      env: {}")
    if pool.name == "process":
        lines += _comment(f"The worker's Python must have this installed: {requirement}", indent="    ")
    return "\n".join(lines) + "\n"


def _build_and_push(name: str, pool: Pool) -> list[str]:
    if not pool.image:
        return ["# No image to build: the flow runs on the worker's own Python.", "build: null", "", "push: null", ""]
    image = re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-") or "flow"
    lines = [
        "# A container image of this folder, built by Prefect's own Dockerfile. Leave the runs folder and any",
        "# data out of it with a .dockerignore file.",
        "build:",
        "- prefect_docker.deployments.steps.build_docker_image:",
        "    id: build_image",
        "    requires: prefect-docker>=0.6.0",
        f"    # {PLACEHOLDER}: your registry and the image's name, such as registry.example.com/team/{image}",
        f"    image_name: {_quoted(f'{PLACEHOLDER}/{image}')}",
        "    tag: latest",
        "    dockerfile: auto",
        "    platform: linux/amd64",
        "",
    ]
    if pool.name == "docker":
        lines.append("# A worker on this same machine can use the image without it being pushed: then set push: null.")
    lines += [
        "push:",
        "- prefect_docker.deployments.steps.push_docker_image:",
        "    requires: prefect-docker>=0.6.0",
        "    image_name: \"{{ build_image.image_name }}\"",
        "    tag: \"{{ build_image.tag }}\"",
        "",
    ]
    return lines


def _pull(project: Project, pool: Pool, repository: str | None) -> list[str]:
    """How a flow run finds the project's files: a clone of the repository, the image, or the folder itself."""
    if repository is not None or pool.name == "managed":
        address = repository if repository is not None else f"{PLACEHOLDER}: the git address of the repository holding this project"
        lines = []
        if repository is None:
            lines.append(f"# {PLACEHOLDER}: a managed pool starts from nothing, so the code comes from git.")
        lines += [
            "pull:",
            "- prefect.deployments.steps.git_clone:",
            "    id: clone",
            f"    repository: {_quoted(address)}",
            "    # A private repository: access_token: \"{{ prefect.blocks.secret.git-token }}\"",
        ]
        root = _git_root(project.root)
        if root is not None and root != project.root:
            below = project.root.relative_to(root).as_posix()
            lines += [
                "- prefect.deployments.steps.set_working_directory:",
                f"    directory: {_quoted('{{ clone.directory }}/' + below)}",
            ]
        return [*lines, ""]
    if pool.image:
        return [
            "pull:",
            "- prefect.deployments.steps.set_working_directory:",
            f"    directory: {_quoted(f'{IMAGE_FOLDER}/{project.root.name}')}",
            "",
        ]
    return [
        "# The worker runs on the machine that holds this folder. On another machine, change the folder, or",
        f"# run `{COMMAND} prefect` again with --repository to clone it.",
        "pull:",
        "- prefect.deployments.steps.set_working_directory:",
        f"    directory: {_quoted(str(project.root))}",
        "",
    ]


def _next_commands(name: str, pool: Pool) -> tuple[str, ...]:
    pool_name = f"{pool.name}-pool"
    commands = [f"prefect work-pool create {pool_name} --type {pool.type}"]
    if pool.worker:
        commands.append(f"prefect worker start --pool {pool_name}")
    commands += [f"prefect deploy --name {name}", f"prefect deployment run '{name}/{name}'"]
    return tuple(commands)

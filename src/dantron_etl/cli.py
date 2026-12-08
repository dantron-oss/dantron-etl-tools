"""The command: one name, and a word after it saying what to do.

``view`` opens the viewer, ``run`` runs a pipeline or a chain, ``check`` loads one without running
it, ``chain suggest`` writes a first chain file, ``prefect`` writes a Prefect flow and deployment,
``new`` writes a starter project, ``init`` adds the viewer's launchers to a repo that already
exists, ``repair-pivots`` mends workbooks whose pivot caches link to another cache's rows, ``manual``
prints the manual an AI agent reads before it builds a pipeline. The rest print the catalog.

This module imports only the standard library at the top, so ``--help`` answers quickly. Each
command imports what it needs when it runs.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__
from .paths import ProjectRootNotFound

if TYPE_CHECKING:  # types only: each command imports what it needs when it runs
    from .chains import ChainPlan, ChainRun
    from .viewer.env_file import EnvFileRead
    from .repair_pivots import Diagnosis
    from .trace import StepEvent
    from .viewer.project import PipelineEntry, Project
    from .viewer.runs import RunRecord

__all__ = ["COMMAND", "browser_opener", "choose_port", "main"]

PACKAGE = __package__.split(".")[0]
COMMAND = PACKAGE.replace("_", "-")
VIEWER_APP = f"{COMMAND} viewer"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8899
SPARE_PORTS = range(8900, 8920)
LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]")
#: The kinds of Prefect work pool ``prefect --pool`` writes for: the names of scheduling.prefect_files.POOLS,
#: written here so ``--help`` need not import it. A test keeps the two the same.
PREFECT_POOLS = ("process", "docker", "kubernetes", "managed", "ecs", "cloud-run", "aci")
ANY_ADDRESS = ("0.0.0.0", "::", "")
#: The manual for agents, beside this module in the package.
MANUAL_FILE = "MANUAL.md"


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command with ``argv`` (the process arguments when None). Returns the exit code."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["migrate"]:
        return _migrate(arguments[1:])
    parser = _parser()
    parsed = parser.parse_args(arguments)
    if parsed.action is None:
        parser.print_help()
        return 2
    return parsed.action(parsed)


# ---------------------------------------------------------------------------
# The parser and each command's help
# ---------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=COMMAND,
        description="Build, check, run and look at data pipelines written as YAML files.",
        epilog=f"Start here:  {COMMAND} new my-project   then   cd my-project   then   {COMMAND} view\n"
        f"Help on one command:  {COMMAND} <command> --help\n"
        f"AI agents: read the manual before you build a pipeline:  {COMMAND} manual",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"{COMMAND} {__version__}")
    parser.set_defaults(action=None)
    commands = parser.add_subparsers(title="commands", metavar="<command>")

    def command(name: str, summary: str, description: str, example: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(
            name,
            help=summary,
            description=f"{summary}\n\n{description}",
            epilog=f"Example:\n  {example}",
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        return sub

    view = command(
        "view",
        "Open the viewer for the project you are in.",
        "Finds the project from the folder you are in, starts the viewer and opens it in your browser.\n"
        "The viewer lists every pipeline. From there you can run a preview and look at every step's rows.\n"
        "It keeps running until you press ctrl-c. If it is already running for this project, it is\n"
        "opened again instead of starting a second one.\n\n"
        "With --run, it opens one saved run, wherever it is kept: its folder, or its address in storage\n"
        "such as s3://bucket/etl-runs/orders/<run id>, as the run reported when it was saved. That needs\n"
        "no project: only a sign-in to the storage, when the run is kept there.",
        f"{COMMAND} view",
    )
    view.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"the port to use (default {DEFAULT_PORT})")
    view.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"the address to listen on (default {DEFAULT_HOST}, this computer only)",
    )
    view.add_argument("--no-browser", action="store_true", help="do not open the browser; just print the address")
    view.add_argument(
        "--run", metavar="FOLDER_OR_ADDRESS", help="open this one saved run: its folder, or its address in storage"
    )
    _env_file_option(view)
    view.set_defaults(action=_view)

    run = command(
        "run",
        "Run a pipeline, or a chain of pipelines.",
        "A pipeline runs as a preview by default: every step runs except the ones that write files or\n"
        "tables, and the steps after them. Nothing is written. The run is saved so the viewer can show it.\n"
        "With --write, it lists everything the run will write and asks you to type the pipeline's\n"
        "name before it goes ahead.\n\n"
        "A chain is checked and its order printed by default; nothing runs. With --write, it lists what\n"
        "every pipeline in it will write, asks you to type the chain's name, and runs them for real,\n"
        "side by side where the order allows. --set, --from and --until are for chains only.\n\n"
        "When a run finishes, the lines its show_message steps show are printed last.",
        f"{COMMAND} run weekly_report --write --set week=2026-W48",
    )
    run.add_argument("pipeline", help="the pipeline's or chain's name, or the path to a pipeline's .yaml file")
    run.add_argument("--write", action="store_true", help="run every step, including the ones that write")
    run.add_argument("--yes", action="store_true", help="with --write, do not ask for the name")
    run.add_argument(
        "--set", action="append", default=[], metavar="NAME=VALUE", help="a chain: change a parameter for this run"
    )
    run.add_argument(
        "--from", dest="start_from", action="append", metavar="PIPELINE",
        help="a chain: run this pipeline and every one after it",
    )
    run.add_argument(
        "--until", action="append", metavar="PIPELINE", help="a chain: run this pipeline and every one before it"
    )
    run.add_argument(
        "--as-of", dest="as_of", type=_a_date, metavar="YYYY-MM-DD",
        help="the date today() gives, to repeat a past run; left out, today in the project's time_zone",
    )
    _env_file_option(run)
    run.set_defaults(action=_run)

    chain = command(
        "chain",
        "Write a first chain file from what your pipelines read and write.",
        "'chain suggest NAME' writes chains/NAME.yaml. Each pipeline is set to run after the pipelines\n"
        "that write a file or table it reads. Name the pipelines to put in it, or leave them out for\n"
        "every pipeline in the project. Check the file before you run it.",
        f"{COMMAND} chain suggest weekly_report load_sources clean_loans loans_by_branch --set week=2026-W47",
    )
    chain_commands = chain.add_subparsers(title="what to do", metavar="suggest")
    suggest = chain_commands.add_parser("suggest", help="write a first chain file")
    suggest.add_argument("name", help="the chain's name: the file is chains/NAME.yaml")
    suggest.add_argument("pipelines", nargs="*", help="the pipelines to put in it (default: all of them)")
    suggest.add_argument(
        "--set", action="append", default=[], metavar="NAME=VALUE",
        help="a parameter of the chain, handed to every pipeline that uses ${rules.NAME}",
    )
    suggest.add_argument("--print", action="store_true", help="print the file instead of writing it")
    _env_file_option(suggest)
    suggest.set_defaults(action=_suggest)
    chain.set_defaults(action=lambda arguments: _refuse(f"Say what to do: {COMMAND} chain suggest NAME"))

    prefect = command(
        "prefect",
        "Write a Prefect flow and deployment for a chain or a pipeline.",
        "Writes NAME_flow.py and prefect.yaml into the project folder. The flow runs the chain, one task\n"
        "per pipeline, or the one pipeline, for real, and each task posts a short report to Prefect with\n"
        "the command that opens its run in the viewer. prefect.yaml deploys it to a work pool of the kind\n"
        "--pool names, and lists, by name only, the environment variables the pipelines read. Both files\n"
        "are yours to change. A file already there is never replaced unless you give --overwrite.\n"
        "The library itself never needs Prefect: install it where the flow runs.",
        f"{COMMAND} prefect weekly_report --pool docker --repository https://github.com/team/reports.git",
    )
    prefect.add_argument("name", help="the chain's or pipeline's name")
    prefect.add_argument(
        "--pool", default="process", choices=PREFECT_POOLS,
        help="the kind of work pool it runs on (default process: a worker on a machine of your own)",
    )
    prefect.add_argument("--repository", metavar="GIT_URL", help="the git address the flow's code is cloned from")
    prefect.add_argument("--overwrite", action="store_true", help="replace NAME_flow.py and prefect.yaml if they are there")
    _env_file_option(prefect)
    prefect.set_defaults(action=_prefect)

    check = command(
        "check",
        "Check a pipeline file without running it.",
        "Loads the file the way a run would and prints every problem found: a misspelt tool, a\n"
        "missing setting, a rule with no value, a step whose rows nothing uses. Prints 'ok' when\n"
        "there is none. Nothing is read from your data and nothing is written.",
        f"{COMMAND} check pipelines/example.yaml",
    )
    check.add_argument("file", help="the pipeline file to check, or a chain file")
    check.add_argument(
        "--set", action="append", default=[], metavar="NAME=VALUE",
        help="a chain: check it with this parameter value, as a run given it would load",
    )
    check.add_argument(
        "--as-of", dest="as_of", type=_a_date, metavar="YYYY-MM-DD",
        help="a chain: the date today() gives while checking it",
    )
    check.add_argument(
        "--rules",
        metavar="FILE",
        help="a YAML file of rule values, for a file that is not one of this project's pipelines",
    )
    _env_file_option(check)
    check.set_defaults(action=_check)

    tools = command(
        "tools",
        "List every tool, grouped by what it does.",
        "One line per tool. Use the help command for everything about one tool.",
        f"{COMMAND} tools",
    )
    tools.set_defaults(action=_tools)

    help_ = command(
        "help",
        "Show everything about one tool.",
        "What the tool does, what it reads and gives, every setting, and a worked example\n"
        "with settings you can paste into a pipeline file.",
        f"{COMMAND} help join",
    )
    help_.add_argument("tool", help="the tool's name, as the tools command lists it")
    help_.set_defaults(action=_help)

    functions = command(
        "functions",
        "List the functions a [column] expression may use.",
        "Each function with what it gives and one example.",
        f"{COMMAND} functions",
    )
    functions.set_defaults(action=_functions)

    manual = command(
        "manual",
        "Print the manual an AI agent reads before it builds a pipeline.",
        "How to build a pipeline from the tools: the rules, every tool, the formula language, and\n"
        "the mistakes to avoid. It ships with the package, so it always matches the version installed.\n"
        "With --path, it prints where the file is instead, so an agent can open it with its own tools.",
        f"{COMMAND} manual --path",
    )
    manual.add_argument("--path", action="store_true", help="print where the manual is, not the manual itself")
    manual.set_defaults(action=_manual)

    catalog = command(
        "catalog",
        "Write the tool catalog as a page you can open in a browser.",
        "Writes tool_catalog.html and tool_catalog.json. By default they go in the project's\n"
        "output_files folder, or in the folder you are in when it is not inside a project.",
        f"{COMMAND} catalog --out catalog",
    )
    catalog.add_argument("--out", metavar="DIR", help="the folder to write into")
    catalog.set_defaults(action=_catalog)

    command(
        "migrate",
        "Rewrite older pipeline files in the current tool and setting names.",
        "Without --write it only reports what would change. Comments and layout are kept.\n"
        "Every option after 'migrate' is passed on; see 'migrate --help'.",
        f"{COMMAND} migrate --write pipelines",
    )

    repair = command(
        "repair-pivots",
        "Find and repair workbooks whose pivot tables read another pivot cache's rows.",
        "openpyxl, when it saves a workbook of several pivot caches, links every cache to the first\n"
        "cache's rows. Excel then asks to repair the file, or shows a pivot built on the wrong rows\n"
        "until it is refreshed. --check lists the workbooks affected and changes nothing. Otherwise each\n"
        "one affected is repaired, into the --out folder or in place with --in-place. Only the links\n"
        "change; every other part of the file is copied as it was. A workbook whose rows cannot be\n"
        "matched to their cache for certain is named and left alone.\n\n"
        "When a cache's own rows are no longer in the file at all, --rebuild-on-open sets that cache\n"
        "to be rebuilt from its tab when the file is next opened in a spreadsheet: it keeps no rows,\n"
        "and the part that held them is removed if nothing else reads it. Until a spreadsheet opens\n"
        "and refreshes it, the pivot's cells keep their last values, and a program that reads the file\n"
        "without a spreadsheet sees those. A cache reading another workbook or a connection cannot be\n"
        "rebuilt this way, and a file where a cache's rows could be in two places is still refused.\n"
        "With --check it lists what it would do and changes nothing.\n\n"
        "Parts of rows that are byte-for-byte copies of one another cannot show which cache each\n"
        "belongs to. Only the lowest-numbered copy is matched, and only to the cache of its number;\n"
        "any other cache whose rows are such a copy is reported as 'cannot be repaired without\n"
        "--rebuild-on-open'.\n\n"
        "A folder is searched for .xlsx and .xlsm files, in its subfolders too. A copy written to --out\n"
        "keeps its name, and its subfolder below the folder named.\n\n"
        "Exits with 0 when no workbook is affected (with --check) or every one was repaired, 1 when one\n"
        "is affected (with --check) or could not be repaired, and 2 when a file cannot be read.",
        f"{COMMAND} repair-pivots --check reports\n  {COMMAND} repair-pivots reports --out repaired\n"
        f"  {COMMAND} repair-pivots --check --rebuild-on-open reports",
    )
    repair.add_argument("paths", nargs="+", metavar="PATH", help="workbooks, or folders to search for them")
    what = repair.add_mutually_exclusive_group(required=True)
    what.add_argument("--check", action="store_true", help="only list the workbooks affected; change nothing")
    what.add_argument("--out", metavar="DIR", help="write a repaired copy of each workbook affected into this folder")
    what.add_argument("--in-place", action="store_true", help="replace each workbook affected with its repaired copy")
    repair.add_argument("--overwrite", action="store_true", help="with --out, replace a copy already in the folder")
    repair.add_argument(
        "--rebuild-on-open",
        action="store_true",
        help="set a cache whose own rows are no longer in the file to rebuild from its tab when the file is opened",
    )
    repair.set_defaults(action=_repair_pivots)

    new = command(
        "new",
        "Make a new project folder with a working example.",
        "Writes a settings file, an example pipeline with its data, launchers that open the viewer\n"
        "with a double-click, and AGENTS.md and CLAUDE.md, which send an AI agent to the manual.\n"
        "The folder must be new or empty.",
        f"{COMMAND} new my-project",
    )
    new.add_argument("folder", help="the folder to make")
    new.set_defaults(action=_new)

    init = command(
        "init",
        "Add the viewer's settings and launchers to a repo you already have.",
        "Writes etl-project.yaml, the launchers and the VS Code task when they are missing, adds a\n"
        "'viewer' target to the Makefile, and makes .gitignore leave out saved runs and a .env beside it.\n"
        "With a .env there, the etl-project.yaml it writes names it as env_file. It writes AGENTS.md\n"
        "and CLAUDE.md, or adds a section to the ones there, so an AI agent reads the manual first.\n"
        "It never overwrites a file, so running it again changes nothing.",
        f"{COMMAND} init",
    )
    init.add_argument("folder", nargs="?", default=".", help="the repo's folder (default: the folder you are in)")
    init.set_defaults(action=_init)
    return parser


def _env_file_option(sub: argparse.ArgumentParser) -> None:
    """Add --no-env-file: the command then leaves the project's env_file unread."""
    sub.add_argument(
        "--no-env-file",
        dest="no_env_file",
        action="store_true",
        help="do not read the env file etl-project.yaml names: the environment is already set, as in CI",
    )


def _read_env_file(project: Project, arguments: argparse.Namespace) -> EnvFileRead | None:
    """Put the variables of the project's env file into this process's environment, unless --no-env-file.

    A variable already set keeps its value. Raises ProjectError for a missing file, a file git
    tracks, or a line that is not NAME=value, before anything runs. Only names come back, never a value.
    """
    if getattr(arguments, "no_env_file", False):
        return None
    from .viewer.env_file import apply_env_file

    return apply_env_file(project.env_file, project.env_file_shown or "")


def _refuse(message: object) -> int:
    if isinstance(message, ProjectRootNotFound):
        message = (
            f"This folder is not inside a project. Go to a project folder, or make one with: "
            f"{COMMAND} new my-project\n({message})"
        )
    print(message, file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------
# view
# ---------------------------------------------------------------------------


def _view(arguments: argparse.Namespace) -> int:
    from .viewer.project import ProjectError, find_project

    if arguments.run is not None:
        return _view_run(arguments)
    try:
        project = find_project(Path.cwd())
        from_file = _read_env_file(project, arguments)
    except (ProjectRootNotFound, ProjectError) as error:
        return _refuse(error)
    os.chdir(project.root)
    if from_file is not None:
        print(f"From {from_file.shown}: {', '.join(from_file.from_file) or 'no variables'}.")
        if from_file.kept:
            print(f"Already set, so the value in {from_file.shown} is not used: {', '.join(from_file.kept)}.")
    host = arguments.host
    if host not in LOOPBACK:
        print(
            f"Warning: the viewer is listening on {host or 'every address'}. Anyone who can reach this "
            f"computer on the network can open it, read every row of every run, and start real runs of "
            f"pipelines, chains and the project's actions."
        )
    # On this computer, or on every address: the viewer is reached, and opened, at 127.0.0.1.
    reached_locally = host in ANY_ADDRESS or host in LOOPBACK
    probe_host = DEFAULT_HOST if reached_locally else host
    port, running = choose_port(project.root, preferred=arguments.port, host=probe_host)
    if running:
        url = f"http://{DEFAULT_HOST}:{port}/"
        print(f"A viewer for {project.root} is already running at {url}")
        if not arguments.no_browser:
            _open_browser(url)
        return 0

    from .viewer.server import start_server

    try:
        server = start_server(project, host=host, port=port, env_file=from_file)
    except OSError as error:
        return _refuse(f"The viewer could not start on port {port}: {error}")
    url = f"http://{DEFAULT_HOST}:{server.port}/" if reached_locally else server.url
    if not arguments.no_browser:
        _open_browser(url)
    print(f"Viewer for {project.root} is running at {url}")
    print("Press ctrl-c to stop it.", flush=True)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    print("The viewer has stopped.")
    return 0


def _view_run(arguments: argparse.Namespace) -> int:
    """Open one saved run, wherever it is kept. A project's runs_storage signs in, when the folder you are in has one."""
    from .viewer.project import ProjectError, find_project
    from .viewer.server import start_run_server

    settings: Mapping[str, object] = {}
    project: Project | None = None
    with contextlib.suppress(ProjectRootNotFound, ProjectError):
        project = find_project(Path.cwd())
    if project is not None:
        settings = project.runs_storage
        try:
            # Storage may sign in with a variable the env file holds.
            _read_env_file(project, arguments)
        except ProjectError as error:
            return _refuse(error)
    host = arguments.host
    if host not in LOOPBACK:
        print(
            f"Warning: the viewer is listening on {host or 'every address'}. Anyone who can reach this "
            f"computer on the network can open it and read every row of this run."
        )
    reached_locally = host in ANY_ADDRESS or host in LOOPBACK
    port = arguments.port if _can_bind(DEFAULT_HOST if reached_locally else host, arguments.port) else 0
    try:
        server = start_run_server(arguments.run, settings=settings, host=host, port=port)
    except ProjectError as error:
        return _refuse(error)
    except OSError as error:
        return _refuse(f"The viewer could not start on port {port}: {error}")
    url = f"http://{DEFAULT_HOST}:{server.port}/" if reached_locally else server.url
    if not arguments.no_browser:
        _open_browser(url)
    print(f"The run kept in {arguments.run} is open at {url}")
    print("Press ctrl-c to stop it.", flush=True)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    print("The viewer has stopped.")
    return 0


def choose_port(root: Path, *, preferred: int = DEFAULT_PORT, host: str = DEFAULT_HOST) -> tuple[int, bool]:
    """The port to serve on, and whether a viewer for ``root`` already runs there.

    The preferred port when it is free. A port of 8900 to 8919 when a viewer for this project
    already holds it or the preferred one. Otherwise the first free port of those, then any free port.
    """
    if _can_bind(host, preferred):
        return preferred, False
    if _viewer_for(root, host, preferred):
        return preferred, True
    free = None
    for port in SPARE_PORTS:
        if port == preferred:
            continue
        if _can_bind(host, port):
            free = port if free is None else free
        elif _viewer_for(root, host, port):
            return port, True
    if free is not None:
        return free, False
    with socket.socket(_family(host), socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1], False


def _family(host: str) -> socket.AddressFamily:
    """IPv6 for an address with a colon in it, IPv4 for any other."""
    return socket.AF_INET6 if ":" in host else socket.AF_INET


def _can_bind(host: str, port: int) -> bool:
    """Whether a server could listen on ``host``:``port`` now."""
    with socket.socket(_family(host), socket.SOCK_STREAM) as probe:
        if os.name != "nt":
            # Lets a port a stopped viewer just left be used again. It never shares a port in use.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
        return True


def _viewer_for(root: Path, host: str, port: int) -> bool:
    """Whether the server on ``port`` is a viewer for the project at ``root``. Proxy settings are ignored."""
    import json

    shown = f"[{host}]" if ":" in host else host
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{shown}:{port}/api/whoami", timeout=1) as response:
            answer = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(answer, Mapping) or answer.get("app") != VIEWER_APP:
        return False
    project = answer.get("project")
    return isinstance(project, str) and Path(project).resolve() == Path(root).resolve()


def browser_opener(environ: Mapping[str, str], platform_name: str, release: str) -> list[str] | None:
    """The program that opens an address in the browser on this machine, or None when there is none.

    Under WSL the Windows browser is used, display or not. On Linux a browser needs a display, so a
    container without one gets None.
    """
    if platform_name == "win32":
        return ["explorer.exe"]
    if platform_name == "darwin":
        return ["open"]
    if "microsoft" in release.lower() or environ.get("WSL_DISTRO_NAME"):
        return ["wslview"] if shutil.which("wslview") else ["explorer.exe"]
    if environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY"):
        return ["xdg-open"]
    return None


def _open_browser(url: str) -> None:
    """Open ``url`` in the browser. Never fails: says what to do by hand when it cannot."""
    opener = browser_opener(os.environ, sys.platform, platform.release())
    if opener is not None:
        try:
            subprocess.Popen(
                [*opener, url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except OSError:
            pass
    print("Open the address below in your browser.")


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def _run(arguments: argparse.Namespace) -> int:
    from .viewer.project import ProjectError, find_project, load_entry
    from .viewer.runs import execute, writes, writes_digest

    try:
        project = find_project(Path.cwd())
        _read_env_file(project, arguments)
        if arguments.pipeline in project.chains:
            return _run_chain(arguments, project)
        entry = _entry(project, arguments.pipeline)
    except (ProjectRootNotFound, ProjectError) as error:
        return _refuse(error)
    chain_only = [option for option, given in (("--set", arguments.set), ("--from", arguments.start_from),
                  ("--until", arguments.until)) if given]
    if chain_only:
        verb = "is" if len(chain_only) == 1 else "are"
        return _refuse(f"{' and '.join(chain_only)} {verb} for a chain, and {entry.name} is a pipeline.")

    if not arguments.write:
        print(f"Preview of {entry.name}: the steps that write are held back.")
        try:
            record = execute(project, entry, "preview", sink=_print_event, as_of=arguments.as_of)
        except ProjectError as error:
            return _refuse(error)
        return _report(record)

    try:
        spec = load_entry(project, entry)
    except Exception as error:  # noqa: BLE001 -- any refusal while loading is printed, not raised
        return _refuse(f"{entry.name} could not be loaded: {error}")
    found = writes(spec, project.root)
    if found:
        print(f"Running {entry.name} will write:")
        for write in found:
            print(f"  {write.step} ({write.tool}): {write.target}  [{write.detail}]")
        # Why: docs/design/loading-and-running.md#writers-wait-for-the-checks
        for step_id in dict.fromkeys(write.step for write in found):
            if spec.checks_before(step_id):
                print(f"  {step_id} waits for the checks: {', '.join(spec.checks_before(step_id))}")
            elif spec.step(step_id).before_checks:
                print(f"  {step_id} writes before the checks run (before_checks is set)")
    else:
        print(f"{entry.name} writes nothing.")
    if not arguments.yes:
        try:
            typed = input(f"Type the pipeline's name ({entry.name}) to go ahead: ").strip()
        except EOFError:
            typed = ""
        if typed != entry.name:
            return _refuse(f"Nothing was run: you typed {typed!r}, not {entry.name!r}.")
    try:
        record = execute(
            project, entry, "real", sink=_print_event, confirm_digest=writes_digest(found), as_of=arguments.as_of
        )
    except ProjectError as error:
        return _refuse(error)
    return _report(record)


def _entry(project: Project, asked: str) -> PipelineEntry:
    """The project's pipeline named ``asked``, or whose file ``asked`` points at."""
    from .errors import name_choices
    from .viewer.project import ProjectError

    if asked in project.pipelines:
        return project.pipelines[asked]
    path = Path(asked).resolve()
    for entry in project.pipelines.values():
        if entry.path == path:
            return entry
    chains = f" Its chains: {', '.join(project.chains)}." if project.chains else ""
    raise ProjectError(
        f"There is no pipeline {asked!r} in the project at {project.root}; "
        f"{name_choices(asked, project.pipelines, 'pipelines')}.{chains}"
    )


def _a_date(text: str) -> date:
    """A date given on the command line, written YYYY-MM-DD."""
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a date. Write it as YYYY-MM-DD, for example 2026-11-30") from None


def _settings(given: Sequence[str]) -> dict[str, str]:
    """``NAME=VALUE`` texts as a mapping. The values stay text; the chain reads each as its kind."""
    from .chains import ChainError

    found: dict[str, str] = {}
    for text in given:
        name, equals, value = text.partition("=")
        if not equals or not name.strip():
            raise ChainError(f"--set {text!r} is not NAME=VALUE. Write it as, for example, --set week=2026-W48")
        found[name.strip()] = value
    return found


def _run_chain(arguments: argparse.Namespace, project: Project) -> int:
    """Check a chain and print its plan; with --write, confirm and run it."""
    from .chains import ChainError, load_chain, run_chain
    from .chains.running import chain_date
    from .viewer.project import ProjectError

    name = arguments.pipeline
    try:
        plan = load_chain(project, name, _settings(arguments.set), as_of=arguments.as_of)
        covered = plan.select(arguments.start_from, arguments.until)
        day, zone = chain_date(project, plan, covered, arguments.as_of)
    except (ChainError, ProjectError) as error:
        return _refuse(error)
    print(_plan_text(plan, covered))
    for action in project.actions.values():
        if action.chain == name:
            print(
                f"Note: this chain is usually started by the action '{action.name}' ({action.title}), which makes "
                f"its own checks before and after the chain. Running the chain here skips them."
            )
    if day is not None:
        print(f"today() gives {day.isoformat()} in every pipeline ({zone or 'given with --as-of'}).")
    if not arguments.write:
        print(f"Nothing was run. To run it for real: {COMMAND} run {name} --write")
        return 0
    print("Running it will write:")
    for member in covered:
        for write in plan.members[member].write_list:
            print(f"  {member}: {plan.shown(write.target)}  [{plan.shown(write.detail)}]")
    if not arguments.yes:
        try:
            typed = input(f"Type the chain's name ({name}) to go ahead: ").strip()
        except EOFError:
            typed = ""
        if typed != name:
            return _refuse(f"Nothing was run: you typed {typed!r}, not {name!r}.")
    try:
        run = run_chain(
            project, name, parameters=_settings(arguments.set), confirm_digest=plan.digest,
            start_from=arguments.start_from, until=arguments.until, report=lambda line: print(line, flush=True),
            as_of=arguments.as_of,
        )
    except ChainError as error:
        return _refuse(error)
    return _chain_report(run)


def _plan_text(plan: ChainPlan, covered: Sequence[str]) -> str:
    """A chain's plan in plain lines: values, checks, order, hand-offs, and what comes from and goes outside."""
    from .chains.plan import SET_WHEN_RUN_STARTS

    lines = [f"Chain {plan.name}: {plan.title}"]
    if plan.values:
        lines.append("Parameters:")
        for key, value in plan.values.items():
            changed = " (given for this run)" if key in plan.asked else ""
            lines.append(f"  {key}: {value}{changed}, used by {', '.join(plan.users(key))}")
            for name in plan.users(key):
                if key in plan.members[name].replaced:
                    lines.append(f"    replaces {name}'s own value {plan.members[name].replaced[key]}")
    if plan.taken:
        lines.append("Taken from a pipeline's result:")
        for key, value in plan.taken.items():
            rule = plan.chain.from_pipelines[key]
            how = f"{value} (given for this run)" if key in plan.asked else f"{rule.described()}; checked with {value}"
            lines.append(f"  {key}: {how}, {plan.used_by_text(key)}")
    if plan.derived:
        lines.append("Worked out from them:")
        for key, value in plan.derived.items():
            expression = plan.chain.derived[key].expression
            # A value from run_started() is not known until the run starts: never show the moment of the plan.
            shown = SET_WHEN_RUN_STARTS if plan.set_when_run_starts(key) else value
            lines.append(f"  {key}: {shown} = {expression}, {plan.used_by_text(key)}")
    if plan.chain.checks:
        lines.append("Checks:")
        lines += [f"  {key}: {one.expression}, {plan.check_said(key)}" for key, one in plan.chain.checks.items()]
    at_once = "1 pipeline at a time" if plan.max_parallel == 1 else f"up to {plan.max_parallel} pipelines at a time"
    lines.append(f"Runs {at_once}, in this order:")
    width = max(len(name) for name in plan.order)
    for name in plan.order:
        after = f"after {', '.join(plan.after(name))}" if plan.after(name) else "first"
        skipped = "" if name in covered else "   (not in this run)"
        lines.append(f"  {name.ljust(width)}  {after}{skipped}")
    if plan.handoffs:
        lines.append("What passes between them:")
        lines += [f"  {writer} -> {reader}: {shown}" for writer, shown, reader in plan.handoff_lines()]
    if plan.outside:
        lines.append("Read from outside the chain:")
        lines += [f"  {plan.shown(target.shown)} ({', '.join(readers)})" for target, readers in plan.outside]
    if plan.results:
        lines.append("Written and not read again inside the chain:")
        lines += [f"  {plan.shown(target.shown)} ({writer})" for target, writer in plan.results]
    return "\n".join(lines)


def _chain_report(run: ChainRun) -> int:
    """Print how a chain's run ended and where it is saved. Returns the exit code."""
    counted: dict[str, list[str]] = {}
    for member in run.members:
        if member.pipeline in run.covered:
            counted.setdefault(member.outcome, []).append(member.pipeline)
    parts = [f"{len(names)} {outcome} ({', '.join(names)})" for outcome, names in counted.items()]
    stream = sys.stdout if run.outcome == "finished" else sys.stderr
    print(f"Chain {run.chain} {run.outcome}: {'; '.join(parts)}.", file=stream)
    if run.message:
        print(run.message, file=stream)
    print(f"The chain's run is saved in {run.saved_to or run.saved}. To look at it: {COMMAND} view")
    from .viewer.messages import messages_text

    # Only a pipeline that finished has messages. Each shows them, in the chain's order, even when another failed.
    for member in run.members:
        if member.messages:
            print(f"From {member.pipeline}:")
            print(messages_text(member.messages, indent="  "))
    return 0 if run.outcome == "finished" else 1


def _suggest(arguments: argparse.Namespace) -> int:
    """Write, or print, a first chain file worked out from what the pipelines read and write."""
    from .chains import ChainError, suggest_chain
    from .chains.chain_file import read_value
    from .viewer.project import PIPELINE_NAME, ProjectError, find_project

    try:
        project = find_project(Path.cwd())
        _read_env_file(project, arguments)
        if not PIPELINE_NAME.fullmatch(arguments.name):
            raise ChainError(f"{arguments.name!r} is not a chain name. Use letters, digits, '_' and '-'.")
        if arguments.name in project.pipelines:
            raise ChainError(f"A pipeline is already called {arguments.name}. Give the chain another name.")
        # With no default to match, a value is read the way the chain file will read it back.
        values = {key: read_value(text) for key, text in _settings(arguments.set).items()}
        text = suggest_chain(project, arguments.name, arguments.pipelines, values)
    except (ProjectRootNotFound, ProjectError) as error:
        return _refuse(error)
    if arguments.print:
        print(text, end="")
        return 0
    folder = project.chain_folders[0]
    target = folder / f"{arguments.name}.yaml"
    if target.exists():
        return _refuse(f"{target} is already there. Choose another name, or use --print to see the suggestion.")
    folder.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf8")
    print(f"Wrote {target}. Read it, then: {COMMAND} run {arguments.name}")
    return 0


def _prefect(arguments: argparse.Namespace) -> int:
    """Write a Prefect flow and deployment for a chain or a pipeline, then say what to run next."""
    from .scheduling import write_prefect
    from .viewer.project import ProjectError, find_project

    try:
        project = find_project(Path.cwd())
        _read_env_file(project, arguments)
        files = write_prefect(
            project, arguments.name, pool=arguments.pool, repository=arguments.repository, overwrite=arguments.overwrite
        )
    except (ProjectRootNotFound, ProjectError) as error:
        return _refuse(error)
    print(f"Wrote a Prefect flow for the {files.kind} {files.name}, for a '{files.pool.name}' work pool:")
    for path in files.written:
        print(f"  {path.relative_to(project.root).as_posix()}")
    if files.variables:
        print("The pipelines read these environment variables. Make a Prefect Secret block for each, as prefect.yaml says:")
        print(f"  {', '.join(files.variables)}")
    print(f"Where the flow runs, install: {files.requirement}")
    print("Read both files, then:")
    for line in files.next_commands:
        print(f"  {line}")
    return 0


def _print_event(event: StepEvent) -> None:
    """One line for a step that ended: its rows out and how long it took."""
    shapes = event.outputs
    if len(shapes) == 1:
        rows = f"{shapes[0].rows} rows out"
    else:
        rows = ", ".join(f"{shape.port.port}: {shape.rows} rows" for shape in shapes) or "no rows out"
    print(f"  {event.step_id} ({event.tool}): {rows}, {event.duration_ms:.0f} ms", flush=True)


def _report(record: RunRecord) -> int:
    """Print how a run ended and where it is saved, then what its show_message steps showed. Returns the exit code."""
    if record.held_back:
        print(f"Held back, nothing written: {', '.join(record.held_back)}")
    if record.outcome == "failed":
        print(f"The run stopped at step {record.failed_step}: {record.message}", file=sys.stderr)
    elif record.outcome == "refused":
        print(f"The pipeline did not run: {record.message}", file=sys.stderr)
    else:
        print(f"Finished: {record.steps_ran} of {record.steps_total} steps ran.")
    from .storage import is_remote

    if is_remote(record.saved_to):
        print(f"The run is saved in {record.saved_to}. To look at it: {COMMAND} view --run {record.saved_to}")
    else:
        print(f"The run is saved in {record.directory}. To look at it: {COMMAND} view")
    if record.messages:  # only a run that finished has them
        from .viewer.messages import messages_text

        print(messages_text(record.messages))
    return 0 if record.outcome == "finished" else 1


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


def _check(arguments: argparse.Namespace) -> int:
    from .expr import ExpressionError
    from .errors import ToolError
    from .loader import dead_ends, read_pipeline
    from .viewer.project import ProjectError, find_project, pipeline_rules
    from .viewer.project_settings import read_yaml, rules_from_file

    path = Path(arguments.file).resolve()
    if not path.is_file():
        return _refuse(f"There is no file {arguments.file}.")
    holder: Project | None = None
    with contextlib.suppress(ProjectRootNotFound, ProjectError):
        holder = find_project(path.parent)
    if holder is not None:
        try:
            # A rules loader, run while the file loads, may read a variable the env file holds.
            _read_env_file(holder, arguments)
        except ProjectError as error:
            return _refuse(error)
    chain = _chain_at(path)
    if chain is not None:
        return _check_chain(*chain, shown=arguments.file, settings=arguments.set, as_of=arguments.as_of)
    chain_only = [option for option, given in (("--set", arguments.set), ("--as-of", arguments.as_of)) if given]
    if chain_only:
        return _refuse(
            f"{' and '.join(chain_only)} {'are' if len(chain_only) > 1 else 'is'} for checking a chain, and "
            f"{arguments.file} is a pipeline file. Give a pipeline's rule values with --rules FILE."
        )
    problems: list[str] = []
    try:
        document = read_yaml(path)
    except ProjectError as error:
        return _refuse(error)

    root, rules, rules_ok = Path.cwd(), None, True
    try:
        if arguments.rules:
            rules_path = Path(arguments.rules).resolve()
            if not rules_path.is_file():
                return _refuse(f"There is no rules file {arguments.rules}.")
            rules = rules_from_file(root, path.stem, str(rules_path))
        else:
            with contextlib.suppress(ProjectRootNotFound):
                project = find_project(path.parent)
                root = project.root
                entry = next((entry for entry in project.pipelines.values() if entry.path == path), None)
                if entry is not None:
                    rules = pipeline_rules(project, entry)
    except ProjectError as error:
        problems.append(str(error))
        rules_ok = False

    steps = 0
    if rules_ok:
        try:
            with contextlib.chdir(root):
                steps = len(read_pipeline(path, rules=rules).steps)
        except (ToolError, ExpressionError) as error:
            problems.append(str(error))
        except Exception as error:  # noqa: BLE001 -- a YAML error, for one, is a problem to print
            problems.append(f"{type(error).__name__}: {error}")
    if isinstance(document, Mapping):
        with contextlib.suppress(Exception):
            dead = dead_ends(document)
            if dead:
                problems.append(f"Steps whose rows nothing uses (dead ends): {', '.join(dead)}")

    if not problems:
        print(f"ok, {steps} steps")
        return 0
    print(f"{arguments.file}: {len(problems)} problem{'s' if len(problems) != 1 else ''}", file=sys.stderr)
    for problem in problems:
        print(f"- {problem}", file=sys.stderr)
    return 1


def _chain_at(path: Path) -> tuple[Project, str] | None:
    """The project and chain name when ``path`` is one of a project's chain files."""
    from .viewer.project import ProjectError, find_project

    try:
        project = find_project(path.parent)
    except (ProjectRootNotFound, ProjectError):
        return None
    name = next((name for name, entry in project.chains.items() if entry.path == path), None)
    return None if name is None else (project, name)


def _check_chain(
    project: Project, name: str, *, shown: str, settings: Sequence[str] = (), as_of: date | None = None
) -> int:
    """Check a chain the way a run would, without running anything: with its defaults, or the values given."""
    from .chains import ChainError, load_chain

    try:
        plan = load_chain(project, name, _settings(settings), as_of=as_of)
    except ChainError as error:
        print(f"{shown}: the chain is refused", file=sys.stderr)
        print(error, file=sys.stderr)
        return 1
    print(f"ok, a chain of {len(plan.order)} pipelines")
    return 0


# ---------------------------------------------------------------------------
# The catalog, migrate, new and init
# ---------------------------------------------------------------------------


def _tools(arguments: argparse.Namespace) -> int:
    from .catalog import tools_text

    print(tools_text())
    return 0


def _help(arguments: argparse.Namespace) -> int:
    from .catalog import describe
    from .errors import ToolError

    try:
        print(describe(arguments.tool))
    except ToolError as error:
        return _refuse(error)
    return 0


def _functions(arguments: argparse.Namespace) -> int:
    from .catalog import functions_text

    print(functions_text())
    return 0


def _manual(arguments: argparse.Namespace) -> int:
    path = Path(__file__).with_name(MANUAL_FILE)
    if arguments.path:
        print(path)
        return 0
    _print_text(path.read_text(encoding="utf-8"))
    return 0


def _print_text(text: str) -> None:
    """Print ``text``. Where the terminal's encoding cannot hold a character in it, write UTF-8 instead
    of failing, so a Windows console or a pipe still gets every line. A reader that stops early, such
    as ``| head``, ends the printing quietly."""
    try:
        try:
            text.encode(sys.stdout.encoding or "utf-8")
        except (UnicodeEncodeError, LookupError):
            stream = getattr(sys.stdout, "buffer", None)
            if stream is None:
                print(text.encode("ascii", errors="replace").decode("ascii"))
                return
            sys.stdout.flush()
            stream.write((text + "\n").encode("utf-8"))
            stream.flush()
            return
        print(text)
        sys.stdout.flush()
    except BrokenPipeError:
        # Python flushes standard output again on the way out; point it somewhere that cannot fail.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())


def _catalog(arguments: argparse.Namespace) -> int:
    from .viewer.catalog_page import write_catalog
    from .viewer.project import ProjectError, find_project

    if arguments.out:
        out = Path(arguments.out)
    else:
        try:
            out = find_project(Path.cwd()).root / "output_files"
        except (ProjectRootNotFound, ProjectError):
            out = Path.cwd()
    for path in write_catalog(out):
        print(f"Wrote {path}")
    return 0


def _migrate(rest: list[str]) -> int:
    from .migrate import main as migrate_main

    return migrate_main(rest)


def _repair_pivots(arguments: argparse.Namespace) -> int:
    """--check: 0 none affected, 1 some affected, 2 a file unreadable. Repairing: 0 all repaired, 1 one not, 2 unreadable."""
    from .repair_pivots import PivotRepairError, diagnose, repair, workbooks

    if arguments.overwrite and arguments.out is None:
        print("--overwrite goes with --out: it replaces a copy already in that folder", file=sys.stderr)
        return 2
    found = workbooks(arguments.paths)
    if not found:
        print(f"No .xlsx or .xlsm file found in {', '.join(arguments.paths)}")
        return 0

    unreadable = cannot = needs_flag = 0
    affected: list[tuple[Diagnosis, Path]] = []
    for path, name in found:
        try:
            diagnosis = diagnose(path, rebuild_on_open=arguments.rebuild_on_open)
        except PivotRepairError as error:
            print(f"{error}; not read")
            unreadable += 1
            continue
        if not diagnosis.affected:
            continue
        if diagnosis.refusal is None:
            print(f"{path}: pivot caches link to rows not their own")
            affected.append((diagnosis, name))
        elif diagnosis.needs_rebuild_on_open:
            print(f"{path}: pivot caches link to rows not their own, and it cannot be repaired without --rebuild-on-open: {diagnosis.refusal}")
            needs_flag += 1
        else:
            print(f"{path}: pivot caches link to rows not their own, and it cannot be repaired: {diagnosis.refusal}")
            cannot += 1
        for cache in diagnosis.caches:
            print(f"  {cache.describe()}")

    fine = len(found) - unreadable - cannot - needs_flag - len(affected)
    counts = [f"{fine} fine", f"{cannot} cannot be repaired", f"{unreadable} not readable"]
    if needs_flag:
        counts.append(f"{needs_flag} cannot be repaired without --rebuild-on-open")
    rebuilding = sum(1 for diagnosis, _ in affected if diagnosis.rebuilds)
    if arguments.check:
        by_rebuilding = f" ({rebuilding} of them by rebuilding caches on open)" if arguments.rebuild_on_open else ""
        print(f"Looked at {len(found)} workbook(s): {len(affected)} to repair{by_rebuilding}, " + ", ".join(counts))
        if rebuilding:
            print(_REBUILT_NOTE)
        return 2 if unreadable else 1 if affected or cannot or needs_flag else 0

    repaired = rebuilt = 0
    for diagnosis, target in _repair_targets(affected, arguments):
        if isinstance(target, str):
            print(f"{diagnosis.path}: not repaired, {target}")
            cannot += 1
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            repair(diagnosis, target)
        except (PivotRepairError, OSError) as error:
            print(f"{diagnosis.path}: not repaired, {error}")
            cannot += 1
            continue
        repaired += 1
        rebuilt += diagnosis.rebuilds
        print(f"{diagnosis.path}: repaired {'in place' if arguments.in_place else f'into {target}'}")
        if arguments.rebuild_on_open:
            for cache in diagnosis.caches:
                done = cache.done()
                if done is not None:
                    print(f"  {done}")
    counts[1] = f"{cannot} not repaired"
    if needs_flag:
        counts[3] = f"{needs_flag} not repaired without --rebuild-on-open"
    by_rebuilding = f" ({rebuilt} of them by rebuilding caches on open)" if arguments.rebuild_on_open else ""
    print(f"Looked at {len(found)} workbook(s): {repaired} repaired{by_rebuilding}, " + ", ".join(counts))
    if rebuilt:
        print(_REBUILT_NOTE)
    return 2 if unreadable else 1 if cannot or needs_flag else 0


_REBUILT_NOTE = (
    "A cache set to rebuild is worked out again when a spreadsheet opens the file and refreshes it. Until then\n"
    "its pivot's cells keep their last values, and a program that reads the file without a spreadsheet sees those."
)


def _repair_targets(affected: Sequence[tuple[Diagnosis, Path]], arguments: argparse.Namespace) -> list[tuple[Diagnosis, Path | str]]:
    """Where each repaired workbook goes, or why it is not written. All decided before anything is written."""
    if arguments.in_place:
        return [(diagnosis, diagnosis.path) for diagnosis, _ in affected]
    out = Path(arguments.out)
    claimed: dict[str, Path] = {}
    targets: list[tuple[Diagnosis, Path | str]] = []
    for diagnosis, name in affected:
        target = out / name
        key = os.path.normcase(target.resolve())
        if key == os.path.normcase(diagnosis.path.resolve()):
            targets.append((diagnosis, f"--out would replace the workbook itself at {target}; use --in-place for that"))
        elif key in claimed:
            targets.append((diagnosis, f"{claimed[key]} is written to {target} already"))
        elif target.exists() and not arguments.overwrite:
            targets.append((diagnosis, f"{target} is there already; add --overwrite to replace it"))
        else:
            claimed[key] = diagnosis.path
            targets.append((diagnosis, target))
    return targets


def _new(arguments: argparse.Namespace) -> int:
    from .viewer.project import ProjectError
    from .viewer.scaffold import write_project

    folder = Path(arguments.folder)
    try:
        written = write_project(folder)
    except ProjectError as error:
        return _refuse(error)
    print(f"Made a new project in {folder.resolve()}:")
    for path in written:
        print(f"  {path.relative_to(folder).as_posix()}")
    print("Next:")
    print(f"  cd {folder}")
    print(f"  {COMMAND} view")
    return 0


def _init(arguments: argparse.Namespace) -> int:
    from .viewer.project import ProjectError
    from .viewer.scaffold import init_project

    folder = Path(arguments.folder)
    try:
        report = init_project(folder)
    except ProjectError as error:
        return _refuse(error)

    def shown(path: Path) -> str:
        return path.relative_to(folder).as_posix()

    print(f"Set up the viewer in {folder.resolve()}.")
    if report.written:
        print("Written:")
        for path in report.written:
            print(f"  {shown(path)}")
    if report.added:
        print("Added to:")
        for path in report.added:
            if path.name == ".gitignore":
                what = f"{' and '.join(report.ignored)}, kept out of git"
            elif path.suffix == ".md":
                what = "a section sending AI agents to the manual"
            else:
                what = "a viewer target"
            print(f"  {shown(path)} ({what})")
    if report.skipped:
        print("Left alone, already there:")
        for path in report.skipped:
            print(f"  {shown(path)}")
    print("Next:")
    for unnamed in report.unnamed_env_files:
        print(
            f"  {shown(unnamed)} is there, and etl-project.yaml does not name it. Add the line "
            f"'env_file: {unnamed.name}' to it, so {COMMAND} reads the variables in it."
        )
    for missing in report.missing_pipeline_folders:
        print(
            f"  Put your pipeline files in {shown(missing)}/, or change pipeline_folders in etl-project.yaml "
            f"to the folder that holds them."
        )
    if folder.resolve() != Path.cwd().resolve():
        print(f"  cd {folder}")
    print(f"  make viewer   (or: {COMMAND} view)")
    return 0

"""Writing a starter project (``new <folder>``), and adding the viewer's launchers to a repo (``init``).

Both also write ``AGENTS.md`` and ``CLAUDE.md``, the notes an AI agent reads first in a project, so
the agent is sent to the manual before it writes a pipeline.

The files are real text files in the ``scaffold/`` folder beside this module. A name part starting with
``dot-`` is written with a leading dot instead (``dot-gitignore`` becomes ``.gitignore``), so the
templates themselves are never hidden or read by git as settings.

``init_files/`` holds what ``init`` needs and ``new`` does not copy: a settings file with no example
pipeline in it, the Makefile's ``viewer`` target, and the agents' section. Each of the last two is
written once, there: ``new`` puts it in its Makefile or its ``AGENTS.md``, and ``init`` appends the
same lines to a Makefile, an ``AGENTS.md`` or a ``CLAUDE.md`` a repo already has.

Text files may hold ``@@command@@`` and ``@@package@@``, filled in with this command's name and
this package's name. The two launchers also hold ``@@fallback@@``: what to run when the command is
not on the PATH. The Makefile holds ``@@viewer_target@@``, and ``AGENTS.md`` holds ``@@agents_section@@``.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path, PurePosixPath

from .project_settings import SETTINGS_FILE, ProjectError, read_yaml

__all__ = ["InitReport", "agents_section", "init_project", "viewer_target", "write_project"]

PACKAGE = __package__.split(".")[0]
COMMAND = PACKAGE.replace("_", "-")
TEMPLATES = "scaffold"
INIT_TEMPLATES = "init_files"
VIEWER_TARGET_FILE = "viewer-target.mk"
AGENTS_SECTION_FILE = "agents-section.md"
AGENTS_FILE = "AGENTS.md"
CLAUDE_FILE = "CLAUDE.md"
#: What a notes file says once it sends an agent to the manual.
MANUAL_COMMAND = f"{COMMAND} manual"
#: The line of a CLAUDE.md that reads AGENTS.md in.
CLAUDE_IMPORT = f"@{AGENTS_FILE}"
DOT_PREFIX = "dot-"
WINDOWS_LAUNCHER = "Open ETL viewer.cmd"
MAC_LAUNCHER = "Open ETL viewer.command"
GITIGNORE = ".gitignore"
#: The env file init names in the settings it writes, when the file is there.
ENV_FILE_NAME = ".env"
#: The line of the settings template that names it, left a comment when there is no such file.
ENV_FILE_COMMENT = f"# env_file: {ENV_FILE_NAME}"
# The names make looks for, in the order it looks.
MAKEFILES = ("GNUmakefile", "makefile", "Makefile")
# What ``init`` copies from the scaffold as it is, by where it is written.
LAUNCHERS = ((MAC_LAUNCHER,), (WINDOWS_LAUNCHER,), (".vscode", "tasks.json"))
NOT_FOUND = (
    "The @@command@@ command was not found. Install the package that provides it, "
    "then double-click this file again."
)
# A rule line whose targets are before the colon. ':=', '::=' and ':::=' set a variable instead.
_RULE = re.compile(r"^(?P<targets>[^\s:=#][^:=#]*):(?!:*=)", re.MULTILINE)


@dataclass(frozen=True)
class InitReport:
    """What ``init_project`` did: files written, files added to, and files it left alone."""

    folder: Path
    written: list[Path] = field(default_factory=list)
    added: list[Path] = field(default_factory=list)
    skipped: list[Path] = field(default_factory=list)
    # The pipeline folders the settings name that do not exist yet.
    missing_pipeline_folders: list[Path] = field(default_factory=list)
    # What a .gitignore was made to leave out, in words: 'the runs folder', '.env'.
    ignored: list[str] = field(default_factory=list)
    # An env file that is there and that the settings, left alone, do not name: the command will not read it.
    unnamed_env_files: list[Path] = field(default_factory=list)


def write_project(folder: Path | str) -> list[Path]:
    """Write a starter project into ``folder`` and return the files written.

    The folder may be missing or empty. A folder with anything in it is refused and left alone.
    """
    folder = Path(folder)
    if folder.exists() and not folder.is_dir():
        raise ProjectError(f"{folder} is a file. Choose a name for a new folder.")
    if folder.is_dir() and any(folder.iterdir()):
        raise ProjectError(f"{folder} already has files in it. Choose a new folder name, or an empty folder.")
    written: list[Path] = []
    for relative, source in _templates(resources.files(__package__) / TEMPLATES, ()):
        target = folder.joinpath(*relative)
        _write(target, source.read_text(encoding="utf-8"))
        written.append(target)
    return written


def init_project(folder: Path | str) -> InitReport:
    """Add the viewer's settings and launchers to a repo that already has its own layout.

    Writes each file that is missing. Adds a ``viewer`` target to the Makefile, the runs folder to
    ``.gitignore``, and the agents' section to ``AGENTS.md`` and ``CLAUDE.md`` when they lack them.
    Never overwrites anything. A second run changes nothing.
    """
    folder = Path(folder)
    if not folder.exists():
        raise ProjectError(
            f"{folder} does not exist. Name a folder that does, or make a new project with: {COMMAND} new {folder}"
        )
    if not folder.is_dir():
        raise ProjectError(f"{folder} is a file. Name the folder that holds your project.")
    report = InitReport(folder=folder)
    pipeline_folders, runs_folder, env_file = _settings_folders(folder / SETTINGS_FILE)
    env_there = (folder / ENV_FILE_NAME).is_file()

    settings = folder / SETTINGS_FILE
    if _there(settings):
        report.skipped.append(settings)
        if env_file is None and env_there:
            report.unnamed_env_files.append(folder / ENV_FILE_NAME)
    else:
        text = (resources.files(__package__) / INIT_TEMPLATES / SETTINGS_FILE).read_text(encoding="utf-8")
        if env_there:
            # The file is there: name it, so the command reads it.
            text = text.replace(f"\n{ENV_FILE_COMMENT}\n", f"\nenv_file: {ENV_FILE_NAME}\n", 1)
            env_file = ENV_FILE_NAME
        _write(settings, text)
        report.written.append(settings)

    scaffold = dict(_templates(resources.files(__package__) / TEMPLATES, ()))
    for relative in LAUNCHERS:
        target = folder.joinpath(*relative)
        if _there(target):
            report.skipped.append(target)
        else:
            _write(target, scaffold[relative].read_text(encoding="utf-8"))
            report.written.append(target)

    _add_viewer_target(folder, scaffold[("Makefile",)], report)
    _send_agents_to_the_manual(folder, scaffold, report)
    # The env file the settings name, or a .env that is there even when they name none: it holds passwords.
    to_ignore = env_file if env_file is not None else ENV_FILE_NAME if env_there else None
    _keep_out_of_git(folder, runs_folder, to_ignore, scaffold[(GITIGNORE,)], report)
    report.missing_pipeline_folders.extend(folder / name for name in pipeline_folders if not (folder / name).is_dir())
    return report


def viewer_target() -> str:
    """The Makefile lines of the ``viewer`` target, filled in, ending in a newline."""
    return _filled((resources.files(__package__) / INIT_TEMPLATES / VIEWER_TARGET_FILE).read_text(encoding="utf-8"), "")


def agents_section() -> str:
    """The agents' section of ``AGENTS.md``, filled in, ending in a newline."""
    return _filled((resources.files(__package__) / INIT_TEMPLATES / AGENTS_SECTION_FILE).read_text(encoding="utf-8"), "")


# ---------------------------------------------------------------------------
# What init adds to files a repo already has
# ---------------------------------------------------------------------------


def _send_agents_to_the_manual(folder: Path, scaffold: Mapping[tuple[str, ...], Traversable], report: InitReport) -> None:
    """Write AGENTS.md and CLAUDE.md, or add the agents' section to the ones a repo has, unless they
    already send an agent to the manual. A CLAUDE.md that reads AGENTS.md in already does."""
    for name, markers in ((AGENTS_FILE, (MANUAL_COMMAND,)), (CLAUDE_FILE, (MANUAL_COMMAND, CLAUDE_IMPORT))):
        path = folder / name
        if not _there(path):
            _write(path, scaffold[(name,)].read_text(encoding="utf-8"))
            report.written.append(path)
            continue
        if not path.is_file():
            # A link to nothing, or a folder: writing there could land outside the repo. Leave it.
            report.skipped.append(path)
            continue
        text = path.read_bytes().decode("utf-8", errors="replace")
        if any(marker in text for marker in markers):
            report.skipped.append(path)
            continue
        lead = "" if not text or text.endswith("\n") else "\n"
        _append(path, f"{lead}\n<!-- Added by {COMMAND} init. -->\n{agents_section()}")
        report.added.append(path)


def _add_viewer_target(folder: Path, template: Traversable, report: InitReport) -> None:
    """Write a Makefile, or add the viewer target to the one make would read, unless it has one."""
    names = set(os.listdir(folder))
    found = next((name for name in MAKEFILES if name in names), None)
    if found is not None and not (folder / found).is_file():
        # A link to nothing, or a folder: writing there could land outside the repo. Leave it.
        report.skipped.append(folder / found)
        return
    if found is None:
        target = folder / "Makefile"
        _write(target, template.read_text(encoding="utf-8"))
        report.written.append(target)
        return
    path = folder / found
    text = path.read_bytes().decode("utf-8", errors="replace")
    if _has_viewer_target(text):
        report.skipped.append(path)
        return
    lead = "" if text.endswith("\n") else "\n"
    note = f'# Added by {COMMAND} init. Windows has no make: double-click "{WINDOWS_LAUNCHER}" instead.\n'
    _append(path, f"{lead}\n{note}{viewer_target()}")
    report.added.append(path)


def _has_viewer_target(text: str) -> bool:
    """Whether a Makefile's text has a rule for ``viewer``. A variable called viewer is not one."""
    return any("viewer" in match["targets"].split() for match in _RULE.finditer(text))


def _keep_out_of_git(
    folder: Path, runs_folder: str, env_file: str | None, template: Traversable, report: InitReport
) -> None:
    """Make sure ``.gitignore`` keeps saved runs out of git, as they are copies of the data, and the env
    file, as it holds passwords. ``env_file`` is the env file to keep out, or None for none."""
    path = folder / GITIGNORE
    existed = _there(path)
    if existed and not path.is_file():
        # A link to nothing, or a folder: writing there could land outside the repo. Leave it.
        report.skipped.append(path)
        return
    if not existed:
        _write(path, template.read_text(encoding="utf-8"))
        report.written.append(path)
    wanted = [(_inside(folder, runs_folder), True, "the runs folder", "Saved runs are copies of the data: never commit them")]
    if env_file is not None:
        wanted.append((_inside(folder, env_file), False, env_file, "The env file holds passwords: never commit it"))
    added = False
    for relative, is_folder, said, why in wanted:
        if relative is None or _ignored(folder, path, relative, is_folder):
            continue
        text = path.read_bytes().decode("utf-8", errors="replace")
        lead = "" if not text or text.endswith("\n") else "\n"
        pattern = "/" + re.sub(r"([\\*?\[])", r"\\\1", relative.as_posix()) + ("/" if is_folder else "")
        note = f"# {why}. Added by {COMMAND} init.\n"
        _append(path, f"{lead}\n{note}{pattern}\n")
        report.ignored.append(said)
        added = True
    if existed:
        (report.added if added else report.skipped).append(path)


def _inside(folder: Path, runs_folder: str) -> PurePosixPath | None:
    """The runs folder relative to ``folder``, or None when it is not below it."""
    root = folder.resolve()
    runs = (folder / runs_folder).resolve()
    if runs == root or not runs.is_relative_to(root):
        return None
    return PurePosixPath(runs.relative_to(root).as_posix())


def _ignored(folder: Path, gitignore: Path, relative: PurePosixPath, is_folder: bool = True) -> bool:
    """Whether git ignores a folder or a file: asked of git in a git checkout, else read from the file."""
    asked = _git_ignores(folder, relative, is_folder)
    if asked is not None:
        return asked
    return _listed(gitignore.read_bytes().decode("utf-8", errors="replace"), relative)


def _git_ignores(folder: Path, relative: PurePosixPath, is_folder: bool = True) -> bool | None:
    """git's answer, from the repo's own ignore files only, or None when git cannot be asked here."""
    git = shutil.which("git")
    if git is None:
        return None
    try:
        inside = subprocess.run(
            [git, "rev-parse", "--is-inside-work-tree"], cwd=folder, capture_output=True, text=True, timeout=30
        )
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return None
        # A person's own global ignore file does not protect anyone else's clone, so it is left out.
        asked = subprocess.run(
            [
                git, "-c", f"core.excludesFile={os.devnull}", "check-ignore", "-q", "--no-index",
                f"{relative}/" if is_folder else str(relative),
            ],
            cwd=folder,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return asked.returncode == 0 if asked.returncode in (0, 1) else None


def _listed(text: str, relative: PurePosixPath) -> bool:
    """Whether a line of a .gitignore names the folder or file, or a folder above it. A plain reading."""
    parts = relative.parts
    prefixes = {"/".join(parts[: count + 1]) for count in range(len(parts))}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "!")):
            continue
        line = line.removesuffix("/**").removesuffix("/*").rstrip("/")
        anchored = "/" in line
        line = line.lstrip("/")
        if line in prefixes or (not anchored and line in parts):
            return True
    return False


def _settings_folders(path: Path) -> tuple[tuple[str, ...], str, str | None]:
    """The pipeline folders, the runs folder and the env file a settings file names, or the defaults.

    A settings file that is missing or cannot be read gives the defaults: init never fails on it.
    """
    from ..storage import STORAGE_SCHEME
    from .project import DEFAULT_PIPELINE_FOLDERS, DEFAULT_RUNS_FOLDER, LOCAL_WORK_FOLDER

    document: object = None
    if path.is_file():
        try:
            document = read_yaml(path)
        except ProjectError:
            document = None
    if not isinstance(document, Mapping):
        document = {}
    runs = document.get("runs_folder")
    if not isinstance(runs, str) or not runs:
        runs = DEFAULT_RUNS_FOLDER
    elif STORAGE_SCHEME.match(runs):
        # Runs kept in storage leave only the project's own work folder on this computer.
        runs = LOCAL_WORK_FOLDER
    folders = document.get("pipeline_folders")
    if isinstance(folders, str):
        folders = [folders]
    if not isinstance(folders, list) or not folders or not all(isinstance(item, str) and item for item in folders):
        folders = list(DEFAULT_PIPELINE_FOLDERS)
    env_file = document.get("env_file")
    if not isinstance(env_file, str) or not env_file.strip():
        env_file = None
    return tuple(folders), runs, env_file


# ---------------------------------------------------------------------------
# Writing one file
# ---------------------------------------------------------------------------


def _there(path: Path) -> bool:
    """Whether anything is at ``path``, a link to nothing included: writing through one would put the
    file wherever the link points, outside the repo."""
    return os.path.lexists(path)


def _write(target: Path, template: str) -> None:
    """Write one template to ``target``, filled in, with the line endings and mode its kind needs."""
    target.parent.mkdir(parents=True, exist_ok=True)
    text = _filled(template, target.name)
    if target.suffix == ".cmd":
        text = text.replace("\n", "\r\n")
    target.write_bytes(text.encode("utf-8"))
    if target.suffix == ".command":
        target.chmod(target.stat().st_mode | 0o111)


def _append(path: Path, text: str) -> None:
    """Add ``text`` to the end of ``path``, leaving every byte already there as it was."""
    with path.open("ab") as opened:
        opened.write(text.encode("utf-8"))


def _templates(folder: Traversable, parts: tuple[str, ...]) -> list[tuple[tuple[str, ...], Traversable]]:
    """Every template file under ``folder``, with the path parts it is written to."""
    found: list[tuple[tuple[str, ...], Traversable]] = []
    for item in sorted(folder.iterdir(), key=lambda item: item.name):
        if item.name == "__pycache__":
            continue
        name = "." + item.name.removeprefix(DOT_PREFIX) if item.name.startswith(DOT_PREFIX) else item.name
        if item.is_dir():
            found += _templates(item, (*parts, name))
        else:
            found.append(((*parts, name), item))
    return found


def _filled(text: str, name: str) -> str:
    """The template text with its markers filled in."""
    if name == WINDOWS_LAUNCHER:
        text = text.replace("@@fallback@@", _windows_fallback())
    elif name == MAC_LAUNCHER:
        text = text.replace("@@fallback@@", _mac_fallback())
    if "@@viewer_target@@" in text:
        block = (resources.files(__package__) / INIT_TEMPLATES / VIEWER_TARGET_FILE).read_text(encoding="utf-8")
        text = text.replace("@@viewer_target@@\n", block).replace("@@viewer_target@@", block)
    if "@@agents_section@@" in text:
        block = (resources.files(__package__) / INIT_TEMPLATES / AGENTS_SECTION_FILE).read_text(encoding="utf-8")
        text = text.replace("@@agents_section@@\n", block).replace("@@agents_section@@", block)
    return text.replace("@@command@@", COMMAND).replace("@@package@@", PACKAGE)


def _windows_fallback() -> str:
    """The Python that made this project, when it was made on Windows; else a plain message."""
    if sys.platform == "win32" and sys.executable:
        return f'"{sys.executable.replace("%", "%%")}" -m {PACKAGE} view'
    return f"echo {NOT_FOUND}"


def _mac_fallback() -> str:
    """The Python that made this project, when it was made on a Mac; else a plain message."""
    if sys.platform == "darwin" and sys.executable:
        return f"    {shlex.quote(sys.executable)} -m {PACKAGE} view"
    return f'    echo "{NOT_FOUND}"'

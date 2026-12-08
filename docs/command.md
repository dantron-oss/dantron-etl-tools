# The command

`dantron-etl` is installed with the library. It works the same on Windows, macOS and Linux.
`python -m dantron_etl` is the same command, for when the scripts folder is not on your path.

Run it from anywhere inside a project. A project is a folder with an `etl-project.yaml`, a
`pyproject.toml` or a `.git` in it; the command looks upward from the folder you are in.

| command | what it does |
|---|---|
| `dantron-etl new <folder>` | Makes a new project with a working example, and launchers you can double-click. |
| `dantron-etl init [folder]` | Adds the settings file, the launchers, a `viewer` target in the Makefile and a `.gitignore` line for saved runs to a repo you already have. Writes only what is missing and never overwrites a file. |
| `dantron-etl view` | Starts the viewer on this computer only, opens your browser, and prints the address. Runs until ctrl-c. A second `view` for the same project opens the one already running. |
| `dantron-etl view --run <folder or address>` | Opens one saved run, wherever it is kept: its folder, a full path, or its address in storage, such as `s3://bucket/etl-runs/orders/<run id>`, as the run printed when it was saved. Needs no project. See [Where runs are kept](where-runs-are-kept.md). |
| `dantron-etl run <pipeline>` | Runs a preview: every step except the writers and the steps after them. Prints each step and saves the run for the viewer. |
| `dantron-etl run <pipeline> --write` | A real run. Lists every file and table it will write and asks you to type the pipeline's name first. `--yes` skips the question, for scheduled jobs. |
| `dantron-etl run <chain>` | Checks a chain and prints its plan: the order, the values, what passes between its pipelines. Runs nothing. |
| `dantron-etl run <chain> --write` | Runs every pipeline of the chain for real, side by side where the order allows. `--set name=value` changes a parameter, `--from` and `--until` run part of it. See [Chains](chains.md). |
| `dantron-etl chain suggest <name> [pipelines]` | Writes a first chain file, `chains/<name>.yaml`, from what the pipelines read and write. |
| `dantron-etl prefect <chain or pipeline>` | Writes a Prefect flow, `<name>_flow.py`, and its deployment, `prefect.yaml`, into the project. `--pool` names the kind of work pool, `--repository` the git address to clone. Never replaces a file without `--overwrite`. See [Running under Prefect](prefect.md). |
| `dantron-etl check <file>` | Loads a pipeline or a chain without running it and prints every problem it finds, or `ok`. |
| `dantron-etl tools` | Every tool, grouped by what it does. |
| `dantron-etl help <tool>` | One tool in full: what it does, its ports, its settings, its notes, and a worked example you can paste. |
| `dantron-etl functions` | The functions an expression may use, with an example each. |
| `dantron-etl catalog` | Writes the tool catalog as a page (`tool_catalog.html`) and as JSON. The viewer shows the same page. |
| `dantron-etl migrate <files>` | Reports what in older pipeline files uses names that have changed. `--write` rewrites them. |
| `dantron-etl repair-pivots --check <files or folders>` | Lists the workbooks whose pivot caches link to another cache's rows, as openpyxl saved them before 0.20.3. `--out <folder>` writes a repaired copy of each; `--in-place` repairs each file itself. `--rebuild-on-open` also mends a cache whose own rows are gone, by setting it to rebuild from its tab when the file is opened. See [the cookbook](cookbook.md#repair-pivot-caches-in-old-workbooks). |
| `dantron-etl --version` | Prints the version. |

A command that succeeds exits with 0. A refusal or a failed step exits with 1, and a mistake in the
command itself with 2.

## Clicking instead of typing

`dantron-etl new` writes two launchers into the project: double-click `Open ETL viewer.cmd` on
Windows or `Open ETL viewer.command` on macOS. In VS Code, run the task **Open ETL viewer**
(Terminal, Run Task). It also writes a Makefile, so on macOS and Linux `make viewer` opens the viewer
from a terminal. It uses the project's own `.venv` when there is one. Windows has no `make`, so use
the launcher there.

For a repo that already has its own layout, run `dantron-etl init` in its top folder. It writes the
same launchers and VS Code task, an `etl-project.yaml` with no example pipeline, and a Makefile.
When the repo already has a Makefile, it adds a `viewer` target to the end of it instead, unless
there is one already. It also adds the runs folder to `.gitignore`: saved runs are copies of the
data, so they must not be committed. It writes only what is missing and never changes a line that
is already there, so running it twice is safe. It prints what it wrote, what it added to and what it
left alone.

## The viewer and your network

The viewer listens on `127.0.0.1`, so only your computer can reach it. It refuses a request whose
address is not this computer, and a run can only be started from a page the viewer itself served.
The same goes for **Open location**, which shows a file a step names in your file manager: the page
says which step and setting, never a path, so the viewer opens only files your pipelines name.
`--host 0.0.0.0` opens it to your network, and then anyone who can reach it can read every row and
start real runs of pipelines, chains and the project's actions.
Inside a dev container, leave the host alone: VS Code forwards the port for you.

## Saving a run from your own script

A project's own script can run a pipeline itself (for example, to compare it with another system
first) and still let the viewer show the run, with `save_run`:

```python
from dantron_etl import StepFailedError, run_pipeline
from dantron_etl.viewer import save_run
from dantron_etl.viewer.project import find_project, load_entry

project = find_project(__file__)
spec = load_entry(project, project.pipelines["sales"])
try:
    save_run(project, "sales", spec, run_pipeline(spec, base_dir=project.root))
except StepFailedError as failure:
    save_run(project, "sales", spec, failure.trace, failure=failure)
```

## Every command's help

This is the text each command prints with `--help`.

<!-- help: generated by docs/_build/generate.py; do not edit by hand -->

### `dantron-etl`

```text
usage: dantron-etl [-h] [--version] <command> ...

Build, check, run and look at data pipelines written as YAML files.

options:
  -h, --help       show this help message and exit
  --version        show program's version number and exit

commands:
  <command>
    view           Open the viewer for the project you are in.
    run            Run a pipeline, or a chain of pipelines.
    chain          Write a first chain file from what your pipelines read and write.
    prefect        Write a Prefect flow and deployment for a chain or a pipeline.
    check          Check a pipeline file without running it.
    tools          List every tool, grouped by what it does.
    help           Show everything about one tool.
    functions      List the functions a [column] expression may use.
    manual         Print the manual an AI agent reads before it builds a pipeline.
    catalog        Write the tool catalog as a page you can open in a browser.
    migrate        Rewrite older pipeline files in the current tool and setting names.
    repair-pivots  Find and repair workbooks whose pivot tables read another pivot cache's rows.
    new            Make a new project folder with a working example.
    init           Add the viewer's settings and launchers to a repo you already have.

Start here:  dantron-etl new my-project   then   cd my-project   then   dantron-etl view
Help on one command:  dantron-etl <command> --help
AI agents: read the manual before you build a pipeline:  dantron-etl manual
```

### `dantron-etl new`

```text
usage: dantron-etl new [-h] folder

Make a new project folder with a working example.

Writes a settings file, an example pipeline with its data, launchers that open the viewer
with a double-click, and AGENTS.md and CLAUDE.md, which send an AI agent to the manual.
The folder must be new or empty.

positional arguments:
  folder      the folder to make

options:
  -h, --help  show this help message and exit

Example:
  dantron-etl new my-project
```

### `dantron-etl init`

```text
usage: dantron-etl init [-h] [folder]

Add the viewer's settings and launchers to a repo you already have.

Writes etl-project.yaml, the launchers and the VS Code task when they are missing, adds a
'viewer' target to the Makefile, and makes .gitignore leave out saved runs and a .env beside it.
With a .env there, the etl-project.yaml it writes names it as env_file. It writes AGENTS.md
and CLAUDE.md, or adds a section to the ones there, so an AI agent reads the manual first.
It never overwrites a file, so running it again changes nothing.

positional arguments:
  folder      the repo's folder (default: the folder you are in)

options:
  -h, --help  show this help message and exit

Example:
  dantron-etl init
```

### `dantron-etl view`

```text
usage: dantron-etl view [-h] [--port PORT] [--host HOST] [--no-browser] [--run FOLDER_OR_ADDRESS]
                        [--no-env-file]

Open the viewer for the project you are in.

Finds the project from the folder you are in, starts the viewer and opens it in your browser.
The viewer lists every pipeline. From there you can run a preview and look at every step's rows.
It keeps running until you press ctrl-c. If it is already running for this project, it is
opened again instead of starting a second one.

With --run, it opens one saved run, wherever it is kept: its folder, or its address in storage
such as s3://bucket/etl-runs/orders/<run id>, as the run reported when it was saved. That needs
no project: only a sign-in to the storage, when the run is kept there.

options:
  -h, --help            show this help message and exit
  --port PORT           the port to use (default 8899)
  --host HOST           the address to listen on (default 127.0.0.1, this computer only)
  --no-browser          do not open the browser; just print the address
  --run FOLDER_OR_ADDRESS
                        open this one saved run: its folder, or its address in storage
  --no-env-file         do not read the env file etl-project.yaml names: the environment is
                        already set, as in CI

Example:
  dantron-etl view
```

### `dantron-etl run`

```text
usage: dantron-etl run [-h] [--write] [--yes] [--set NAME=VALUE] [--from PIPELINE]
                       [--until PIPELINE] [--as-of YYYY-MM-DD] [--no-env-file]
                       pipeline

Run a pipeline, or a chain of pipelines.

A pipeline runs as a preview by default: every step runs except the ones that write files or
tables, and the steps after them. Nothing is written. The run is saved so the viewer can show it.
With --write, it lists everything the run will write and asks you to type the pipeline's
name before it goes ahead.

A chain is checked and its order printed by default; nothing runs. With --write, it lists what
every pipeline in it will write, asks you to type the chain's name, and runs them for real,
side by side where the order allows. --set, --from and --until are for chains only.

When a run finishes, the lines its show_message steps show are printed last.

positional arguments:
  pipeline            the pipeline's or chain's name, or the path to a pipeline's .yaml file

options:
  -h, --help          show this help message and exit
  --write             run every step, including the ones that write
  --yes               with --write, do not ask for the name
  --set NAME=VALUE    a chain: change a parameter for this run
  --from PIPELINE     a chain: run this pipeline and every one after it
  --until PIPELINE    a chain: run this pipeline and every one before it
  --as-of YYYY-MM-DD  the date today() gives, to repeat a past run; left out, today in the
                      project's time_zone
  --no-env-file       do not read the env file etl-project.yaml names: the environment is already
                      set, as in CI

Example:
  dantron-etl run weekly_report --write --set week=2026-W48
```

### `dantron-etl check`

```text
usage: dantron-etl check [-h] [--set NAME=VALUE] [--as-of YYYY-MM-DD] [--rules FILE]
                         [--no-env-file]
                         file

Check a pipeline file without running it.

Loads the file the way a run would and prints every problem found: a misspelt tool, a
missing setting, a rule with no value, a step whose rows nothing uses. Prints 'ok' when
there is none. Nothing is read from your data and nothing is written.

positional arguments:
  file                the pipeline file to check, or a chain file

options:
  -h, --help          show this help message and exit
  --set NAME=VALUE    a chain: check it with this parameter value, as a run given it would load
  --as-of YYYY-MM-DD  a chain: the date today() gives while checking it
  --rules FILE        a YAML file of rule values, for a file that is not one of this project's
                      pipelines
  --no-env-file       do not read the env file etl-project.yaml names: the environment is already
                      set, as in CI

Example:
  dantron-etl check pipelines/example.yaml
```

### `dantron-etl chain`

```text
usage: dantron-etl chain [-h] suggest ...

Write a first chain file from what your pipelines read and write.

'chain suggest NAME' writes chains/NAME.yaml. Each pipeline is set to run after the pipelines
that write a file or table it reads. Name the pipelines to put in it, or leave them out for
every pipeline in the project. Check the file before you run it.

options:
  -h, --help  show this help message and exit

what to do:
  suggest
    suggest   write a first chain file

Example:
  dantron-etl chain suggest weekly_report load_sources clean_loans loans_by_branch --set week=2026-W47
```

### `dantron-etl chain suggest`

```text
usage: dantron-etl chain suggest [-h] [--set NAME=VALUE] [--print] [--no-env-file]
                                 name [pipelines ...]

positional arguments:
  name              the chain's name: the file is chains/NAME.yaml
  pipelines         the pipelines to put in it (default: all of them)

options:
  -h, --help        show this help message and exit
  --set NAME=VALUE  a parameter of the chain, handed to every pipeline that uses ${rules.NAME}
  --print           print the file instead of writing it
  --no-env-file     do not read the env file etl-project.yaml names: the environment is already
                    set, as in CI
```

### `dantron-etl prefect`

```text
usage: dantron-etl prefect [-h] [--pool {process,docker,kubernetes,managed,ecs,cloud-run,aci}]
                           [--repository GIT_URL] [--overwrite] [--no-env-file]
                           name

Write a Prefect flow and deployment for a chain or a pipeline.

Writes NAME_flow.py and prefect.yaml into the project folder. The flow runs the chain, one task
per pipeline, or the one pipeline, for real, and each task posts a short report to Prefect with
the command that opens its run in the viewer. prefect.yaml deploys it to a work pool of the kind
--pool names, and lists, by name only, the environment variables the pipelines read. Both files
are yours to change. A file already there is never replaced unless you give --overwrite.
The library itself never needs Prefect: install it where the flow runs.

positional arguments:
  name                  the chain's or pipeline's name

options:
  -h, --help            show this help message and exit
  --pool {process,docker,kubernetes,managed,ecs,cloud-run,aci}
                        the kind of work pool it runs on (default process: a worker on a machine
                        of your own)
  --repository GIT_URL  the git address the flow's code is cloned from
  --overwrite           replace NAME_flow.py and prefect.yaml if they are there
  --no-env-file         do not read the env file etl-project.yaml names: the environment is
                        already set, as in CI

Example:
  dantron-etl prefect weekly_report --pool docker --repository https://github.com/team/reports.git
```

### `dantron-etl tools`

```text
usage: dantron-etl tools [-h]

List every tool, grouped by what it does.

One line per tool. Use the help command for everything about one tool.

options:
  -h, --help  show this help message and exit

Example:
  dantron-etl tools
```

### `dantron-etl help`

```text
usage: dantron-etl help [-h] tool

Show everything about one tool.

What the tool does, what it reads and gives, every setting, and a worked example
with settings you can paste into a pipeline file.

positional arguments:
  tool        the tool's name, as the tools command lists it

options:
  -h, --help  show this help message and exit

Example:
  dantron-etl help join
```

### `dantron-etl functions`

```text
usage: dantron-etl functions [-h]

List the functions a [column] expression may use.

Each function with what it gives and one example.

options:
  -h, --help  show this help message and exit

Example:
  dantron-etl functions
```

### `dantron-etl catalog`

```text
usage: dantron-etl catalog [-h] [--out DIR]

Write the tool catalog as a page you can open in a browser.

Writes tool_catalog.html and tool_catalog.json. By default they go in the project's
output_files folder, or in the folder you are in when it is not inside a project.

options:
  -h, --help  show this help message and exit
  --out DIR   the folder to write into

Example:
  dantron-etl catalog --out catalog
```

### `dantron-etl migrate`

```text
usage: python -m dantron_etl.migrate [-h] [--write] [--port-map PATH] paths [paths ...]

Rewrite pipeline and rules files written before the renames, in the new names.

positional arguments:
  paths            files, or folders holding *.yaml and *.yml files

options:
  -h, --help       show this help message and exit
  --write          change the files; without it, only report
  --port-map PATH  also write the renamed output ports to PATH as JSON
```

### `dantron-etl repair-pivots`

```text
usage: dantron-etl repair-pivots [-h] (--check | --out DIR | --in-place) [--overwrite]
                                 [--rebuild-on-open]
                                 PATH [PATH ...]

Find and repair workbooks whose pivot tables read another pivot cache's rows.

openpyxl, when it saves a workbook of several pivot caches, links every cache to the first
cache's rows. Excel then asks to repair the file, or shows a pivot built on the wrong rows
until it is refreshed. --check lists the workbooks affected and changes nothing. Otherwise each
one affected is repaired, into the --out folder or in place with --in-place. Only the links
change; every other part of the file is copied as it was. A workbook whose rows cannot be
matched to their cache for certain is named and left alone.

When a cache's own rows are no longer in the file at all, --rebuild-on-open sets that cache
to be rebuilt from its tab when the file is next opened in a spreadsheet: it keeps no rows,
and the part that held them is removed if nothing else reads it. Until a spreadsheet opens
and refreshes it, the pivot's cells keep their last values, and a program that reads the file
without a spreadsheet sees those. A cache reading another workbook or a connection cannot be
rebuilt this way, and a file where a cache's rows could be in two places is still refused.
With --check it lists what it would do and changes nothing.

Parts of rows that are byte-for-byte copies of one another cannot show which cache each
belongs to. Only the lowest-numbered copy is matched, and only to the cache of its number;
any other cache whose rows are such a copy is reported as 'cannot be repaired without
--rebuild-on-open'.

A folder is searched for .xlsx and .xlsm files, in its subfolders too. A copy written to --out
keeps its name, and its subfolder below the folder named.

Exits with 0 when no workbook is affected (with --check) or every one was repaired, 1 when one
is affected (with --check) or could not be repaired, and 2 when a file cannot be read.

positional arguments:
  PATH               workbooks, or folders to search for them

options:
  -h, --help         show this help message and exit
  --check            only list the workbooks affected; change nothing
  --out DIR          write a repaired copy of each workbook affected into this folder
  --in-place         replace each workbook affected with its repaired copy
  --overwrite        with --out, replace a copy already in the folder
  --rebuild-on-open  set a cache whose own rows are no longer in the file to rebuild from its tab
                     when the file is opened

Example:
  dantron-etl repair-pivots --check reports
  dantron-etl repair-pivots reports --out repaired
  dantron-etl repair-pivots --check --rebuild-on-open reports
```

<!-- help: end -->

# CLAUDE.md

## What this repo is

A library of generic data transformation **tools**. A pipeline is a YAML file that names tools and
configures them. Nobody writes transformation code. A run leaves evidence: every step's output can
be opened and read.

The whole point is one question: *"why is this number what it is?"* The answer has to name a
step, show the rows that went in and came out, and let a non-developer look. Everything in this
repo serves that.

The library is client-neutral. It ships into other people's repositories, and those people have
never heard of the data it was first built against.

## Read these first

| file | what it is for |
|---|---|
| `src/dantron_etl/MANUAL.md` | **How to use the tools to build a pipeline.** Written for agents. Ships inside the package. A test checks it names every tool, every category and every expression function, and states the right tool count. Treat it as authoritative. |
| `README.md` | The public face: what it is, a quick start that runs, the ideas worth knowing, links. |
| `docs/` | The documentation for people: quickstart, concepts, the pipeline file, expressions, one page per tool, cookbook, checking, the command, upgrading. `docs/design/` holds the reasoning behind decisions. |
| `CONTRIBUTING.md` | Setup, tests, the rules for adding a tool, a function or a rename, and what a pull request is held to. |
| `CHANGELOG.md` | What changed in each release, for users. |
| this file | How to **build and change the library itself**, and the rules behind it. |

This file does not repeat the manual. If a question is about writing a pipeline, the answer is in
the manual.

## Commands

```bash
uv sync --extra dev                         # set up from uv.lock. Plain `uv sync` leaves out pytest and ruff
.venv/bin/pytest tests/ -q                  # about 4,900 tests, about a minute and a half (pyproject puts src/ on the path)
.venv/bin/pytest tests/tools/test_join.py -q   # one tool's tests; one area is tests/core, tests/expr, tests/tools ...
.venv/bin/ruff check src tests docs/_build  # lint. This is the gate
.venv/bin/python docs/_build/generate.py    # rewrite the generated docs pages; a test fails while they are stale
.venv/bin/dantron-etl view                   # the viewer for this checkout's pipelines (pipelines/fixture.yaml); `make viewer` too
.venv/bin/dantron-etl run fixture            # preview the fixture flow and save the run; --write for a real run
.venv/bin/dantron-etl run <chain>            # check a chain in chains/ and print its plan; --write runs it
.venv/bin/dantron-etl catalog                # writes output_files/tool_catalog.{html,json}
.venv/bin/dantron-etl help join              # one tool in plain text
```

The tests are laid out by area: `core/` (the contract, config, registry, loader, runner, trace,
focus, preview, paths, database plumbing), `expr/`, `tools/` (one file per tool, named after it),
`viewer/` (the page, the project, runs, the server and the command), `chains/` (chain files, the
hand-off check, running, suggest, the chain page and the command), `package/` (what ships: the client-neutral boundary, the sdist, the generated docs pages, the
vocabulary snapshot, the documentation examples) and `flows/` (end-to-end flows and property checks).
Shared fixtures are in `tests/conftest.py`, data files in `tests/fixtures/`. Test file names must
be unique across folders: there is no `__init__.py`, so pytest imports each file by its name alone.

The `Makefile` holds shortcuts for all of these (`make` lists them): `make test`, `make test-all`
(starts the test Postgres too), `make check p=<file>`, `make run p=<name>`, `make view` (or `make viewer`),
`make docs`, `make build`. Each runs one command, so on Windows, which has no `make`, the command
itself is what to run. Keep it that way: logic goes in Python, where it is tested and runs on both
systems.

A project is a folder with `pipelines/*.yaml` in it, and optionally `etl-project.yaml` saying where
each pipeline's rules come from and which column to follow (README, "The project settings file").
This checkout is one: `fixture` is the worked example, with its settings in
`pipelines/fixture/settings.yaml`. The command never reshapes data: it runs the flow, saves what the
run produced, and draws it.

The version number is written once, as `__version__` in `src/dantron_etl/__init__.py`;
`pyproject.toml` reads it from there. The versions of dependencies are fixed in `uv.lock`, which is
committed. Keep it that way: without it, a fresh
checkout resolves the newest of everything, and once that meant polars 2.x (40 failing tests) and a
ruff with new default rules (147 lint findings). `pyproject.toml` caps polars below 2 and pins ruff
exactly for the same reason. Moving either one is a deliberate change: raise the bound, fix what
breaks, run `uv lock`, and commit the lock with the fix.

About 50 tests need Postgres. They read a DSN from `DANTRON_TEST_POSTGRES` and **skip** without
it, so a checkout with no database still runs everything else. If you change `read_table`,
`write_table`, `publish_tables` or `db.py`, set it and run them. `compose.yaml` holds a throwaway
server for exactly this, on port 5434 so it misses any other Postgres on the machine:

```bash
uv sync --extra dev --extra postgres        # the drivers those tests use
docker compose up -d --wait                 # data is in memory, gone on `docker compose down`
export DANTRON_TEST_POSTGRES=postgresql://etl_test:etl_test@localhost:5434/etl_test
```

Never point `DANTRON_TEST_POSTGRES` at a server holding real data. The tests stay inside schemas of
their own, but a test server is the place to find out they do not.

The `gs://` and `az://` tests work the same way against the two emulators the same `compose.yaml`
starts (fake-gcs-server and Azurite), and skip without `DANTRON_TEST_GCS` and `DANTRON_TEST_AZURITE`.
CONTRIBUTING.md gives the values. If you change `storage/`, set them and run those tests.

`ruff format` is not applied across the repo. Do not reformat files you are not otherwise changing.

**Check which copy you are importing.** A consumer may have this checkout installed in editable
mode, and a test run from inside another environment can import a different copy of the package
than the one you are editing. If anything looks impossible, run
`.venv/bin/python -c "import dantron_etl; print(dantron_etl.__file__)"`.

## How the library is laid out

| module | what it owns |
|---|---|
| `__init__.py` | The public API for running a flow: `read_pipeline`, `load_pipeline`, `run_pipeline`, `Pipeline`, `Step`, `PortRef`, `PipelineTrace`, `StepEvent`, `CachedFrame`, the focus names, `REGISTRY`, `get_tool`, `COLUMN_TYPES`, `project_root`, and the errors. |
| `authoring.py` | Everything a tool author needs, gathered from the modules below. Every file in `tools/` imports from here and nowhere else in the core. |
| `errors.py` | The error family. Everything descends from `ToolError`. |
| `config.py` | `ConfigField`, the template a tool's settings are checked against, default filling, and finding the expressions a configuration holds. |
| `ports.py` | `Ports`, the named-frame envelope a step reads and returns. |
| `status.py` | Per-row status: its shape and the helpers that build one. |
| `contract.py` | The `Tool` protocol, the optional `DerivesInputPorts` and `DerivesColumnReferences` members, `ToolHelp`, `WorkedExample`, the categories, and asking which ports and columns a step reads. |
| `boundary.py` | `run_tool`, the boundary every call to a tool goes through. |
| `frame_checks.py` | The helpers a tool calls to check its configuration against the frames it was given (`require_columns`, `compile_for`, `check_output_column` ...). |
| `registry.py` | `ToolRegistry`, the shipped `REGISTRY`, and `get_tool`. |
| `example_world.py` | The scratch directory, temporary environment and in-memory database a worked example runs in. |
| `conformance.py` | `check_tool` and `check_registry`: every catalog rule, and every worked example run and compared. |
| `expr/` | The bracket expression language. Parsed with `ast`, checked against a whitelist, compiled to a polars expression. Never `eval`. One module per job; the package docstring lists them. Every function is defined once, in `expr/functions.py`. |
| `spec.py` | What a loaded flow is: `Pipeline`, `Step`, `PortRef`, `Lane`, `Container`, the walk order, the fingerprint. |
| `rules.py` | Resolving `${rules.*}` references in a step's configuration. |
| `renames.py` | The one table of names retired in a release and what each is now called. The loader's refusals and the migration read it. |
| `migrate.py` | `python -m dantron_etl.migrate`: rewrites old pipeline and rules files to the current names by editing their text, so comments and layout survive. |
| `repair_pivots.py` | `dantron-etl repair-pivots`: relinks each pivot cache in an existing .xlsx to its own records part, which openpyxl's save (and this library before 0.20.3) linked to the first cache's. Edits only the links, byte for byte otherwise; never through openpyxl; refuses what it cannot match for certain. `--rebuild-on-open` sets a cache whose rows are gone to rebuild from its tab when the file is opened. |
| `loader.py` | `read_pipeline` and `load_pipeline`. Every refusal that can happen before a frame exists: duplicate ids, unknown tools, bad edges, cycles, bad config, unresolved `${rules.*}`, dead-end steps, bad containers. |
| `walk.py` | Works out a run before it starts: which steps `until=` and `cached=` leave to walk, the frames handed in, and when each frame can be freed. |
| `trace.py` | What a run leaves behind: `StepEvent`, `PipelineTrace`, `CachedFrame`, and the failures that carry a partial trace. |
| `runner.py` | `run_pipeline`. One frame per port, one event per step, a trace you can read afterwards. `until=` runs part of a flow, `cached=` resumes from earlier frames, `retain=` chooses memory over inspectability. |
| `focus.py` | Narrows a finished run to one entity so a wrong figure can be followed step by step. Reads the run; never re-runs it. |
| `preview.py` | Serves a run's ports a window at a time, so a page can search all the rows, not only the drawn ones. |
| `db.py` | An environment variable name in, an open connection out. Drivers picked by URI scheme and imported lazily. The table helpers the table tools share. |
| `paths.py` | `project_root(__file__)`. Where the caller's project is, or a refusal. |
| `column_types.py` | The type names a flow may write (`String`, `Float64`, `Date` ...). |
| `tools/*.py` | One tool per file. Each registers itself at the bottom: `REGISTRY.register(Filter())`. `tools/__init__.py` imports every module it finds, so `import dantron_etl` fills the catalog. A module whose name starts with `_` is a helper, not a tool, and is skipped: `_spreadsheet.py` holds what a cell and a tab can hold, and `_workbook_*.py` hold the parts of `write_excel`. |
| `catalog.py` | The tool catalog as data (`catalog()`), and as text for a terminal (`describe`, `tools_text`, `functions_text`). |
| `cli.py`, `__main__.py` | The `dantron-etl` command. Standard-library `argparse`; each subcommand imports what it needs when it runs. |
| `chains/` | Not imported by `import dantron_etl`. Several pipelines run in order. `chain_file.py` reads a chain file; `handoffs.py` works out the files and tables a loaded pipeline reads and writes; `plan.py` (`load_chain`) loads every pipeline with the chain's parameters and refuses an order that disagrees with those hand-offs; `running.py` runs a checked chain (each pipeline in its own process, at most `max_parallel` at once) and saves the chain's run; `run_lock.py` lets one real run per chain and values go at a time; `suggest.py` writes a first chain file. It never imports an orchestrator: docs/chains.md has the Prefect recipe. |
| `storage/` | Where files and saved runs live when they are not on this computer: an address such as `s3://bucket/key`. `backend.py` holds the `Backend` protocol every service meets; each service is one module (`s3.py`, `gcs.py`, `azure_blob.py`), registered in `storage/__init__.py`. The file tools and the saved runs both go through it, so a new service serves both. Each service's own library is imported only inside it. |
| `scheduling/` | Not imported by `import dantron_etl`, and never imports a scheduler. `task.py` runs one pipeline for real as a scheduler's task (`run_task`, `run_alone`) and tells how it went in markdown, ending with the `view --run` line; `needs.py` lists the environment variables and extras a loaded pipeline needs; `prefect_files.py` is `dantron-etl prefect`, writing `<name>_flow.py` and `prefect.yaml` from `prefect_templates/` (text, never `.py`, so the package's name and Prefect's imports stay out of its source). |
| `viewer/` | Not imported by `import dantron_etl`. `project.py` finds a project and its pipelines and chains (`etl-project.yaml`); `runs.py` runs one as a preview or for real and saves it safely (`save_run` saves a run a project's own script made); `server.py` is the local viewer; `render.py`, `layout.py` and `assets.py` draw a run's page from `templates/` and `static/`; `chain_page.py` draws a chain as a graph with its parameter form, and `chain_web.py` checks and runs it from the page; `actions.py` reads a project's `actions:` and runs one (a project's own script, never through a shell), and `action_web.py` is its page and its run in progress; `catalog_page.py` draws the catalog; `scaffold.py`, `scaffold/` and `init_files/` are `dantron-etl new` and `dantron-etl init`. They render and run; they never transform data. |
| `pipelines/fixture.yaml` | A small neutral flow used to prove load, run, focus and render end to end. |

The counts in `MANUAL.md` and `README.md` are test-checked. Counts in docstrings are not: leave
them out. The pages under `docs/tools/`, the function table in `docs/expressions.md`, the key tables
in `docs/pipeline-file.md` and `docs/actions.md`, the rename table in `docs/upgrading.md` and the help in
`docs/command.md` are generated by `docs/_build/generate.py`. Never edit them by hand.

## The rules

These are not style preferences. Each one was learned by getting it wrong.

### The library stays client-neutral

- **Nothing in this repository may identify a client**, even while it is private: not code,
  docstrings, comments, examples, tests, test data, docs, workflows, file names, commit messages,
  branch names or tag names. Write "a client", "a revenue flow" or "a client's ledger", never the
  name or its systems.
- The words that would identify a client are not in the repository either, because the list would
  name them. `tests/package/test_boundary.py` reads them from `.forbidden-terms` at the top of the
  checkout (git ignores it; one word per line, `#` for comments) or from `ETL_FORBIDDEN_TERMS`
  (comma-separated), and checks every tracked file. With neither it skips and says so. If you work
  in a checkout without the file, ask the owner for it before committing. CONTRIBUTING.md explains
  it in neutral words.
- No import of a client package, an orchestrator, or pandas. The generic names are in the boundary
  test; a client's package name comes from the same local list. The test imports every module in a
  clean interpreter to prove it, and scans the source and the tests for imports at any depth.
- The package's own name never appears in a `.py` file under `src/`, which is why imports are
  relative. Documents may name it.

### A new tool is a last resort

The rule that matters most. Manual §2 and §8 have the full argument. In short:

- During the first real pipeline, three capabilities were declared missing. Each one was **two
  existing tools in sequence.** One of them had already been built, with 60 tests, before that was
  noticed. It was thrown away.
- The mistake is always the same: ask "does one tool do this?", correctly answer no, and stop.
  Try two tools. Then three. Ask whether the *frame* is the problem: a "fill the blanks" request was
  really "the rows do not exist yet".
- **A tool reshapes the frame. An expression function computes one column.** If it is one column
  out, it is a function in `expr/functions.py`, not a tool.
- **Extend the language by whitelisting a function, never by adding syntax.** No user-defined
  functions, no attribute access, no subscripts, no lambdas. That refusal is a security boundary:
  a pipeline file is edited by people who are not developers.
- No custom tools, ever. Every tool must be generic and reusable on another client's data. A tool
  that exists for one report is a bug.
- A tool added is maintained forever and ships to every consumer. When unsure, raise it as a
  question with a worked example, not as a plan.

### No script reshapes data

Scripts may run a pipeline, compare its output, and render a page. They may never transform the
data. A figure produced outside a step has no configuration anyone can read, no place on the drawn
page, and none of the boundary's checks. If a script needs to reshape something, the library is
missing a capability, and that is a tool or a function to add.

### Refuse early, by name, on the schema

- If a configuration cannot work on a frame's *shape*, refuse it whether the frame has rows or not.
  A million rows and zero rows must be refused the same way.
- Every refusal names the field, the column, what it held, and what was asked of it.
- Never fail quietly. A value that matches nothing while reporting success is the worst outcome
  this library can produce. Most of the code exists to turn those into named refusals.
- Refusals come before side effects. Nothing may be refused after a step has already written
  somewhere.

### Each tool follows the SQL operation it is named after

That is how null handling is decided, and why there is no shared "null mode" setting. `join`
follows `=`, so a null key pairs with nothing. `group_by` follows `GROUP BY` and `remove_duplicates`
follows `DISTINCT`, so two nulls are one group. `sum` over all-null values is null, not zero. A
new tool states which operation it mirrors, in its `help().notes`.

### A guarantee in prose is not a guarantee

This project's most repeated lesson. Every rule that lived only in a docstring was found broken
somewhere once it was finally measured. If a docstring or a note claims something, a test must
fail when it stops being true.

- Every `WorkedExample` is **executed** by the conformance check and compared with its stated
  output. That is what makes the generated catalog trustworthy. There is no exemption; a tool that
  needs a database writes its example against in-memory SQLite.
- The catalog is generated from the registry. Never write tool documentation by hand anywhere else.

### Other standing rules

- **Do not mutate an input frame.** The boundary hands each tool a copy of its inputs, so a change
  cannot leak, and refuses a change to the copy's columns or row count.
- **Vectorised only.** No row-by-row Python inside a tool. (`format_number`, `uuid5` and the
  `json_to_rows` tool are the known per-row exceptions, documented as such.)
- **Import polars and the standard library at module level, nothing else.** YAML, openpyxl and
  database drivers are imported inside the function that needs them. Every module-level import is
  one that every consumer is forced to carry. That is also why `preview.py` uses `json`, not
  `orjson`.
- **Never find the project root from the library's own `__file__`.** Installed, that path is
  inside site-packages, and it fails silently by returning a real but wrong directory. Callers pass
  their own `__file__` to `project_root()`.
- **Config names an environment variable, never a credential.** A pipeline file must be safe to
  commit and to hand to another client as a template.
- **Enum values must survive YAML.** Never `yes`, `no`, `on`, `off`, `true`, `null` or anything
  else YAML rewrites. `check_tool` refuses them.

## How to work in this repo

### Test the mirror case, then run the mutation

Across several build cycles, every serious gap a review found had one shape: **a rule tested on one
side and not its mirror.** The type rule tested when written first, not when written second. The
single-output step cached, not the multi-output one. The non-empty frame, not the empty one. The
symmetric case is the one the author did not picture, and it is where wrong numbers live.

So before calling a change done: for each rule, name the mirror case and check it is tested. Then
break the code on purpose and confirm a test goes red. Reasoning about coverage is not the same as
running the mutation.

For the page builders, assert a **property** of the output, not that a string appears in it. Eleven
mutations once survived because `assert "while (" in body` passes for a loop that does nothing.

### Review rounds

The library was built test-first, a cycle at a time. When an adversarial review round is used, run **one** round,
and act only on findings where a reader would see a wrong figure or wrong information. Coverage gaps
in code that is already correct go into the next round's brief, not into a loop. Zero rounds is not
the setting either: one round once found that the entire feature being built could be replaced by a
constant with every test still green.

### Write plainly

Docstrings, `description`, `notes`, `why`, docs and commit messages are read by finance people and
by developers at other clients. Say what the thing does first, in one plain sentence. Then how to
use it. Then, only if a reader would otherwise get it wrong, the one rule that matters. Short
sentences, one idea each, everyday words. History, rejected alternatives and long justifications
go in a short note under `docs/design/`, linked from the code with one line
(`# Why: docs/design/<topic>.md#<anchor>`). Manual §4b has the full rules and a worked
before-and-after.

### The owner

- Not a career developer. The reference point is Alteryx, where every transform is a box you open,
  inspect and edit. Explain in plain terms, and frame decisions by their effect on figures.
- **Confirm before building.** Discuss a plan and get agreement before writing code.
- A diagram or a read-only view is not a deliverable. Tooling must let the owner *act*: either edit
  in the tool and have it change the real file, or point at the exact file and line to change.
- Commit only when asked. Push only when asked.

## Changing the library

### Adding an expression function

Each function is defined once, in the function table (`DEFINITIONS` in `expr/functions.py`). To add one:

1. Write the function that builds its column from the arguments.
2. Add one entry to the table: the name, the arguments in order and what each must hold, the
   family and type of the result, the builder, a one-line summary and an example.
   `ALLOWED_FUNCTIONS`, the arity check and the result types are all read from the entry, and a
   test refuses an entry with a part missing.
3. Write its tests. The tests from the commit that added `uuid5` (`f22c8a3`) are a good template.
4. Add it to `MANUAL.md` §4.2. A test checks the manual lists every function.
5. Run `docs/_build/generate.py` so `docs/expressions.md` lists it.

### Adding a tool

Only after the questions in manual §2 have been answered in writing. Then the contract in manual
§8.2. `tools/filter.py` is the smallest complete example to copy the shape from. A tool imports
everything it needs from `authoring.py`. Checklist:

1. One file in `tools/`, registering itself at the bottom.
2. Every config field typed and described, required or defaulted.
3. `help()` with at least one worked example, the rulings in `notes`, and per-field help.
4. `validate_config` for cross-field rules only. `validate_inputs` for anything answerable from the
   schema.
5. Tests for the tool, including the mirror cases above.
6. Add it to the table in `MANUAL.md` §3.1 and in `README.md`, **and update the count** in both.
7. Run `docs/_build/generate.py`, and look at the tool's page in `docs/tools/` and in the catalog.
8. Give it an icon of its own in `viewer/icons.py` (`_BY_TOOL`). A test refuses a shipped tool
   without one, or two tools sharing one.

A tool whose input ports depend on its configuration (like `write_excel`, one port per sheet)
implements `input_ports_for` and leaves `input_ports` empty. Never both. See `DerivesInputPorts`.

A tool whose brackets are not all input column names (like `multi_row_formula`'s `[Row-1:amount]`)
implements `column_references`, so the runner checks the columns it really reads. See
`DerivesColumnReferences`.

### Renaming something a pipeline file says

A tool, setting, port, value or function name is a promise to every pipeline. A rename goes through
`src/dantron_etl/renames.py`: add the old and new name there, and the loader refuses the old name
with the new one, `dantron-etl migrate` rewrites old files, and the upgrade page's table follows
after `docs/_build/generate.py`. Update the vocabulary snapshot, `tests/fixtures/vocabulary.json`,
in the same commit: its test fails on any change to a name a pipeline can write. Add a line to
`CHANGELOG.md`.

### Changing an existing tool

Consumers' pipeline files depend on the exact field names, port names and behaviours. Renaming a
field or a port, or changing what a tool does with nulls or empty frames, breaks someone's flow at
load or, worse, changes their figures quietly. Treat those as breaking changes and say so in the
commit message.

## Consumers

The first real consumer is a client's revenue flow of several hundred steps. Almost every rule in
this file and in the manual was learned building it. A consumer may install a local checkout of
this repo in **editable mode**, and then a change here is live in that consumer's next run, before
anything is committed. That flow compares every stage against an independent implementation to the
cent. It is the best integration test this library has: after a change to a tool's behaviour, it
is worth running there before calling the change done.

Lessons from that consumer that belong to the library:

- **Publishing many tables together** is `publish_tables`: one transaction, all or nothing. It
  compares the frame's columns with the table's and refuses a mismatch in **both** directions. A
  column added to a table by hand and not to the flow stopped every publish for twelve days, and
  nothing reported it because the refusal was correct. A consumer needs its own freshness alert.
- **A cache fingerprint covers the file, never the data.** A cached port taken before the sources
  were reloaded resumes over yesterday's figures with a clean-looking run. Manual §7b.
- **A tab the flow stopped writing used to linger in the pack.** `write_excel` once wrote into the
  file already at `path`, so a removed tab stayed until someone deleted the file. It now builds the
  workbook from its template, or from nothing, and never reads the file at `path`.
- **A dead-end step is refused at load**, so removing an output orphans its whole upstream chain one
  refusal at a time. Dropping six report tabs from that flow took 74 steps with them. Work out the
  whole chain from the wiring first rather than deleting step by step.

## Where this is going

The goal is a composable block library with a conformance test battery, reused across clients and
across kinds of work: raw-to-clean loads, transformations, report building. The same tools, the
same layout per tool, the same tests, so the second pipeline costs almost nothing to read.

The viewer follows one layout: a canvas generated from the pipeline file and never authored in, a
configuration panel per step, and a searchable data grid. The dependency runs one way: the viewer
reads pipelines; a pipeline never imports the viewer. A framework proven against one consumer is not
yet proven; a second, unrelated pipeline is the real test of every abstraction here.

## Git

- `develop` is the working branch. Work happens on `feature/<name>` and merges into `develop` with
  `--no-ff`, titled `Merge feature/<name> into develop`. `main` trails `develop`.
- `develop` is also GitHub's default branch, so a pull request targets it unless told otherwise.
- Branch and tag names are client-neutral, like everything else here.
- Commit titles are plain sentences that say what changed for the reader ("Publish a set of related
  tables, all of them or none of them"). The body explains why, in plain prose.

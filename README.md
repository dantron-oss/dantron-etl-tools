# dantron-etl-tools

A library of tested data tools that AI agents build pipelines from, so they don't write new code
every time.

When an AI agent writes your data pipelines in code, each change can be hundreds or thousands of new
lines. Few people read them all. So it is hard to tell whether the agent stayed consistent with last
week's work, reused what was already there or wrote a second copy, or opened a new security hole.
The more you build this way, the harder the repo is to keep straight.

This library takes new code out of that loop. It is a fixed set of tested tools: read a file,
filter, join, total, write a workbook. An agent, or a person, builds a pipeline by writing a YAML file
that names the tools and sets them up. No new code is written to change the data.

**Learn it once, not on every change.** You learn the tools and how a pipeline file is laid out once.
After that, each change is a few lines of YAML you can read in a minute: which step, which setting,
and a sentence saying why.

**Fast, tested and safe.** The tools run on [polars](https://pola.rs), a fast table engine written in
Rust. They have been refined over many real pipelines, and the test suite runs every worked example
in their documentation. Formulas are checked against a fixed list of functions and never run as code.
A pipeline file names an environment variable, never a password. A pipeline cannot do anything the
tools do not.

**You can see what it did.** Every run keeps the rows at every step. The viewer draws the pipeline in
your browser, with each step's settings and a plain sentence saying why it is there. Anyone can follow
one customer from the first file to the final figure, and answer "why is this number what it is?"
without reading code.

![A pipeline in the viewer: its steps drawn as a flow, the join step open on the loan whose card is not on the member list](https://raw.githubusercontent.com/dantron-oss/dantron-etl-tools/main/docs/images/tour/02-pipeline.png)

[See the tour](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/tour.md) of the viewer, page by page. [`examples/library`](https://github.com/dantron-oss/dantron-etl-tools/blob/main/examples/library/README.md)
is a complete project to try: a lending library's weekly report, with four pipelines, a chain and an
action that publishes the week.

## Using it with Claude or another AI agent

The library comes with a manual written for AI agents. It holds the rules, every tool, the formula
language, and the mistakes agents made while building real pipelines. Have your agent read it before
it writes a pipeline:

```bash
dantron-etl manual          # prints the manual
dantron-etl manual --path   # prints where the file is
```

`dantron-etl new` and `dantron-etl init` write an `AGENTS.md` and a `CLAUDE.md` into the project
that tell the agent to do this. Most coding agents, Claude Code among them, read one of those two
files when they start. When your repo already has them, `init` adds a short section at the end of
each instead.

What you review is small. A change the agent makes is a change to the pipeline file, like this one,
which adds each customer's largest order:

```diff
       aggregations:
         - {name: paid_total, function: sum, value: "[value]"}
         - {name: paid_orders, function: count}
+        - {name: largest_order, function: max, value: "[value]"}
```

Run a preview and open the step in the viewer to see the new column on real rows. Before any data is
read, `dantron-etl check` refuses a misspelt tool, a missing input, or a step whose output nothing uses.

When the tools really cannot do something, the answer is a new general tool, with its own tests and
documentation, added to the library for everyone. It is never a one-off script beside the pipeline.
That rule is what keeps a repo consistent as it grows. The manual's section 8 says how to propose one.

## Quick start (5 minutes)

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/) (or pip).

**1. Install** from [PyPI](https://pypi.org/project/dantron-etl-tools/). In a project that uv
manages, add it with the version you want:

```bash
uv add dantron-etl-tools==0.31.0
```

Or into a virtual environment of its own, then activate it:

```bash
uv venv
source .venv/bin/activate          # on Windows: .venv\Scripts\activate
uv pip install dantron-etl-tools
```

With pip instead of uv: `python -m venv .venv`, activate it the same way, then
`pip install dantron-etl-tools`.

Name a version (`==0.31.0`) to keep a project on it; leave it out for the latest. What each version
changed is in [CHANGELOG.md](https://github.com/dantron-oss/dantron-etl-tools/blob/main/CHANGELOG.md). The code not yet released can be installed from GitHub:
`uv pip install git+https://github.com/dantron-oss/dantron-etl-tools@develop`.

Check it worked:

```bash
dantron-etl --version
```

**2. Make a project** with a working example in it, and open the viewer:

```bash
dantron-etl new demo
cd demo
dantron-etl view
```

`make viewer` does the same (the project comes with a Makefile). The terminal prints the viewer's
address and your browser opens on it. The page lists the
project's pipelines. There is one, **Paid orders by customer**. It has not run yet, so the page
says so and offers to run it.

Press **Run preview**. A preview runs every step except the one that writes a file, so nothing
outside the project's run folder changes. Then open the pipeline. You see:

- the steps drawn as a flow, from reading `orders.csv` to the totals per customer;
- each step's settings and its `why`, a sentence saying what the step is for;
- the rows at every step. The `paid` step shows the paid orders on its `true` port and the rest on
  `false`.

Pick a customer in the box at the top to see only their rows at every step.

**3. Change a step.** Leave the viewer running and open `pipelines/example.yaml` in an editor.
Find the step `by_customer` and add a line under `aggregations`, so it also shows each customer's
largest order:

```yaml fragment
      aggregations:
        - {name: paid_total, function: sum, value: "[value]"}
        - {name: paid_orders, function: count}
        - {name: largest_order, function: max, value: "[value]"}
```

In a second terminal, in the `demo` folder (activate the environment there too), run a preview:

```bash
dantron-etl run example
```

```text
Preview of example: the steps that write are held back.
  orders (read_csv): 12 rows out, 35 ms
  paid (filter): true: 7 rows, false: 5 rows, 3 ms
  order_value (formula): 7 rows out, 1 ms
  by_customer (group_by): 5 rows out, 4 ms
Held back, nothing written: save
Finished: 4 of 5 steps ran.
```

Reload the page in your browser: `by_customer` now has a `largest_order` column. (The viewer's
**Run preview** button does the same as that command.)

**4. Write the file for real.** `dantron-etl run example --write` lists the file it will write,
asks you to type `example` to go ahead, and writes `output/paid_by_customer.csv`. In the viewer,
**Real run…** does the same.

To see exactly which file a step reads or writes, open the step in the viewer and press **Show file**
beside its `path`. You get the full path, whether the file is there, and a button to preview its first
rows. Where the viewer can reach a file manager (Explorer on Windows, Finder on a Mac, or a Linux
desktop's), there is also a button to open the file's location. Inside a container there is none, so
that button does not appear.

Press ctrl-c in the first terminal to stop the viewer.

If you would rather click than type: the new project has `Open ETL viewer.cmd` (Windows) and
`Open ETL viewer.command` (macOS) to double-click, and a VS Code task, **Open ETL viewer**.

**Already have a repo?** Install the library into its virtual environment as in step 1, then, from
the repo's top folder:

```bash
dantron-etl init
make viewer
```

`init` adds what the viewer and an agent need and nothing else: `etl-project.yaml`, the two
launchers, the VS Code task, a `viewer` target in your Makefile, a `.gitignore` line so saved runs
(copies of your data) are never committed, and the `AGENTS.md` and `CLAUDE.md` notes. It never
overwrites a file. When one of those files is already there without what it needs, `init` adds it at
the end, and it lists what it left alone. Your pipelines go in `pipelines/`, or wherever
`pipeline_folders` in `etl-project.yaml` says.

## Ideas worth knowing

**A pipeline is a file.** It lists steps; each step names a tool and its settings. Nobody writes
code that changes the data, so the file is the whole answer to "what does this do?". It can be
reviewed, compared and handed on.

**Steps have named ports.** `filter` sends the rows that pass to `true` and the rest to `false`.
`join` gives `joined`, `left_only` and `right_only`. Rows a step sets aside are still there to look
at, to write out, or to check. Nothing disappears without a place you can find it.

**One small formula language.** `[amount] > 0 and [status] = 'PAID'`. Columns in brackets, text in
single quotes, a short list of functions. It is checked, never run as code, so a pipeline file is
safe to accept from anyone.

**A run is evidence.** Every run keeps the rows at every port and what each step did. The viewer
shows the last run; opening it never runs anything.

**Preview, then the real run.** A preview runs everything except the steps that write files or
tables. A real run writes, and tells you exactly what before it starts.

**Several pipelines run as a chain.** A short file in `chains/` names the pipelines and what each
runs after. The order is checked against the files and tables they pass on, shared values such as
the period are set once, and the viewer draws the chain as a graph. It runs from the viewer, from the
command line or under Prefect. See [Chains](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/chains.md)
and [Running under Prefect](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/prefect.md).

**Your own scripts start from the viewer too.** When a run needs checks before or after its chain
(where it reads from, a record of what each run produced), keep them in your script and list
the script under `actions:` in `etl-project.yaml`. The viewer shows it as a form with Preview and
Run, and shows what it prints. See [Actions](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/actions.md).

**Mistakes are refused early, by name.** A misspelt tool or setting, a missing input, a step whose
output nothing uses, a rule with no value: each is refused when the file loads, before any data is
read. `dantron-etl check <file>` does just that check.

## The 44 tools

| category | tools |
|---|---|
| **input** | `get_api`, `list_files`, `list_to_rows`, `read_csv`, `read_excel`, `read_json`, `read_table` |
| **preparation** | `cast_columns`, `filter`, `limit_rows`, `match_one_to_many`, `match_one_to_one`, `record_id`, `remove_duplicates`, `rename_columns`, `select_columns`, `sort` |
| **transform** | `assemble_date`, `case_when`, `cross_tab`, `date_diff`, `expand_date_range`, `formula`, `group_by`, `json_to_rows`, `make_groups`, `multi_row_formula`, `running_total`, `unpivot` |
| **combine** | `join`, `union` |
| **text** | `normalize_text`, `regex_extract_groups` |
| **assert** | `assert_rows` |
| **output** | `land_files`, `package_files`, `post_api`, `publish_tables`, `put_api`, `show_message`, `write_csv`, `write_excel`, `write_pdf`, `write_table` |

Each has a page in [docs/tools](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/tools/README.md), and `dantron-etl help <tool>` prints the same
in the terminal. Every tool's worked examples are run by the test suite.

## Where to go next

| page | what it covers |
|---|---|
| [The manual for AI agents](https://github.com/dantron-oss/dantron-etl-tools/blob/main/src/dantron_etl/MANUAL.md) | How an agent builds a pipeline from the tools: the rules, every tool, the formula language, the mistakes to avoid. |
| [A tour of the viewer](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/tour.md) | What the viewer shows and what you can do there, in pictures, from the demo in `examples/library`. |
| [Your first pipeline](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/quickstart.md) | Write a pipeline from nothing: read, filter, join, total, write. |
| [Concepts](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/concepts.md) | Pipelines, steps, ports, containers, rules, runs, preview and real runs. |
| [The pipeline file](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/pipeline-file.md) | Every key the file may hold, rules, paths and the YAML traps. |
| [Expressions](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/expressions.md) | The formula language and every function. |
| [Tools](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/tools/README.md) | Every tool's ports, settings, rules and worked examples. |
| [Chains](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/chains.md) | Several pipelines run in order, from the command line or under Prefect. |
| [Running under Prefect](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/prefect.md) | One command writes a Prefect flow and deployment for a chain or a pipeline: on your own server, Docker, Kubernetes, Prefect's own machines, AWS, Google Cloud or Azure. |
| [Actions](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/actions.md) | Your project's own scripts, started from the viewer with a form. |
| [Where runs are kept](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/where-runs-are-kept.md) | A folder, a mounted drive, or storage in Amazon S3, Google Cloud or Azure, and opening a run from any computer. |
| [Cookbook](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/cookbook.md) | Common shapes, ready to copy. |
| [Checking your pipeline](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/checking-your-pipeline.md) | How to know the figures are right. |
| [The command](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/command.md) | Every `dantron-etl` command. |
| [Upgrading](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/upgrading.md) | What changed in 0.2 and how to migrate your files. |
| [CHANGELOG](https://github.com/dantron-oss/dantron-etl-tools/blob/main/CHANGELOG.md) | What changed in each release. |
| [CONTRIBUTING](https://github.com/dantron-oss/dantron-etl-tools/blob/main/CONTRIBUTING.md) | Working on the library itself. |

From Python, everything to load and run a pipeline is in the package:

```python
from dantron_etl import read_pipeline, run_pipeline

spec = read_pipeline("pipelines/example.yaml", rules={"status": "paid"})
trace = run_pipeline(spec, until="by_customer")
print(trace.frame("by_customer.rows"))
```

Database tables (`read_table`, `write_table`, `publish_tables`) work with SQLite out of the box. For
Postgres, install the extra: `uv add "dantron-etl-tools[postgres]"`, or
`pip install "dantron-etl-tools[postgres]"`.

The file tools also read and write files in Amazon S3, named as `s3://bucket/folder/file.csv`. Install
the `s3` extra (`uv add "dantron-etl-tools[s3]"`) and sign in as for the AWS command line
(`aws sso login --profile <name>`). Google Cloud Storage (`gs://`, the `gcs` extra) and Azure Blob
Storage (`az://`, the `azure` extra) work the same way. [The cookbook](https://github.com/dantron-oss/dantron-etl-tools/blob/main/docs/cookbook.md#read-from-and-write-to-s3) shows how.

For agents writing pipelines, the [manual](https://github.com/dantron-oss/dantron-etl-tools/blob/main/src/dantron_etl/MANUAL.md)
ships inside the package. `dantron-etl manual` prints the copy that matches the version installed.

## Licence

Apache License 2.0. See [LICENSE](https://github.com/dantron-oss/dantron-etl-tools/blob/main/LICENSE).

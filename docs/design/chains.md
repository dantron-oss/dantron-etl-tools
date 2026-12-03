# Chains: running several pipelines in order

**Status: agreed with the owner 2026-11-27, and built. The user's page is [docs/chains.md](../chains.md).**

A chain runs several pipelines in order. Some run first, the ones that need their outputs run
after them, and the ones that do not need each other run side by side. A chain is a short YAML file
that names the pipelines and what each one runs after. It can be run from the command line, drawn
in the viewer as a graph, and run under Prefect without being rewritten.

Each heading below is one decision: what was decided, why, and what was rejected.

## A worked example

Four pipelines in one project. Each one is an ordinary pipeline file that runs and opens on its own.

| pipeline | reads | writes |
|---|---|---|
| `load_sources` | `inbox/loans.xlsx`, `inbox/members.csv` | `stage/loans.csv`, `stage/members.csv` |
| `clean_loans` | `stage/loans.csv` | `clean/loans_${rules.week}.csv` |
| `clean_members` | `stage/members.csv` | `clean/members.csv` |
| `loans_by_branch` | `clean/loans_${rules.week}.csv`, `clean/members.csv` | `reports/loans_by_branch_${rules.week}.xlsx` |

The chain, `chains/weekly_report.yaml`:

```yaml
title: Weekly branch report

parameters:
  week: "2026-W47"            # the default. Change it for one run with --set week=2026-W48

pipelines:
  - name: load_sources
  - name: clean_loans
    after: [load_sources]
  - name: clean_members
    after: [load_sources]
  - name: loans_by_branch
    after: [clean_loans, clean_members]
```

How it is drawn. Each line is labelled with what passes along it:

```
                          stage/loans.csv         clean/loans_2026-W47.csv
                       ┌──────────────────▶ clean_loans ────┐
  inbox/loans.xlsx     │                                    ▼
  inbox/members.csv  ─▶ load_sources                loans_by_branch ─▶ reports/loans_by_branch_2026-W47.xlsx
                       │                                    ▲
                       └──────────────────▶ clean_members ──┘
                          stage/members.csv       clean/members.csv
```

`clean_loans` and `clean_members` run side by side. `loans_by_branch` starts when both have finished.

## A chain is not a tool

**Decided.** Running pipelines in order is a layer above pipelines, the way a pipeline is a layer
above tools. It is not a step inside a pipeline.

**Why.** A step hands frames in and out and leaves one event on the trace. A step that ran a whole
pipeline would hide every step inside it behind one box. It would also write files partway through
the parent's run, so the runner could no longer refuse a run before anything is written. And it
would break the cache, whose fingerprint covers one file. Each pipeline in a chain keeps its own
page, its own saved run and its own checks, exactly as when it runs alone.

**Rejected.** A `run_pipeline` tool. A pipeline file listing other pipelines as steps.

## Pipelines pass data through files and tables, not in memory

**Decided.** One pipeline hands data to the next the way it does today: it writes a file or a table,
and the next one reads it.

**Why.** Every hand-off then stays on disk, where it can be opened and checked. Each pipeline can
still be run and opened on its own, against what is already there. And it is how Prefect runs
things: each task may run in a different process or on a different machine, so a frame held in
memory could not be passed between them.

**Rejected.** Passing frames in memory with `sources=`. Besides the reasons above, a frame read back
from a CSV file can have different column types from the frame that was written. A chain that passed
frames in memory could then give different figures from the same pipelines run one at a time.

## `after` is written down, and checked against the hand-offs

**Decided.** The chain file says what each pipeline runs after. Before anything runs, the library
works out every file and table each pipeline reads and writes, and refuses the chain by name if the
two disagree:

- *"loans_by_branch reads clean/members.csv, which clean_members writes, but loans_by_branch does not run after
  clean_members. Add clean_members to loans_by_branch's after."* Without this, the two run side by side
  and loans_by_branch reads last week's file. Nothing would report it.
- Two pipelines in the chain write the same file or table.
- A pipeline runs after one that reads what it writes. The order is backwards.
- Loops, a name that is not a pipeline in the project, a name listed twice, an empty chain.

Running after a pipeline that writes nothing you read is allowed. The graph draws that line dashed:
the order matters for some reason the files do not show. A file or table that no pipeline in the
chain writes comes from outside the chain. The graph lists those, so you can see what the chain
depends on.

**How a read is matched to a write.**

- A file: by its full path, after rules are filled in and relative to the project folder.
- A table: by the connection's environment variable name, the schema and the table.
  `publish_tables` counts as one write per table.

Two different environment variable names that point at the same database are not seen as the same.
The check would miss that hand-off. The chain page says this in one line.

**Why written down, and not only worked out.** A written `after` is something a person can read and
change. Worked out alone, the order would change without anyone touching the chain whenever a path
was edited in one pipeline. Checked against the hand-offs, a written `after` cannot be wrong in the
direction that changes figures.

**Getting started.** `dantron-etl chain suggest <name> a b c ...` writes a first chain file from the
hand-offs it finds between those pipelines. That is how the client's thirty pipelines become a chain:
you review the suggested file instead of typing it.

**Rejected.** Order worked out from the files alone, with nothing written down. Order written down
and never checked.

## Parameters shared by the whole chain

**Decided.** A chain can declare parameters, each with a default value. A run can change any of
them: `--set week=2026-W48` on the command line, or a flow parameter in Prefect. Each parameter is
handed to every pipeline in the chain that uses `${rules.<name>}`. For that run, it replaces the
value the pipeline's own settings give.

- The chain's page and its saved run show each parameter and where it went. For example *"week:
  2026-W48 (from the chain; clean_loans's own setting says 2026-W47)"*.
- Refused: a parameter that no pipeline in the chain uses (a misspelling would otherwise do nothing),
  a value given for a parameter the chain does not declare, and a value of a different kind from its
  default (a date where the default is a date, text where it is text).
- Parameters are filled in before the hand-off check. So `clean/loans_${rules.week}.csv` is matched
  under the week the run will actually use.

Parameters are optional. A chain without any runs each pipeline with its own settings.

**Why.** A weekly chain is the same work every week with one value changed. Typing that value
once, for the whole chain, is the only way to be sure every pipeline used the same one.

**Rejected.** Silently letting the chain's value win with nothing shown. Refusing any rule a
pipeline also sets itself: that would rule out the main thing parameters are for.

<a id="values-worked-out-from-the-parameters"></a>

### Values worked out from the parameters, and values taken from a pipeline

**Decided.** `derived` gives a value worked out from the others by one expression of the library's
own language, on a one-row frame. `from_pipelines` gives a value read from the one-row file a
pipeline of the chain writes, once it has finished.

**Why derived values.** A month-end chain typed its period, its first day, its last day, a label and
the next period's start by hand. A mismatch between them is a wrong month that nothing reports.
Worked out from one value, they cannot disagree. The expression language is reused, whitelist and
all: no new syntax, no new evaluator. A derived value cannot be given for a run: the values it reads
can.

<a id="the-chains-clock"></a>

**The chain's clock.** `today()` in a derived value gives the chain's one date, the date every
pipeline's `today()` gets: `--as-of`, or today in the project's time zone, read once when the chain
is planned. A derived value calling it makes the chain dated, exactly as a pipeline calling it does.
`run_started()` gives the moment the chain's run started. The parent reads the clock once, works the
derived values out with it, and hands it to every pipeline's process, so a folder named for the
moment is the same folder in every pipeline. (0.23.0 refused `today()` here, so a chain's values
would not change with the day; a dated chain already carried one date for all its pipelines, so the
derived value now takes that date instead.)

**The digest and the moment.** A value from `run_started()` is different in every run, so a plan
shown and then run would never match. The digest covers such a value by its expression, and what a
pipeline given one writes is worked out with one fixed moment. Changing the expression still
changes the digest. A value from `today()` is covered by its value: the page checks the date shown
first, and hands that date to the run.

<a id="the-plan-never-shows-a-moment"></a>

**The plan never shows a moment.** Before 0.24.1 the plan showed a value from `run_started()` as
the moment it was planned, so a person confirmed `out/run_120000.csv` and the run wrote
`out/run_120003.csv`. Now the plan, the chain's page and its check show such a value as "set when
the run starts", and every file or table named with it has that part shown as
`<set when the run starts>`. To find the part, each pipeline given such a value is loaded again at
two fixed stand-in moments that differ in every part a date format can show (year, month, day,
hour, minute, second, weekday, week). A name that is not the same at the real moment and both
stand-ins is marked word by word where it differs; a name split differently by the moment is marked
from its first change to its last. **Rejected:** taking the moment when the plan is shown and
handing it to the run. A plan can be shown long before the run, and `run_started()` must stay the
run's real start.

**Why values from a pipeline.** One pipeline works out a value, such as the latest date in a
table, that a later one needs as a setting. Before anything runs the chain is checked with an
`example` of the value. After the pipeline finishes, the value is read in the chain's own process,
between pipelines, and everything is checked again with it: a value can change a path, and so a
hand-off. A pipeline that uses the value must run after the one it comes from; this is the same rule
as a hand-off of a file. A file an earlier run left behind is never read: a run that does not run
the pipeline must be given the value.

**The confirmed plan.** A real run is confirmed against the plan built with the example, because the
value cannot be known before the pipeline runs. The check that runs again once it is taken is what
protects the run: a refusal stops the chain before another pipeline starts.

**Rejected.** A new syntax for derived values, or a small evaluator: the expression language already
does this and is already checked. Reading the value inside a worker process: the parent decides what
starts next, so it reads the value.

<a id="checks-are-not-derived-values"></a>

**Checks are not derived values.** Before `checks`, the only way to refuse wrong values was a
derived value written to give no value, and the refusal said only that it gave none. A check is a
key of its own because it gives no value to a pipeline: it is never `${rules.name}`, so it cannot be
"used", and it carries the author's message. It reads every derived value, wherever it is written,
because a test is about the values as a whole. A value only a check reads is still refused as unused:
a check guards values the pipelines use, and an unused one is still most likely a misspelling.

<a id="the-chains-page-is-a-graph-and-nothing-more"></a>

## The chain's page draws the chain and runs it

**Decided.** The viewer lists chains beside pipelines. A chain's page draws one box per pipeline and
one line per `after`, labelled with the files and tables passed along it. The page shows no rows.
Clicking a box opens that pipeline's own page, where its steps and rows are. Opening the page runs
nothing.

After a chain has run, each box also shows how that pipeline did in that run: finished, failed, or
not started because something before it failed. It also shows when the run finished and links to
the pipeline's saved run.

**Why.** The owner asked for it: "a preview just shows the workflow in a graph ... all the detail can
be opened and previewed individually".

**Decided 2026-11-30 with the owner: the page also runs the chain.** The page has a form with one
field per parameter, read from the chain file so it shows even when the chain is refused. **Check**
shows the plan for those values and runs nothing. **Real run** lists every write and asks for the
chain's name to be typed, the same as a real run of one pipeline. The page sends the values as text,
and they are checked by the same code as `--set`. The run is the same `run_chain` the command calls,
so the records saved, `max_parallel` and what a failure stops are the same wherever it was started.
The confirmation is tied to the plan shown: the page sends back the plan's digest, and a run whose
digest no longer matches is refused with the new plan. While a chain runs, the viewer holds the chain
and every one of its pipelines, so neither the chain nor one of its pipelines can be started again
until it ends.

**Why.** Finance staff start runs from the viewer, not from a terminal. A chain they can see but not
run sends them to a command line they do not use.

**A chain an action names offers no real run.** When a project action names the chain, the page
links to the action instead, and a real run sent to the server is refused. The action's script makes
checks before and after the chain that the chain alone does not make; starting the chain from its
page would skip them. Check still works, because it runs nothing.

## Running a chain

**Decided.**

- `dantron-etl run weekly_report` checks the chain, prints the order and the hand-offs, and runs nothing.
- `--write` runs it for real. As with one pipeline, it first lists everything every pipeline will
  write, and you type the chain's name to confirm. If anything changes between being shown and being
  run, the run is refused.
- `--set name=value` changes a parameter for this run.
- `--from clean_loans` runs that pipeline and everything after it, for a rerun after a fix.
  `--until loans_by_branch` runs that pipeline and everything before it. This is the same idea as `until` on
  one pipeline.
- Pipelines that do not depend on each other run side by side, each in its own process, up to
  `max_parallel` at a time. The default is 2. `max_parallel` is set in the chain file.

**What `max_parallel` does.** The chain decides *which* pipelines run and in what order.
`max_parallel` decides only *how many run at the same moment*. Say ten pipelines are all waiting on
`load_sources`. When it finishes, all ten may start. With `max_parallel: 2`, two start, and each time
one finishes the next one starts. All ten still run, and the figures are the same whatever the
setting. Only the time the run takes and the load on the machine change.

**Why a default of 2.** Each running pipeline holds its data in memory, so ten at once can need ten
times the memory of one. A machine that runs out of memory does not refuse the run cleanly: the
process is killed partway, after some pipelines may already have written their files. Running many
at once also gains less than it seems, because polars already uses every core of the machine for a
single pipeline. Raise the setting when your pipelines are known to be small. Lower it to 1 when one
of them is large. Under Prefect the setting is not used: Prefect has its own limits.

**Rejected.** No limit by default. A slow run is a nuisance; a run killed halfway through its writes
leaves files from two different runs side by side.

**When a pipeline fails.** Everything after it is not started. Pipelines that do not depend on it
carry on. The run is reported as failed and lists what was not started. The files and tables those
pipelines write still hold their previous contents, and the chain's page says so for each box.

**Why carry on with the others.** Their figures do not depend on the failure, so they are right.
And it is what Prefect does, so a chain does the same thing wherever it runs.

**What is saved.** Each pipeline's run is saved exactly as today, with the chain's name and the
values it was given. The chain's run is saved as a small file in `<runs folder>/<name>.chain/`: its
values, which pipelines it covered, and each pipeline's outcome and timings. A pipeline name has no
dot, so that folder can never be a pipeline's.
Only the latest run of each pipeline is kept, so a later run of one pipeline on its own replaces the
run the chain linked to. The chain's record keeps its own summary, and its page says when a
pipeline's saved run has been replaced since.

### One real run at a time

**Decided.** A real run of a chain takes a lock file before its first pipeline starts and removes it
in a `finally`, so it goes whether the run finished, failed or was interrupted. The file is
`<runs folder>/<chain>.chain/<chain>-<hash of the values>.lock`, made with `O_CREAT | O_EXCL` so of
two runs starting together only one gets it. It holds the process number, the computer, the user and
the start time in UTC. A second run with the same values is refused by name.

**Why per values, not per chain.** Two runs of the same chain for the same week write the same files,
and whichever ends last wins: a mix of two runs. Two runs for different weeks write different files,
so they may go side by side. Where both write one table, the order check already makes that a
matter for the chain file, not the lock.

**A lock left behind.** On the same computer, the library asks whether the process is still there
(`os.kill(pid, 0)` on Linux and macOS; on Windows `OpenProcess` and `GetExitCodeProcess`, never
`os.kill`, whose signal 0 there is Ctrl+C). Gone, the lock is cleared and the run says so. Cannot be
told, the lock is kept and the run refused. From another computer it is never cleared: this one
cannot see that computer's processes, and a lock wrongly cleared is two runs writing the same files.
The refusal names the file to delete.

**Rejected.** Locking a preview: a chain is only ever run for real; without `--write` it is only
checked. Locking `run_member`: a scheduler running each pipeline as its own task owns the order and
its own limits on running twice.

**A list of files whose patterns come in rows.** A `list_files` step with `patterns_from` reads
patterns made in the flow, so what it lists is not known before it runs. It is taken to read any
file, and so must run after every pipeline in the chain that writes one. Refusing such a pipeline
outright would leave a supported setting unusable in a chain; treating it as reading nothing would
miss a hand-off and let it list files mid-write. A file it may read still shows among the chain's
results.

**Saying where those files can be: `reads_under`.** Two pipelines that each list files from their own
pattern plan and land them in their own folder were refused as a pair, even with `after:`, because
each was taken to read what the other wrote. Letting `after:` override the check was rejected: the
check exists because an order written by hand can be wrong. Instead the step names its folders, and
the claim is made true as it runs: a row outside them stops the step before it lists or reads
anything. The chain then counts the step as reading `<folder>/*` for each folder, as it counts a
landing folder. The run-time check compares whole folder names after '.' and '..' are worked out,
so 'inbox2/' is not under 'inbox/' and 'inbox/../secret/' is not under it either; for a pattern, only
the part before its first wildcard's folder counts, and '..' after a wildcard is refused outright.

**A landing folder.** get_api's `land_to` and land_files' `folder` write a folder of files whose
names are not all known before the run, so the folder is taken as every file in it, the pattern
`<folder>/*`. `replay_from` reads it the same way, and a read of one file or a pattern inside it
meets it as any pattern does. land_files' own sources come in rows from a step before it, which
records its own read, so they are not counted again.

## Prefect

**Decided.** The library never imports Prefect. A test already enforces this
(`tests/package/test_boundary.py`), because the library ships to clients who use other schedulers.
Instead, the library makes two things public:

- `load_chain(root, name)`: the checked chain, with its order, what each pipeline runs after, and its
  parameters.
- `run_member(root, chain, name, values, logger=...)`: run one pipeline of the chain for real with
  the chain's parameter values, save the run, and return its record.

A recipe in the docs ([Running a chain under Prefect](../chains.md#running-a-chain-under-prefect))
turns a chain into a Prefect flow in about thirty lines, and the manual points agents to it. One task
per pipeline, `after` becomes `wait_for`, and the chain's parameters become one flow parameter. The
flow calls `load_chain` first, so the whole check runs before any task starts. It reads the chain file
each time it runs, so editing the YAML changes the flow, with nothing to regenerate. The recipe was
run under Prefect 3.9 before it was written into the docs.

| in a chain | in Prefect |
|---|---|
| the chain | a flow |
| a pipeline in it | a task run |
| `after` | `wait_for` |
| parameters | the flow's `parameters` |
| a failed pipeline | a failed task; the tasks waiting on it do not run |
| the run's messages | Prefect's run log (the runner already accepts its logger) |
| `max_parallel` | the flow's task runner, `ThreadPoolTaskRunner(max_workers=2)` in the recipe |

Scheduling, retries and alerts are Prefect's job, not the library's.

**Why build the flow from the YAML each run.** Python written out once from the chain file would go
stale the moment someone edited the file. Building the flow each run cannot go stale.

**Rejected.** Generating a Python file per chain. A Prefect adapter inside the library. A separate
`dantron-etl-prefect` package for now: worth making only once a second client needs it.

## What a chain does not do

- It does not pass data between pipelines in memory (see above).
- It does not schedule. Running at 6am on the first working day is Prefect's job.
- No chain inside a chain, no conditions ("run B only if A wrote rows"), no loops over values. Each
  waits until a real chain needs it.
- It never reshapes data. It runs pipelines, saves what they did, and draws them.

## How we will know it works

Each rule gets a test, and so does its mirror case:

- loans_by_branch reads what clean_members writes without being after it: refused. The same with a table,
  with `publish_tables`, and with a path that contains `${rules.week}`.
- The mirror: running after a pipeline that writes nothing you read is allowed and drawn dashed.
- Two writers of one file: refused, whichever of them comes first in the file.
- A parameter that no pipeline uses, and a parameter that two pipelines use: refused, and handed to
  both, respectively.
- A failure in one branch: the pipelines after it are not started, the other branch finishes. The
  same failure in the other branch gives the mirror result.
- `--from` and `--until` on the first, the last and a middle pipeline.
- A real run refused when a pipeline file changes between the plan being shown and the run.

Before calling it done, each rule is broken on purpose to confirm a test goes red. Then the client's
own pipelines are converted to a chain and run against their usual output.

## Settled with the owner

1. **The name.** Agreed 2026-11-27: "chain".
2. **Where chain files live.** Agreed 2026-11-27: a `chains/` folder beside `pipelines/`, set by
   `chain_folders` in `etl-project.yaml`.
3. **`max_parallel`'s default.** Agreed 2026-11-27: 2, explained in the user docs as well as here
   (see "Running a chain").

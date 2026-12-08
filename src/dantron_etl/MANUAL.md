# Manual: building a data pipeline with this library

Written for an LLM agent deciding what to do next. People will find the same material, written
for them, in the repository's `docs/` folder: a first-pipeline walk-through, concepts, a reference
for the pipeline file and the expression language, a page per tool, and a cookbook. This manual
ships inside the package, so an agent has it wherever the library is installed:
`dantron-etl manual` prints it, and `dantron-etl manual --path` prints where the file is.

This library gives you a fixed set of **tools**. You build a data pipeline by writing a YAML file
that names tools and configures them. You do not write transformation code, and you do not add a
tool because the one you want is missing — read [When a tool really is missing](#when-a-tool-really-is-missing)
before you conclude that it is.

Before you write any YAML, read [§1b](#1b-plan-before-you-build) and [§1c](#1c-design-rules-each-one-checkable).
Before you write any `why`, read [§4b](#4b-how-to-write-a-why). Every rule in them comes from a real
problem in a pipeline an agent built.

---

## 1. What you are allowed to do

| | |
|---|---|
| **Write** | a pipeline file: a list of steps, each naming one registered tool and its configuration |
| **Write** | expressions, in the small bracket language described below |
| **Read** | the generated catalog, to find out what a tool does and what it accepts |
| **Do not write** | Python that reshapes data outside a pipeline run |
| **Do not add** | a tool, without first proving no combination of existing tools does the job |

The reason for the third row is not style. A pipeline file is the single artefact that defines what
a run does; the moment a script beside it also reshapes the data, the file stops being the answer to
"what happened to this number" and nobody can tell which of the two produced a figure. Scripts may
run a pipeline, compare its output against something, and render it. They may never reshape it.

---

## 1b. Plan before you build

A pipeline has to be **built properly**, with every join on a real key and no workarounds. It also
has to **read easily**: a finance person follows the run step by step in the viewer. Both come from
one habit: plan the data before writing any YAML, and keep each step to one job.

Write a one-page plan and have the process owner approve it **before** you write the pipeline. Most
defects found in agent-built pipelines were baked in where a step was written without a plan for the
data it held.

### Confirm the deliverable first

Name the exact files, tabs and columns the owner receives, and get a yes. Do not infer the
deliverable from an old script. One pipeline grew to 7 workbooks and 550 steps for what was one tab.

### Give every table a grain and a key

For every input, every intermediate table you plan, and every output, write down:

- **Grain:** what one row is, such as "one repayment", "one partner in one month" or "one cycle per
  partner".
- **Key:** the column or columns that identify a row at that grain, such as `repayment_id`, or
  `partner` and `month`.

| table | grain (one row is…) | key |
|---|---|---|
| repayments | one repayment | repayment_id |
| partner_month_totals | one partner in one month | partner, month |
| contract_terms | one partner's contract | partner |

A table you cannot name a grain and a key for is not designed yet.

### Plan every join by its key and its shape

For each join, write:

- the key, which must be columns both sides **already carry**;
- the shape: one-to-one, one-to-many or many-to-one, which then goes in the join's `expect`;
- what each output means and whether it is used: `joined`, `left_only`, `right_only`.

If the two sides share no key, **the plan is wrong, not the tool.** Some table was built without the
column that identifies it. Go back and keep that column where the table is made.

### Plan the series

Group the steps into **series**: runs of steps that together give one result a person would name,
such as "Catch-up", "Late arrivals" or "Partner files". Each series becomes a container on the
drawing ([§4.4](#44-containers)). Write each series as one plain sentence before you build it. If you
cannot, it is not one series.

### Plan the checks

List the `assert_rows` checks the run needs: what each one stops, and what the person should do when
it does. Include at least one check on every join whose shape you assumed. For example, "every
repayment found its partner" (an empty `left_only`) and "no partner has two terms rows" (a
one-to-one key).

### Plan the acceptance test

**"Matches the old process" is necessary, but not enough.** A design defect can give the right answer
on today's data. A made-up key, for instance, is invisible while each file happens to hold one
partner. Acceptance is all three of:

1. the same figures as the old process on real past data;
2. the design rules in [§1c](#1c-design-rules-each-one-checkable) hold, and `dantron-etl check`
   passes;
3. the owner has walked through one series in the viewer and followed it.

---

## 1c. Design rules (each one checkable)

### Keep the key from the moment a table is made

Every `group_by` groups by the real identity of what it totals (partner, period, contract), never
"everything". Every table keeps the columns that identify it until nothing later needs them. If a
later step joins a total back, that total must still carry its key. Leaving `by` out, for one row
over every row, is for a control total checked by `assert_rows` or a figure shown on its own, never
for a total joined back later.

### Never use a made-up key

Never add a constant column (`x_key = 1`, `all_rows = 1`, `fee_key = 'newest'`) to group or join on.
It means a key was dropped earlier.

It is also unsafe. If either side ever holds two partners or two periods, every row matches every
row, the figures multiply, and nothing warns you. The real key keeps matching correctly.

A table that holds one row today is no exception when its row belongs to something. A contract's
terms belong to a partner, and a quarter's total belongs to a quarter, so join on that. Tiers belong
to a contract: join customers to tiers on the contract, then filter to the tier range.

A literal that states a true fact, matched against real data, is not a made-up key. In a pipeline
for one platform, `platform = 'PLATFORM A'` on the rows, joined to the `platform` column of a terms
file, is a real key: it stops another platform's terms from attaching.

Pairing every row with every row on purpose is `join` with `how: cross`, never a constant key. It
is right in two cases only:

- **A grid of every A with every B**, where the multiplying is the point: every customer with every
  month, so empty cells can show zero (docs/cookbook.md, "A cross tab with zeros in the empty
  cells"). Both sides are lists of distinct values.
- **A one-row table that applies to the whole run**, such as this run's settings or today's
  exchange rate, put on every row. Set `max_right_rows: 1`, so a second row stops the run instead
  of doubling every figure.

Anything with a key of its own, a period, a partner, a contract, is joined on that key.

### Say what a join against a reference table expects

A join against a table that should hold each key once (rates, terms, a roster of partners) sets
`expect: many_to_one`. A repeat in that table then stops the run, naming the key, instead of copying
every matching row and doubling its amounts. `one_to_many` and `one_to_one` say the same of the left
side and of both.

### A workaround is a stop sign

Stop and report, instead of patching around it, when you find yourself:

- borrowing an unrelated table's rows to work on a single value;
- copying rows only to remove the copies later;
- inventing a key;
- chaining several steps to do what one sentence would say.

The cause is one of two things:

- **A design gap:** a missing key or a missing grain. Fix the plan.
- **A tool gap:** the library cannot do something simple and common. Write a short feature request
  ([§8.1](#81-open-an-issue-first)): the problem, the proposed tool and its exact behaviour, edge
  cases, tests. Use the workaround only if the owner agrees, and mark it in its `why` as a workaround
  with a link to the request.

### One step, one job

- **Do not overload a step.** Avoid a long formula, or a step that cleans, classifies and totals at
  once. If its `why` needs "and then", split it.
- **Do not scatter one idea over many steps either.** Five steps that each add a constant column,
  rename it, select it and so on, all for one idea, usually mean a missing key or a missing tool.
- **Ask for a new tool** only when the job is common, simple to state, and needs several steps today.
  Turning a typed list into rows was one; it is now `list_to_rows`.

### Name things for the reader

Step ids and new columns use plain business words (`late_arrival`, `window_start`), not
abbreviations or mechanics (`tmp2`, `k`, `flag_x`).

### Account for every output

Every `left_only`, `right_only`, `false` and `duplicate` output is used, checked by an `assert_rows`
step, or named in the step's `why` as unused with the reason that is safe.

---

## 2. The rule that matters most: a new tool is a last resort

Three capabilities were declared missing during this library's own first real pipeline. Every one of
them turned out to be **two existing tools in sequence**:

| what looked missing | what it actually was |
|---|---|
| a date formatted as text | `cast_columns` to `String`, then `formula` with `regex_extract` |
| a grid with zeros in the empty cells | build the rows first with a `join`, then `formula` with `coalesce` |
| a number inside a sentence | `cast_columns` to `String`, then `formula` with `concat` |

The failure mode was always the same: check whether **one** tool does the job, find that none does,
and stop. Before concluding a tool is missing, answer these in order:

1. Can one tool do it? Search the catalog by what you want to *end up with*, not by the verb you
   first reached for.
2. Can **two** tools in sequence do it? Most "missing" capabilities are a type change followed by a
   computation, or a reshape followed by a fill.
3. Is it a *column* computation rather than a reshape? Then it is an **expression function**, not a
   tool — see [the tool-or-function rule](#43-tool-or-function).
4. Only then: is it genuinely a new reshape of the frame?

---

## 3. Finding out what a tool does

Three sources, in order of how much you should trust them:

**The generated catalog** — a JSON file produced from the live registry, holding every tool's
description, its full configuration schema, and worked examples with real input and output frames.
It cannot drift, because it is generated from the code and every example in it is **executed and
compared** by the conformance suite. This is your reference. `dantron-etl catalog` writes it
(`tool_catalog.json`, and a page beside it), and `dantron-etl help <tool>` prints one tool's entry
as plain text, with its first worked example as YAML you can paste. `dantron-etl tools` lists them
all and `dantron-etl functions` lists the expression functions.

**The registry, at runtime:**

```python
from dantron_etl import REGISTRY

for tool in REGISTRY.tools():
    print(tool.name, tool.category, tool.input_ports, "->", tool.output_ports)

tool = REGISTRY.get("group_by")
tool.config_template()   # every field: type, description, required, default, enum
tool.help()              # detailed description, worked examples, notes, per-field help
```

`tool.help().notes` carries the rulings that are not obvious from the schema — what happens to
nulls, what is refused and why. Read them. They are where the money bugs live.

**This manual** — the rules that span tools, which no single tool's page can tell you.

### 3.1 The tools that ship

44 tools, by category:

| category | tools |
|---|---|
| `input` | `get_api`, `list_files`, `list_to_rows`, `read_csv`, `read_excel`, `read_json`, `read_table` |
| `preparation` | `cast_columns`, `filter`, `limit_rows`, `match_one_to_many`, `match_one_to_one`, `record_id`, `remove_duplicates`, `rename_columns`, `select_columns`, `sort` |
| `transform` | `assemble_date`, `case_when`, `cross_tab`, `date_diff`, `expand_date_range`, `formula`, `group_by`, `json_to_rows`, `make_groups`, `multi_row_formula`, `running_total`, `unpivot` |
| `combine` | `join`, `union` |
| `text` | `normalize_text`, `regex_extract_groups` |
| `assert` | `assert_rows` |
| `output` | `land_files`, `package_files`, `post_api`, `publish_tables`, `put_api`, `show_message`, `write_csv`, `write_excel`, `write_pdf`, `write_table` |

"Preparation" selects among what is already there. "Transform" produces something that was not.

Capabilities that each replace a shape you would otherwise build badly:

- **Records that belong together through a chain** (A links to B, B to C, so A and C are one
  group) — `make_groups`. A fixed run of joins follows a chain only as deep as you wrote
  it, and fails silently on a deeper one. Clear blank keys to null first: an empty string is a
  record, and every row sharing one would join a single giant group.
- **Best available match, each side used once** — `match_one_to_one`. A join plus filters cannot
  express it, because whether a candidate is still free depends on which were accepted before it.
  Remove exact duplicate candidates first: under `ties: refuse`, two identical rows tie with each
  other and both keys are refused.
- **One whole made of several parts** (a deposit and the payments it holds) —
  `match_one_to_many`. Build the candidates with a `join` and a `filter` on a date window first; the
  tool then tries every set of up to `max_parts` parts and matches a whole only when exactly one set
  adds up. No set, two sets, or a part two wholes both need: those rows are set aside with a reason.
  Amounts must be whole numbers or `Decimal`; convert a `Float64` amount with `cast_columns` first.
- **Every match in a text, one row each** — `regex_extract_groups` with `all_matches`. Not a fixed
  number of single-match steps, which caps the count. A cell holding several values between
  separators (`A; B;C`) is split into rows the same way; docs/cookbook.md has the pattern.
- **A list typed for one run** (the names to add this run, `A;B`) — `list_to_rows`, from
  `text: "${rules.names}"` or a list rule in `values`. It starts a table with no input, one row per
  item; nothing typed gives zero rows with the column still there. Not a split on another table's
  rows, which shows one name as many rows beside columns that have nothing to do with it.
- **Which files are in a folder** (every partner's statement made, this month's bundle complete) —
  `list_files`, one row per file a pattern matches, with its path, size and time changed. No file
  is read. `**` crosses folders. For a list of expected files, put the patterns in a table and use
  `patterns_from: <port>`: each file carries its pattern row's other columns, and the patterns that
  matched nothing come out on `unmatched`, to check with `assert_rows`. Not a script that lists the
  folder, whose answer no step can check.
- **Records from a web API** (rates, invoices, anything a service answers in JSON or CSV) —
  `get_api`, Alteryx's Download tool. `records_at` names the list in each answer, nested keys become
  columns with dots (`rate.v`), and `paging` follows every page; needing more than `max_pages` stops
  the run rather than cutting it short. Credentials come only from environment variables, through
  `auth: {kind: bearer, token_from: API_TOKEN}` or `header_from`. `column_types` reads text dates
  and figures, a `Decimal` exactly as the answer wrote it. `method: post` reads a saved query,
  `format: csv` reads a CSV answer by read_csv's rules, and `requests_from: {port, name_column}`
  makes one request per row of a plan. `land_to` keeps every answer as it came, with a manifest, and
  `replay_from` reads them back later without calling the service. A preview never lands in
  `land_to`: it lands in its own run folder, under `landed/<step id>`. When each record is a list of
  values and the names sit elsewhere in the answer (`{"data": {"cols": [{"name": "region"}], "rows":
  [["North"]]}}`), set `records_at: data.rows`, `column_names_at: data.cols` and `column_name_key:
  name`. `total_at: '@odata.count'` checks the rows against the count the source states in each
  request's first answer and stops the run when they differ. `fields: [id, database_id]` reads only
  those keys of each record, in that order (dotted names reach into nested objects), so an answer
  that is one object holding lists of objects, such as a saved report's description, is one row; a
  field missing from a record, or holding an object, is refused; a field holding a list is kept as its
  JSON text, for json_to_rows to read. When a page is
  "the records after X", `paging: {after_param: after, after_from: seq, after_start: '0'}` sends the
  value the last record of each page holds, and refuses a value that does not move forward.
  `omit_when_blank: true` on a parameter or a header leaves it out when its value is blank, so one file serves a
  full fetch and an incremental one. With a plan, `on_error: record` leaves a request that fails out
  of `rows` and puts it on the `failures` port, one row each; a 401, or every request failing,
  still stops the run. `retry_on_connection_error: true` asks a GET again after a lost connection.
  Not a script that downloads a file for `read_csv`, whose request no step records.
- **A file a run uses, kept as it came** (a rates sheet someone sent, a file from an inbox) —
  `land_files`, fed the rows of `list_files`. Each file is copied byte for byte into `folder`, with
  the manifest get_api's `land_to` writes, so `read_json` with `key_column: file` reads either one.
  Every check comes before anything is copied, and a file that changes while it is landed stops the
  run. A folder whose manifest another step wrote is refused, even with `overwrite: true`; give this
  step its own with `manifest: files.json`. Not a script that copies the files, whose copy no step
  records. Landed files hold the source's data: `permissions: owner_only`, on `land_files` and on
  get_api with `land_to`, makes the landing folder the step makes the owner's alone (0700) and
  every file it lands, the manifest and `landing.json` too (0600). Every folder the step makes is
  the owner's alone, the ones `make_folders` makes above it included; a folder already there keeps
  its permissions. The writers and `package_files` do the same. Refused on Windows and for `s3://`.
  To put files into a folder with nothing else added, such as a report into a delivery folder, give
  `manifest_to: <path>.json`: the manifest is written there instead, with the same content.
- **Rows sent to a web API** (new invoices to add, records to update in another system) — `post_api`
  to add, `put_api` to replace what is at an address such as `invoices/{invoice_id}`, filled from
  each row. Alteryx's Download tool for a POST or a PUT. One request per row, or one for all of
  them with `send: all_rows`; a `Decimal` goes as its exact digits. Every answer is a row on
  `responses`. A failed request stops the run, saying first how many were already accepted;
  `on_error: record` carries on, and an `assert_rows` on `responses` checks them. A preview never
  sends. Not a script that posts a CSV, whose requests no step records.
- **Records in a JSON file** (an export, a manifest, a saved API answer) — `read_json`, Alteryx's
  Input Data for JSON. It reads JSON as `get_api` does: `records_at`, dotted columns, lists kept as
  text, an exact `Decimal` from `column_types`. An object of objects keyed by name
  (`{"a.csv": {...}, "b.csv": {...}}`) is read with `key_column: file`, one row per key. Any other
  single object is one row, such as `records_at: card.csv` on `{"card.csv": {"rows": 3}}`, unless
  it holds a list that is empty or holds objects: that list is most likely the records, and the
  refusal names its path for `records_at`. Rows written as lists, with the names elsewhere, read
  with `column_names_at` and `column_name_key`, as in get_api. `fields: [id, owner.name]` reads only
  those keys, as in get_api; then one object is one row whatever lists its other keys hold. With
  `key_column` too, `fields` picks those keys from each inner object, and `missing_columns: fill_blank`
  makes a key an entry lacks null, so manifests from many runs stack with `paths_matching` even when
  their entries differ. Not `read_csv`, which refuses `.json`.
- **A list kept as JSON text in a column** (an order's lines, a payment's allocations, as read_json
  and get_api keep a nested list) — `json_to_rows`, Alteryx's JSON Parse for a list. One row per
  item, beside the parent's `keep` columns, numbered by `position_column`; the item's keys become
  columns by read_json's rules (dotted names, exact `Decimal` from `column_types`, `fields`). A
  parent whose list is `[]` or null goes whole to `no_items`, never dropped. A list inside an item
  stays text, so a second `json_to_rows` step reads the next level. `value_column` reads a list of
  plain values. `records_at: data.items` reads the list inside each row's JSON (a row without it,
  or with null, `[]` or `{}` there, goes to `no_items`), and `key_column: item_key` reads an object
  of objects keyed `"0"`, `"1"` as rows, each key kept as text. Not `regex_extract_groups`, which
  splits nested objects and quoted commas wrongly.
- **Every tab of a workbook whose name follows a pattern** — `read_excel` with `sheets_matching`.
  Not one read step per tab, which has to be edited every time the workbook gains a tab.
- **Every file in a folder that follows a pattern** (one bank file a week) — `read_csv` or
  `read_excel` with `paths_matching: inbox/bank_*.csv` and a `file_column`. Files are read in name
  order and must have the same columns; no match is refused, and the saved run records each file's
  hash. Not one read step per file and a `union`, which has to be edited every week.
- **Only some columns from every file** (one workbook made by hand has an extra `note` column) —
  `columns: [invoice, amount]` on `read_csv` or `read_excel` keeps those, in that order, from each
  file; any other column is left out unchecked. A listed column a file lacks stops the run, naming
  the file, unless `missing_columns: fill_blank`; one no file has is refused as a typo, unless also
  `missing_everywhere: fill_blank` (every file predates a new column), which gives it blank, typed by
  `column_types` or as text. `read_json`
  does the same with `fields`. Not `select_columns` after the read, which comes too late: the files
  are refused for differing before it runs.
- **Files picked by a rule on their names** (only the ledgers, from a folder and its zip archives)
  — `list_files`, then `filter` on `name` or `path`, then a reader with
  `paths_from: {port: paths, column: path}`. Each row is one path as list_files writes it, a file
  inside a zip archive included; the files are read in the rows' order and stacked as
  `paths_matching` stacks them. No rows, a blank path and a path given twice are refused. On a first
  run, with nothing saved yet, `read_json` with `allow_empty: true` reads no file from a port with no
  rows and gives an empty table typed by `column_types`, with a note saying so; `list_files` with
  `allow_empty: true` gives no rows for a folder that is not there yet. Not a pattern stretched to
  fit, nor a script that copies the chosen files to a folder.
- **One file per region, or per any value** — `write_excel` or `write_csv` with
  `file_name_from: file_name` and a `*` in `path` (`output/regions/*.xlsx`). Each value of the
  column is a whole file name; make it in a `formula` step first. Every file is checked before any
  is written, and a matching file this run does not write stops the run unless
  `clear_matching_files: true`. Files in the same folder that fit the pattern but are not this
  step's (another step's backups, say) are listed in `except_matching: ['report_*_backup.xlsx']`:
  they are never counted as left over and never removed, and a value that would give such a name
  is refused. Not one write step per region, which goes stale the week a region is added.
- **One file named after a value the rows do not carry** (one workbook named by the month) —
  `file_name_from: file_name` with `file_name_port: period`, a port of exactly one row, on
  `write_excel`, `write_csv` or `write_pdf`, and a `*` in `path` (`output/ledger_*.xlsx`). The name
  is read from that row only; the other ports are written whole and need not carry the column.
  Zero rows or several are refused before anything is written, and every folder rule of
  `file_name_from` still applies. Not a cross join adding the column to every port.
- **A tab of hundreds of thousands of rows** — `write_excel` with `streaming: true`. Rows are
  written a slice at a time, so memory stays flat, and the cells are the same as without it. Add
  `overflow: {sheet: "Ledger *"}` on the sheet entry to carry rows past the 1,048,575 a tab holds
  on to `Ledger 2`, `Ledger 3` and so on. A template, blocks and formulas that read other rows are
  refused with it. Not a CSV handed over instead, and not a split into tabs made in a script.
  When the long tab sits in a pack with a notes cover or a tab of blocks, put `streaming: true` on
  that tab's sheet entry instead: it alone is streamed, and the other tabs keep every setting.
- **One tab name, filled from different ports in different files** — two sheet entries naming the
  same tab, each with `omit_when_empty: true`. Each workbook takes the tab from the entry with rows
  there, with that entry's settings; both with rows is refused. Not two write steps.
- **A deliverable folder, checked, never replacing one sent** — `package_files`, fed the
  `written` receipts of the steps that wrote the files (joined with `union`), so it runs after
  them. It checks every file before copying any, writes a README and a zip, and makes
  `<folder>_v2` rather than replacing a bundle already there; when readers need the one fixed name,
  `on_existing: move_aside` moves the old bundle and its zip into `_replaced_<UTC time>` beside it,
  all or nothing. Not a project script that copies files.
  A row with no `path` and a `folder` makes that folder empty in the bundle, so the README can say
  a section had nothing this month. To name the bundle from data, write `folder: out/bundles/Bundle_*`
  with `folder_name_from: name`, and wire one row to the `folder_name` port (built with
  `format_date`, or chosen by `case_when`). A row's `must_match` is a regular expression its
  name must match, such as `'November|Nov|2026-11'`. `make_folders: true` makes the folders above
  the bundle, once every check has passed.
- **Grid columns in calendar order** (`Jan 2026`, `Feb 2026`, ... rather than text order) —
  `cross_tab` with `names_order_from: month_start`, a column holding each label's date. Each label
  must have one date. Not `names` typed out, which has to be edited every period.
- **Grid headings as real dates in a workbook** (`Mar 26` that a spreadsheet can sort and filter as
  dates) — name the `cross_tab` columns as ISO dates (`2026-03-31`) and give the `write_excel` sheet
  entry or block `date_headings: {format: "mmm yy"}`. The column keeps its name for every rule. Not
  `heading_labels`, which writes text.
- **A grid of live SUMIFS in a workbook** (each partner's amount per month, every cell a formula a
  reader can click) — build the grid's figures in the flow (`group_by`, then `cross_tab`), and give
  the `write_excel` rule `across: {port: lines, heading_match: month, sum: amount, match: [partner]}`.
  Each cell is `=SUMIFS(...,Lines!$B$2:$B$99,D$4,Lines!$A$2:$A$99,$A5)`: the month from its heading,
  the partner from its row. Every cell is checked against the flow's figure. Not a `value` formula
  typed per column.
- **A total cell beside a label, with a fixed criterion** (Partner A's amount on a summary tab) —
  `sum_from: {port: lines, column: amount, where: {partner: Partner A}}`, with `when` picking the
  row. `where` also adds to a `match`, and works on `average_from` and `count_from`. Not a helper
  column holding "Partner A" on every row just to match on.
- **A PDF table whose title changes from one document to the next** — `write_pdf` with
  `title_from: <column>` on the table block, the column made in a `formula` step. Not one block per
  title.
- **A header under a title block whose height changes** — `read_excel` with
  `header_row_containing: [Store Name, Sales Total]`: the header is the first row holding
  every heading listed. Not `skip_rows`, which reads the wrong row the month the title grows.
- **A value that reads the row above or below** (the change from the last row, a fill-down, a
  running balance) — `multi_row_formula`, Alteryx's Multi-Row Formula. `[Row-1:amount]` is the
  amount one row up, within each group of `group_by`. Not a self-join on a row number, which pairs
  the wrong rows the moment a group has a gap.
- **A few key lines when the run ends** (`3 invoices due; total 1,234.56`, one line per finding)
  — `show_message`, Alteryx's Message tool. Build each line as text first with `formula`
  (`concat`, `format_number`), then point `column` at it. The command prints the lines last, under
  the step's id and `title`; a preview runs it, because it writes nothing. Past `max_lines` (50) a
  last line says how many more there are. A null line is refused. It never stops a run: that is
  `assert_rows`. Not a script that reads the output file and prints from it.

---

## 4. How a pipeline file is shaped

```yaml
name: Monthly figures

lanes:
  - {id: source,  title: "As loaded",   order: 0}
  - {id: figures, title: "The figures", order: 1}

steps:
  - id: orders
    tool: read_table
    lane: source
    stage: read
    why: >
      Every order as the system holds it. The `why` is not a comment -- it is rendered beside the
      step and is what a reader checks a number against.
    config:
      connection: DATABASE_URL      # the NAME of an environment variable, never a value
      schema: sales
      table: orders

  - id: recent_orders
    tool: filter
    lane: figures
    stage: figures
    why: Only the orders inside the reporting window.
    config:
      predicate: "[placed_on] >= date'2025-01-01'"
    inputs: {rows: orders.rows}

  - id: save
    tool: write_csv
    lane: figures
    stage: output
    why: The orders in the window, as a file for the team.
    config:
      path: output/recent_orders.csv
      overwrite: true
    inputs: {rows: recent_orders.true}
```

A file needs `name` and `steps`. Every step has `id` and `tool`, and usually `config` and `inputs`
(a source reads no port). `lane`, `stage` and `why` drive the drawn page. Every step's output must
be read by something, or the file is refused: a step nothing reads is a dead end. A writer
(`write_csv` and the other `output` tools) and `assert_rows` count as reading.

The loader refuses any key it does not know, at every level: the top of the file (`name`, `steps`,
`lanes`, `containers`), a step (`id`, `tool`, `config`, `inputs`, `lane`, `stage`, `container`,
`why`), a lane (`id`, `title`, `order`) and a container (`id`, `title`). A misspelt key would
otherwise be dropped without a word. The refusal names the key and suggests the one you probably
meant. `stage` is free text, so a misspelt stage is not caught: it draws as a stage of its own.

**A file written for an older version of the library** may use names that have since been renamed
(`groups`, a join's `matched` port, `strip()` and others). The loader refuses it, says what each old
name is now called, and names the command that rewrites the file:

```bash
dantron-etl migrate pipelines/          # a dry run: what would change, file by file
dantron-etl migrate --write pipelines/  # apply it
```

`python -m dantron_etl.migrate` is the same command.

It edits the file's text, so comments, layout and `why` text are kept exactly. Pass the rules files
too: an expression in one is migrated the same way. Python code is not rewritten; the command
prints the renamed Python names to change by hand.

**`why` is required to be useful.** It is the sentence a reader sees next to the number. Write what
the step decides and why that is the right decision, not what the configuration already says.

### 4.1 Ports

A step's inputs and outputs are **named frames**, not a single value. `inputs` wires one upstream
port to one of this tool's input ports:

```yaml fragment
inputs:
  left: orders.rows
  right: customers.rows
```

Every declared output port always exists, empty-but-typed when nothing reaches it. Wire the ports
you need and leave the rest unwired — nothing is lost silently, because an unread port is visible in
the run.

The ports that surprise people:

| tool | in | out |
|---|---|---|
| `filter` | `rows` | `true`, `false` |
| `join` | `left`, `right` | `joined`, `left_only`, `right_only` |
| `remove_duplicates` | `rows` | `unique`, `duplicate` |
| `expand_date_range` | `rows` | `rows`, `unexpanded` |
| `limit_rows` | `rows` | `rows`, `dropped` |
| `union` | `top`, `bottom` | `rows` |

`join` with `how: left` still writes to `joined` — `how` decides only which rows reach `joined`,
and the orphan ports answer their own question either way. So a left join reads `joined`; the rows
that paired with nothing are *also* on `left_only`, which is where an orphan check comes from free.

`expand_date_range`'s second port is not tidiness. A row it cannot expand does not disappear — the
obvious implementation turns it into **one row with a null period**, which looks like a real period,
carries the whole figure, and lands in a report as a month that does not exist. `unexpanded` is
where those go.

### 4.2 The expression language

Columns are `[name]`. The language is parsed, whitelisted and compiled — it is never `eval`'d, and
it never will be, because a pipeline file is something a non-developer edits and commits.

```
[amount] > 0 and [status] = 'OPEN'
coalesce([discount], 0.0)
concat('order ', [number])
regex_replace(lower([name]), '[^a-z0-9]+', ' ')
add_months([starts_on], [months] - 1)
format_number([total], 2, ',', '.')
uuid5('6ba7b810-9dad-11d1-80b4-00c04fd430c8', concat([code], '|', [period]))
fill('Fee is {pct} of {base}', 'pct', [pct_text], 'base', [base_label])
[placed_on] >= date'2025-01-01'
```

Available functions: `coalesce`, `round`, `year`, `month`, `day`, `quarter`, `day_of_week`,
`add_months`, `add_days`, `months_between`, `days_between`, `make_date`, `month_end`, `month_start`,
`parse_date`, `format_date`, `from_epoch`, `local_time`, `with_zone`, `abs`, `floor`, `ceil`, `sign`, `mod`, `least`, `greatest`, `nullif`, `lower`,
`upper`, `trim`, `len`, `left`, `right`, `substr`, `split_part`, `pad_left`, `pad_right`,
`starts_with`, `ends_with`, `contains`, `regex_extract`, `regex_replace`, `regex_match`, `concat`,
`format_number`, `uuid5`, `fill`, `today`, `run_started`, `run_started_utc`.

**The run's date.** `today()` gives the date the run was given, the same in every row and every
step: `[due_on] < today()`. It never reads a clock itself. The command reads the date once when a run
starts, in the time zone `etl-project.yaml` states (`time_zone: America/New_York`), and saves it with
the run; `--as-of 2026-11-30` gives a date instead, to repeat a past run. A pipeline calling
`today()` with neither is refused. A chain reads one date for all its pipelines. When the rules also
hold `as_of` (as a chain's parameter often does), the two must be the same date or the run is
refused. A cached frame from a step that calls `today()` carries the date, so a resumed run on
another date is refused. In Python, give the date to `load_pipeline(..., as_of=date(2026, 11, 30))`.
In `read_table`'s `where`, `today()` and a value worked out from it alone are worked out here and
sent as a value, never the database's own clock: `[loaded_at] >= add_days(today(), -120)` reads the
last 120 days. In a chain's `derived` values, `today()` gives the chain's one date.

**The moment the run started.** `run_started()` gives the moment the run started, by the computer's
clock, to the whole second, as a date and time with no zone: Alteryx's `DateTimeNow`, but read once
for the whole run, so every row and every step gives the same moment. `--as-of` does not move it;
use it where the real clock is the point. `format_date(run_started(), '%Y%m%d_%H%M%S')` names a
folder for each try, `20261202_133646`. Its date is `make_date(year(run_started()),
month(run_started()), day(run_started()))`; compare that with a date column, since a date compared
with the moment itself counts as midnight. It is never asked for. A chain reads it once and gives
every pipeline and every derived value the same moment, and a chain's digest covers a derived
value from it by its expression, so a plan confirmed a minute before it runs still matches. The run
saves it (`run_started` in `run.json`). A step calling it is fingerprinted with it, so a cached
frame from another run is refused. It is not taken in `read_table`'s `where`. In Python,
`load_pipeline(..., run_started=datetime(2026, 12, 2, 13, 36, 46))` fixes it.

**The same moment in UTC.** `run_started()` is local time with no zone, so it cannot be compared
with an instant from the data. `run_started_utc()` gives the same moment as an instant in UTC, the
type `from_epoch()` gives: `from_epoch([saved_at], 's') >= add_days(run_started_utc(), -3)` keeps
what was saved in the last three days, whatever zone the computer is in. Everything above holds for
it too: read once, the same in every step and every pipeline of a chain, never moved by `--as-of`,
saved as `run_started_utc` in `run.json`. The clock is read with its UTC offset, so the instant is
exact even in the hour a clock repeats in autumn. A moment given in Python needs its offset:
`run_started=datetime.now().astimezone().replace(microsecond=0)`. A moment with no offset still works
for `run_started()`, and a flow calling `run_started_utc()` is refused with it by name.

**Dates.** `months_between(start, end, counting)` and `days_between(start, end, counting)` count
whole months or days between two dates, signed, with `counting` either `'inclusive'` (both ends
count, so the same day is 1) or `'elapsed'` (completed units only). They give exactly what the
`date_diff` tool gives, from the same code. `make_date(year, month, day)` builds a date from three
whole numbers and gives null when they name no date, such as 30 February; it is `assemble_date`
with `on_invalid: set_null`. `month_end(date)` is the last day of that date's month. All four take
dates; a timestamp in a time zone is refused, so cast it to `Date` first with `cast_columns` and
its `in_zone`, which chooses the day. Use
these instead of casting dates to whole numbers to subtract them: `days_between([from], [to],
'elapsed')` says what it counts, and a date cast to a number is a count of days since 1970 that a
reader has to know to trust.

`month`, `day`, `quarter` and `day_of_week` read a part of a date, as `year` does, and give a whole
number. `day_of_week` counts the ISO way: Monday is 1 and Sunday is 7. `add_days(date, count)` moves a
date by whole days, as `add_months` moves it by months; a count of more than 106,751 days stops the
step, because the engine cannot move a date that far exactly. A count that takes a date past what
the engine can hold stops `add_months` the same way. `month_start(date)` is the first day of
the month. `parse_date(text, format)` reads text as a date in a format written in the file, such as
`'%d/%m/%Y'`. A null stays null. Text that does not match the format, or names no real date, stops
the step and names the values: it never becomes a blank date. A format without a day, such as
`'%Y-%m'`, is refused when the file loads; write `parse_date(concat([period], '-01'), '%Y-%m-%d')`.

`format_date(date, format)` writes a date or timestamp as text, the other way round:
`format_date([report_date], '%Y%m%d')` gives `20261130`. A month's name comes from `'%B'`
(`November`) or `'%b'` (`Nov`); there is no separate `month_name`. Month and day names are English
on every computer. The format may use `%Y` `%y` `%m` `%d` `%B` `%b` `%A` `%a` `%j` `%H` `%M` `%S`
and `%%`. Any other part is refused when the file loads: `%c` and `%p` follow the computer's
language settings, and `%-d` is read by some computers and not others. So is a time of day (`%H`,
`%M`, `%S`) on a `Date`, which has none. A null stays null; a timestamp in a time zone is written
in its own zone.

**Moments and time zones.** `from_epoch(count, unit)` turns a count since 1970-01-01 UTC into a
moment in UTC. The unit is `'s'`, `'ms'` or `'us'`, written in the file:
`from_epoch([created_ms], 'ms')` turns `1767225600000` into 2026-01-01 00:00 UTC. The count must be
a whole number; read text holding one as `Int64` first with `cast_columns` (the cookbook has the
recipe for `/Date(1767225600000)/`). A null stays null. A count that lands outside the years 1 to
9999 stops the step and names the values; it usually means the unit is wrong.

`local_time(moment, zone)` gives the time a clock in `zone` showed at that moment, clock changes
included: `local_time([paid_at], 'America/New_York')`. The answer is a timestamp with no zone. That
is on purpose: a report shows a local time, a spreadsheet cell cannot hold a zone, and `month_end`
and `days_between` take a timestamp only without one. Keep the moment in its own column for
anything that needs the instant. A timestamp with no zone is refused, unless a third argument says
the zone its times were written in: `local_time([paid_at], 'America/New_York', 'UTC')`. A time the
clocks in that zone skip, or show twice, then stops the step; it is never guessed. Both zones are
names such as `UTC` or `Europe/London`, written in the file and checked when it loads. A date, text,
and a third argument beside a timestamp that already has a zone are refused. To go the other way, and
give a timestamp with no zone its zone, use `with_zone`.

`with_zone(moment, zone)` says which zone a timestamp with no zone was written in, and gives the same
moment as a timestamp in that zone: `with_zone([paid_at], 'UTC')`. Use it before writing to a
database column declared `timestamp with time zone`, which `write_table` and `publish_tables` refuse
a timestamp with no zone for. A null stays null and the time unit is kept. A time that zone's clocks
skip, or show twice, stops the step and names the rows; `'UTC'` never does. The zone is a name
written in the file and checked when it loads. A timestamp that already has a zone is refused: to
show it on another zone's clock, use `local_time`. A date, text and a number are refused too.

**Numbers.** `floor` and `ceil` go down or up to a whole number and keep the number's type, so a
`Decimal` stays a `Decimal`. `sign` gives -1, 0 or 1. `mod(a, b)` is the remainder with the sign of
`a`, as SQL's `MOD` and Alteryx's `Mod`: `mod(-7, 3)` is -1, where the engine's own `%` would give 2.
`mod` by zero stops the step, as `/` by zero does. On a `Decimal` it is exact, with the larger of the
two places: `mod(812.40, 3)` is 2.40. `least` and `greatest` take two or more values of one kind and skip nulls, as PostgreSQL does:
only all nulls give null. `nullif(a, b)` is null where `a` equals `b`, otherwise `a`;
`nullif([code], '')` turns empty text into a null.

**Text.** `left`, `right`, `substr`, `split_part`, `pad_left` and `pad_right` count characters, so an
accented letter or an emoji is one. Every count is a whole number written in the file, never a
column. `left([code], -2)` is all but the last two characters, as in SQL. `substr(text, start,
length)` counts `start` from 1; leave out `length` to run to the end. `split_part([ref], '-', 2)` is
the second part; past the last part it gives empty text, and a negative number counts from the
end. `pad_left([account], 6, '0')` pads to six characters with zeros and never cuts a longer value,
which is why it is not SQL's `lpad`, which does.

`trim` removes the spaces at the start and end of text. Unlike Excel's `TRIM`, it leaves the spaces
inside the text alone.

`format_number(value, decimals, thousands_separator, decimal_separator)` writes a number as text:
`format_number([total], 2, ',', '.')` gives `651,623.80` and `format_number([total], 3, '.', ',')`
gives `123.456,789`. All four arguments are required; the last three are written in the file, never
taken from columns. It gives the digits `round` gives (section 5). It works a row at a time, so use
it at the end of a flow, on the rows somebody reads.

`uuid5(namespace, value)` makes a stable 36-character id from text (RFC 4122 version 5), the same
on every run and every computer. Use it where the natural key is several columns.

- Build the value with `concat` and a visible separator:
  `uuid5('6ba7b810-9dad-11d1-80b4-00c04fd430c8', concat([code], '|', [period]))`. Without the
  separator, `('ab', 'c')` and `('a', 'bc')` get one id.
- The namespace is a UUID typed into the file, never a column. Make one per flow, once
  (`python -c "import uuid; print(uuid.uuid4())"`), and never change it: that changes every id.
- The value must be text. A number is refused, because `1` and `1.0` would be one value and two ids.
- It works a row at a time (about five microseconds a row). Derive the id once, where the key is
  built, not in every step that joins on it.

`fill(template, name, value, ...)` fills named placeholders in text. The template holds `{name}`
where a value goes; then comes a name and its value for each placeholder:
`fill('Fee is {pct} of {base}', 'pct', [pct_text], 'base', [base_label])` gives
`Fee is 15% of revenue`.

- Each name is quoted, written in the file, and made of letters, digits and underscores. Names
  match exactly, case included. A name given twice is refused.
- Every value must be text. Write a number as text first with `format_number`.
- Every placeholder must be filled. When the template is written in the file, a placeholder with
  no pair, a pair the template never uses, and a brace on its own are refused when the file loads.
  When the template comes from a column, a row holding a placeholder no pair fills stops the step,
  naming the placeholder and the rows.
- `{{` and `}}` write one brace: `fill('{{draft}} {a}', 'a', [code])` writes `{draft}` as it is.
- A value is put in as it is, never read for placeholders of its own.
- A null template or a null value gives null, as `concat` does.
- It is not one of the functions a `write_excel` formula may use.

Operators: `and`, `or`, `not`, `+`, `-`, `*`, `/`, `=`, `!=`, `<`, `<=`, `>`, `>=`, `in`,
`is null`, `is not null`.

**Row references belong to `multi_row_formula` alone.** There, `[Row-1:amount]` is `amount` one row
up and `[Row+2:amount]` two rows down, from 1 to 1000 rows. Every other tool reads `[Row-1:amount]`
as a column of that whole name, which the input does not have, so it is refused.

**Extend it by whitelisting a function, never by growing syntax.** There are no user-defined
functions, no attribute access, no subscripting, no lambdas. Those are refused by name, and that
refusal is a security boundary rather than a preference.

Loading checks an expression's syntax and the names it uses. Its types are checked when its step
runs, against the frames that actually arrived and before the step reads a row:
`upper([quantity])` on a number loads, and is refused when that step starts, not inside the query
engine. In a long flow that can be minutes into a run, so `until=` (§7b) is the quick way to try a
new step.

Some expressions that look reasonable never give the answer they seem to, and are refused:

- `[code] = null` is null on every row, so a filter keeps nothing. Write `[code] is null`.
- `regex_extract([ref], '[0-9]+', 1)` asks for group 1 of a pattern with no parentheses, which
  would be null on every row. Write `'([0-9]+)'`, or ask for group 0, the whole match.
- A timestamp compared with a date reads the date as midnight at its start, so
  `[posted_at] <= date'2025-01-31'` leaves out the 31st after midnight and `[posted_at] =
  date'2025-01-31'` is almost never true. `>=` and `<` mean what they say and are allowed; for the
  rest, cast the timestamp to `Date` first, or write the range as `>= start and < next day`.
- A `#` outside quotes is not a comment; put notes in the step's `why`.

**Only some fields are expressions, and it matters.** A tool's template says which: `filter`'s
`predicate`, `formula`'s `value`, `case_when`'s `when`, `then` and `otherwise`, `group_by`'s
aggregation `value`, `assert_rows`' `predicate`, and the equivalents in the rest. `help()` prints
the type of every field. Everything else — a path, a pattern, a sheet name, a column name, a schema,
a table — is a plain string and is read by whatever consumes it, not by this language. That
distinction is what decides how a `${rules.*}` reference is written into a field; see section 5.

### 4.3 Tool or function?

The dividing line, and it answers "should this be a new tool?" generally:

> **A tool reshapes the frame. An expression function computes one column.**

| capability | home |
|---|---|
| extract one group from a pattern | `regex_extract`, a function |
| extract *named* groups | `regex_extract_groups`, a **tool** — N columns from one pattern is a reshape |
| replace by pattern | `regex_replace`, a function |
| test a pattern | `regex_match`, a function |

This rule makes the library **smaller**, not bigger, and keeps every configuration unconditional —
no field that only applies when another field holds a particular value.

---

### 4.4 Containers

A flow of any size is unreadable as a list of steps. `containers` names boxes and each step says which
box it is in:

```yaml fragment
containers:
  - {id: read_accounts, title: "Fetch the account list and put its header row back"}

steps:
  - id: accounts_raw
    tool: read_table
    lane: sources
    stage: parties
    container: read_accounts
```

On the drawn page a container is a titled box its steps sit inside, which a reader can close to a
single bar. That is the whole point: a box a reader can shut is a part of the flow they have decided
they do not need to look at today.

**What the loader refuses**, before a single step runs:

| | |
|---|---|
| a `container` naming no declared container | a typo is refused, never quietly ignored |
| a container with no members | it would draw as an empty box |
| a blank or whitespace title | the title is the only thing a closed container shows |
| a container whose steps sit in two different lanes | a box spans one lane; two is a drawing that cannot be laid out |

**How to draw the boundaries.** A container is *one idea a person can name*. If the title needs an
"and then", it is two containers. Three to eight steps is the usual size; a run of near-identical
steps is one container however many it is. Steps in a container need not feed one another -- "read
the three source tables" is a fine container. And not every step belongs in one: a single assertion,
or the one big join everything converges on, reads better loose.

**The title is the point.** It is what a reader sees *instead of* six boxes, so it follows §4b: plain
words, what the steps produce, no vocabulary from this library. Sentence case, no full stop, under
about seventy characters.

A container is a way of reading the flow. It changes nothing about what runs, in what order, or what
any step produces -- `container` is not part of a step's fingerprint (§7b), so boxing an existing flow
does not invalidate a cache.

---

## 4b. How to write a `why`

A finance person reads these on a page while tracing what happened to a number. They are not
comments for whoever edits the file.

The first version of one real pipeline had 672 of them and the reader's verdict was:

> I can see that this is so obviously AI-generated that it's really hard for the average human to
> follow.

Here is what he was reading. It is accurate, and it is bad:

> One row per client and column. The melt is told what it is melting, because the columns to the
> right of the months genuinely are not figures and cannot be named here to keep them out. Those
> come back empty and are dropped by the join below, which keeps only the columns whose header
> stated a date -- so an empty cell here never reaches a published figure, and the count of them is
> reported rather than swallowed.

And the same step, rewritten:

> Turns the workbook's wide layout into one row per client per column, so each monthly figure sits
> on its own row.
>
> The melt is told which columns hold figures. The columns to the right of the months hold notes and
> names, so they come back empty here and are dropped by the join below, which keeps only
> columns whose header is a date. The count of emptied cells is reported rather than hidden.

### The order to write it in

The page shows a `why` as **one paragraph**, so write it to read as one. Tell the reader why before
what, and give the map before the details. Use this order, and leave out a part that has nothing to
say:

1. **Where it sits.** Open with "<series name>, step N of M." On a series' first step, say in one or
   two sentences what the whole series achieves.
2. **Why it is there,** in the reader's business words.
3. **What changes,** as the reader sees it:
   - rows in and rows out, and why the count changes;
   - **every new column**: its plain meaning, an example value, and whether anything later uses it;
   - columns that only pass through: "ignore them here".
4. **What each output holds** (`true` and `false`, `joined`, `left_only` and `right_only`, `unique`
   and `duplicate`), including when one is unused.
5. **Reading it:** what is normal and what is a warning sign; where to look when a count is
   misleading; an everyday or spreadsheet comparison when the mechanics are surprising.

For an `assert_rows` step, write "Safety check: stops the whole run if …", then what it protects
against, then how to fix the cause.

A simple step (sort, rename, select, write) keeps the series opening, then needs one or two
sentences. Most steps are these. Do not write a paragraph about a rename.

An example, the first step of a series:

> Catch-up, step 1 of 8. These eight steps add the partners you typed in the Catch-up box to this
> week's debit, even when their schedule says they are not due. This step turns what you typed into
> a table, one row per name: "PARTNER A;PARTNER B" gives two rows, and nothing typed gives none. It
> adds catch_up_name, each name as typed with the spaces at either end removed. Step 2
> (catch_up_named) puts it in capitals so it can be matched to the partner list.

### The rules

- **Never quote one run's counts** ("56 in the latest run"). They go stale, and the page shows the
  real count. Use rule-like examples: "one name gives one row"; "if three partners share a name, each
  repayment appears three times".
- **When you refer to another step, give its number and its id:** "step 7 (`with_catch_up`)". Every
  series has a step 7.
- **Short sentences, one idea each.**
- **Everyday words** wherever they mean the same thing.
- **Be concrete.** Name the actual column, file or figure rather than speaking abstractly.
- **Keep the reader's own vocabulary.** The words their business already uses -- order, payment,
  period, exchange rate, account code -- are theirs, not jargon.
- **Cut the library's vocabulary.** A reader does not know or care about the envelope, the port, the
  seam, what is anchored or pinned, what something is measured against, or what "reaches", "lands",
  "carries" or "is swallowed". These read as technical decoration and are the main thing that makes
  a description hard going.
- **No ceremony.** Not "it is important to note", "notably", "crucially".
- **No inflated words.** Not leverage, facilitate, utilise, robust, holistic, paradigm.
- **Do not compress several complicated ideas into one sentence** to be brief. If it needs two
  sentences, write two.

### What not to do

Do not restate the configuration; explain what it means. The configuration is already shown beside the description on the
page, so `"Filters where [type] = 'SALE'"` tells the reader nothing they cannot see. Say what that
filter is *for* -- "Only what the business sold. Money it spent is counted elsewhere."

Do not describe how the step is assembled. A reader tracing a figure wants to know what happened to
it, not which tool was configured how.

Do not claim a check always passes, or that a figure is always present. Descriptions outlive the
data they were written against.

## 5. Rules that bite

Each of these has caught a real pipeline.

### YAML will rewrite your words

- **A plain scalar cannot contain `": "`.** `why: The month becomes text, for one reason: a heading
  is text.` is a parse error, and it is reported thousands of lines from where you are looking. Use
  a block scalar (`>`) whenever the text holds a colon followed by a space.
- **`true`, `false`, `yes`, `no`, `on`, `off`, `null`, `~` and their case variants are not
  strings.** `on: [id]` becomes the boolean `True` as a key. Enum values in this library are chosen
  to avoid all of them, and the conformance suite refuses any new one that does not — but your own
  values are your problem.
- **Backslashes depend on how you quoted the string.** In a double-quoted scalar, `"\\b"` becomes
  `\b`, which is what a regex wants. In a block scalar (`>` or `|`) escapes are not processed, so
  `\\b` stays two characters and **matches nothing while reporting success**. Put patterns in
  double-quoted scalars.
- **A comma inside a flow mapping ends the value.** `{from: total, to: Derived, all contacts}` is
  not a two-entry mapping with a comma in the second value — it is a three-entry mapping, and the
  third key is `all contacts`. Quote any value holding a comma: `to: "Derived, all contacts"`.

### Text

- **Double a single quote to put one inside a string.** Single quotes are the only way to write
  text — double quotes are refused, so there is one spelling rather than two — and a quote inside
  the text is written twice, the way SQL and Excel write it. `'O''Brian'` is the seven characters
  `O'Brian`, and `''''` is one quote. There is no backslash escape, deliberately: a backslash means
  different things depending on how the surrounding YAML was quoted, and that is not something a
  person editing a flow should have to hold in their head. A doubled quote is an escape only when
  the string carries on past it, so `''` on its own is still the empty string.
- **A `${rules.*}` reference is quoted and escaped for you in an expression field, and only
  there.** In a field the tool declares as an expression (section 4.2 lists them), both
  `[code] = ${rules.kept_code}` and `[code] = '${rules.kept_code}'` resolve to a predicate matching
  exactly the rule's value, apostrophes and all, and `date'${rules.start_month}'` puts the date
  inside the tag. Never escape a rule value yourself there: state the value as it really is, and
  the loader spells it. A number, and a list of numbers, stay numbers rather than being quoted into
  text. A number from a rules file or the project settings file is written as you wrote it, so
  `rate: 1.10` beside an exact decimal column counts 2 places, as `1.10` typed into the expression
  does. A rule written `2` stays a whole number.
- **In every other field the reference gets the rule's value and nothing added.** A pattern, a
  path, a sheet name, a column name, a schema and a table are not expressions, so
  `pattern: "(?P<period>${rules.period})"` gets the pattern itself and
  `path: "out/${rules.holder}_figures.csv"` gets the file name you meant. A quote spliced into one
  of those would not be an escape; it would be a character to match, or a character in a file name.
- **A rule whose value is a truth value or a null cannot sit inside quotes.** Outside them, in an
  expression, `${rules.enabled}` becomes `true`, `false` or `null` — this language's own spelling.
  Inside them you asked for text, and `wanted: no` in a rules file is not text: YAML turned it into
  the boolean before the loader saw it. That is refused by name at load rather than resolved to the
  five characters `False`, which would match nothing while reporting success. Quote the value in
  the rules file.
- **A list rule is written as a list after `in`.** `[region] in ${rules.regions}` with
  `regions: [A, B]` becomes `[region] in ('A', 'B')`. An empty list is allowed and becomes
  `in ()`, which keeps no row; `not in ()` keeps every row with a value. A chain parameter holding a
  list takes `--set regions="A;B"` for one run, and `--set regions=` for none.
- **A reference that is the whole field takes the rule's value and its type, in any field.** A list
  stays a list, a number stays a number, and a string arrives exactly as written — including a
  string that is itself an expression, which is how a whole predicate can be stated as a rule.
- **`regex_replace`'s replacement is literal text, not a template.** `$1` is the two characters
  `$1`, not the first group, so a replacement of `$5.00` stays `$5.00`. To rearrange what a pattern
  matched, pull the pieces out with `regex_extract` and join them with `concat`.
- **`round` rounds a half away from zero, as a spreadsheet's ROUND does, on the number as you read
  it.** `round(2.5, 0)` is `3`, `round(-2.5, 0)` is `-3` and `round(0.125, 2)` is `0.13`. A double
  cannot hold `1.005` (it holds `1.00499999999999989...`), yet `round(1.005, 2)` is `1.01`: a
  decimal is read to 15 significant digits, the precision a spreadsheet works to, so a value that
  differs from a half only past its fifteenth digit is a half. That also catches arithmetic:
  `476.725` computed as `476.72499999999997` still rounds to `476.73`. When the digit you round on
  lies past the fifteenth significant digit, the value comes back unchanged. A whole-number column
  is unchanged; an exact decimal column rounds its own digits the same way.
- **`format_number` writes what `round` gives**, so the two never disagree: `-15.215` at two places
  is `-15.22` from both. A negative figure that rounds to zero keeps its minus sign, `-0.00`.
- **`uuid5` on a key with a missing part gives a null id, not an id.** A null anywhere in the value
  — straight from a column, or through the `concat` that builds the key — makes the whole id null,
  the way `concat` itself already behaves. The alternative is worse than it looks: hashing a
  stand-in would put *every* row missing that part under one real-looking id, which reads
  downstream as a legitimate key with several rows behind it rather than as data that was never
  there. A null id matches nothing and shows up as a null in a count, which is a question somebody
  asks. If a missing part should still produce an id, write the substitution where a reviewer sees
  it: `uuid5('...', concat(coalesce([code], 'none'), '|', [period]))`.
- **`format_number` writes a figure that is not a number as blank, not as a number.** Infinity and
  not-a-number can still arrive from a source, even though a division by zero inside a step now
  stops it (section 6). Formatting either gives null — an empty cell — because a figure that cannot
  be stated is stated as absent, the same answer a null gets. Use
  `coalesce(format_number([ratio], 2, ',', '.'), 'n/a')` if the report needs a word there instead.

### Columns

- **A blank name for an output column is refused by every tool that takes one.** Empty, or nothing
  but whitespace -- a non-breaking space pasted from a spreadsheet counts, and is the one you
  cannot see -- in `formula`'s `columns[].name`, `group_by`'s `aggregations[].name`, the `output`
  of `assemble_date`, `case_when`, `date_diff`, `multi_row_formula`, `normalize_text` and
  `record_id`, `unpivot`'s `names_to` and `values_to`, `expand_date_range`'s `period_column`,
  `rename_columns`' `to`, `make_groups`' `record_column` and `group_column`, `running_total`'s
  `columns[].output`, and `regex_extract_groups`' `position_column` and `match_number_column`. A column called `   ` cannot be referenced later — `[   ]` is not something
  you can write — and it reads as an unnamed column in every rendering, so the step that wrote it
  reports success and the step after it cannot see what it produced. The rule is about a name that
  is *nothing*, not one that is unusual: `" total "` keeps its spaces and is written as spelled.
  The refusal is the same sentence whatever `replace` says, because a blank name is wrong either
  way.
- **`replace: true` on a column that is not there is a refusal, not a no-op.** Both `case_when`
  and `formula` take the flag, and it is a statement that the column is there to be written over. A
  misspelled name fails the run instead of quietly writing a new column and leaving the one you
  meant to repair with its old values. Without the flag, a name the input already carries is
  refused; with it, the column is written where it already was, and the cases read the values that
  were there before the step ran — so a case may read the column it writes. Reading the old values
  is not the same as keeping them — the column is written in full, so a row no rung reached takes
  `otherwise`, or null when there is none. A ladder that repairs three rows and has no `otherwise`
  nulls every other row of the column.
- **Every entry in one `formula` step reads the input as it arrived.** An entry cannot read a
  column an entry above it adds (that is refused: the column is not on the input), and an entry
  reading a column an entry above it *replaces* gets the old value. Replace `amount` with
  `[amount] * 2` and compute `total` as `[amount] + 1` in the same step, and 10 gives 20 and 11.
  This is SQL's `SELECT`, not Alteryx's Formula tool, which works top to bottom. `case_when` with
  `replace` reads the old values the same way. To read a value a step computes, use a second step.
- **A tool must not mutate its input.** The boundary checks each input frame's schema before and
  after a step and refuses a change, because the walkthrough shows every intermediate and an
  in-place edit makes an earlier step display columns it never produced.

### Types

- **The integer literal in an expression is 32-bit.** `0` and `1` in a `formula` give a narrower
  column than a database's `BIGINT`. It is the right width for a rank or a small count; use
  `cast_columns` when the width itself matters. A `sum` in `group_by` or `cross_tab` keeps the
  32-bit type, and a total too large for it stops the run. Arithmetic inside an expression is not
  checked that way: `year([d]) * 10000000` wraps round to a wrong number, so cast to `Int64` first.
- **`len()` gives an unsigned whole number.** Arithmetic on it, or on any unsigned column, is done
  as a signed 64-bit number, so `len([code]) - 5` is -2 for a three-letter code rather than wrapping
  to about four billion.
- **A decimal becomes a whole number only when it already is one.** `cast_columns` (and `unpivot`'s
  `values_type`) reads `12.0` as `Int64` 12, but stops on `1.99`, naming the column and the values,
  because the engine would cut it to `1` without a word. Round it first: `round([seats], 0)`.
- **`Decimal` is the exact type, and its places are written beside it.** `{type: Decimal, places: 2}`
  names a column that holds figures such as 812.40 exactly: 38 digits in all, `places` of them after
  the point, from 0 to 38.
- **`cast_columns` converts to `Decimal` without rounding.** Text written as plain digits (`-12.50`),
  whole numbers, exact columns of other places and floats all convert, but only a value that fits:
  `'1.005'` does not fit 2 places, so the step stops and says to `round` first, or under
  `on_invalid: set_null` empties, counts and marks it. A float is read to 15 significant digits, so
  `0.1 + 0.2` becomes `0.30`. Back to `Float64`, each value lands on the nearest double.
- **`read_csv` reads `Decimal` only where `column_types` says so**, with its `places`. A figure is
  otherwise worked out as `Float64`; nothing is guessed to be exact. Each value must be plain digits
  that fit the places (`1.005` at 2 places, `1e3` and `+1.25` stop the run), and a blank field is
  null. A column `write_csv` wrote from an exact column reads back as itself.
- **`unpivot` stacks exact columns of different places at the larger places.** `1.50` beside
  `0.0725` comes out as `1.5000` and `0.0725`. An exact column beside a `Float64` column is refused,
  naming the float column: convert one side with `cast_columns`. `values_type: Decimal` with
  `values_places: 2` reads every turned column exactly, by `cast_columns`' rule.
- **A total of an exact column is exact, at the column's places.** `sum`, `min`, `max`, `first`,
  `last` and their `_non_null` forms in `group_by` and `cross_tab` keep the places, with 38 digits in
  all, on every engine version, even when the source held fewer digits.
- **An exact total that needs more than 38 digits stops the step.** A `sum` in `group_by` or a
  cell in `cross_tab` past 38 digits (at 2 places, 36 before the point) names the group and the
  column instead of giving the wrong number the engine would. Convert to `Float64` for figures that
  large, or round to fewer places first.
- **A running total must fit at every row, not only the last.** `running_total` of an exact column
  gives exact totals at its places, with 38 digits in all; of a whole-number column, `Int64` totals.
  A running value past 38 digits, or past `Int64`'s range, stops the step naming the group and the
  column, even when a later row brings the total back inside.
- **Exact keys pair by value.** `join` pairs a `Decimal` key with a `Decimal` key of other places
  (1.50 with 1.5000) and with a whole-number key (5.00 with 5), as SQL's `=` does; the key on
  `joined` keeps the left side's type. `make_groups` treats two `Decimal` columns of different
  places the same way, writing the records at the larger places. A `Decimal` key beside a `Float64`
  key is refused, naming the float column: convert one side with `cast_columns` first.
- **`union` stacks `Decimal` columns of different places at the larger places.** 0.07 over 0.0725
  comes out as 0.0700 and 0.0725. Nothing is rounded. A `Decimal` column over a `Float64` or a
  whole-number column is refused, as every other type difference is.
- **A Postgres `numeric(p,s)` column arrives as `Decimal` with s places**, whatever its values, and an
  empty table's does too. A `numeric` with no places stated arrives at the most places any of its
  values has, so the type can change from night to night: declare the places at the source. A value
  past 38 digits, or `NaN`, stops `read_table` naming the column. SQLite has no exact type.
- **A database's `numeric(p,s)` column takes a number only when every value fits.** `write_table`
  and `publish_tables` check each value against s places and p digits before anything is written,
  because the database would round the rest without a word. A `Float64` is read to 15 significant
  digits first (10.25 fits `numeric(12,2)`, 10.255 does not). A `Decimal` column never goes into a
  `double precision`, `real` or `float` column; `cast_columns` it to `Float64` first. A `Float64`
  into a float column is written as it always was.
- **A Postgres timestamp column takes a timestamp whose zone matches it.** `write_table` and
  `publish_tables` refuse a timestamp with no zone for a `timestamp with time zone` column, because
  the database would read it in the login's own zone: write `with_zone([col], 'UTC')` first. A zoned
  timestamp for a plain `timestamp` column is refused too: write `local_time([col], 'zone')` first.
  Both are refused before anything is written, with rows or without. `publish_tables`' stamp is a
  moment in UTC in a zoned column, the UTC clock time in a plain one. SQLite has no zone types.
- **`write_excel` writes a `Decimal` column when a cell keeps every value.** A cell holds a double,
  which keeps 15 significant digits, so a value with more (12,345,678,901,234.56) refuses the column,
  naming the rows: round it upstream, or cast it to `String`. A rule for `type: Decimal` in
  `formats`, `widths` or `wrap` reaches every `Decimal` column, whatever its places; a `Float64`
  rule does not. `write_csv` writes a `Decimal` with every place it holds.
- **The viewer names an exact column by its places.** A column heading reads `Decimal, 2 places`,
  as a flow writes the type, and each cell shows the digits as held (`58.899000`), never a rounded
  or scientific spelling. A saved run's `ports.json` records the type the same way.
- **Arithmetic on an exact column is exact.** `+` and `-` give the larger of the two places:
  `[amount] + 0.0725` on 812.40 is 812.4725. A number typed in the expression is exact as written,
  so `1.10` has 2 places, and a whole number counts as 0 places. An answer that needs more than 38
  digits stops the step and names the rows; it never rounds or wraps round.
- **`*` adds the two places, and never rounds.** 812.40 × 0.0725 is 58.899000, six places. Places
  grow quickly in a chain of products, and a product whose places pass 38 is refused when the step
  starts. Round one side first, such as `round([rate], 4)`, when a figure only needs so many.
- **A calculation of typed numbers alone is exact beside an exact column:** `[amount] * (1 + 0.0725)`
  multiplies by exactly 1.0725, and `1 / 3` there is 0.3333333333333333 by the division rule.
- **`/` gives 16 places, or more if either side has more,** and rounds the last place half away from
  zero: 100.00 / 7.00 is 14.2857142857142857. Round the answer to the places you report. At 16 places
  each side may have at most 22 whole digits; a larger one stops the step.
- **`round(x, n)` on an exact value gives exactly `n` places**, half away from zero: `round(58.899000,
  2)` is 58.90 and `round(1.5, 2)` is 1.50. `n` runs to 38. Apart from the last place of a division, it is
  the only place an exact figure is rounded.
- **An exact value never meets a float.** `[amount] + [ratio]`, `[amount] = [ratio]`,
  `coalesce([amount], [ratio])` and every other function that combines values stop the step when
  `amount` is `Decimal` and `ratio` is `Float64`, naming the float. Convert one side first with
  `cast_columns`. A whole number or a typed number beside an exact value is exact:
  `coalesce([amount], 0.0)` gives 0.00 where `amount` is blank.
- **Exact values compare by value.** 1.50 equals 1.5000, and `[amount] in (1.5, 812.4)` matches
  1.50 and 812.40. Nothing is rounded to match: 0.12 is not in `(0.125)`.
- **`case_when` with an exact branch writes every branch with the largest places among them.** A
  whole number or a typed number (`then: "0.0"`) is exact there; a `Float64` branch is refused.
- **A date cast to a number is a count, and its unit depends on the type.** `cast_columns` turns a
  `Date` into the days since 1 January 1970, and a `Datetime` into a count in the column's own time
  unit (microseconds for one this library typed; a source may use nanoseconds). To count the days
  or months between two dates, use `days_between` / `months_between` or the `date_diff` tool, which
  say which they count.
- **A format rule for `Int64` reaches every whole-number column**, including the `Int32` column an
  integer literal gives. A rule for `Float64` does not reach a `Float32` column: cast it to
  `Float64`, or name the column in the rule.
- **Which day a timestamp in a time zone falls on depends on the zone, so you state it.** 23:30 on
  31 January in Toronto is 1 February in UTC. `cast_columns` to `Date`, `date_diff` and
  `expand_date_range` refuse such a timestamp unless `in_zone` says which zone's calendar to use:
  `in_zone: UTC` reads the UTC date, which is what they read before the rule. There is no default,
  and `in_zone` where no timestamp carries a zone is refused too.
- **A spreadsheet tab refuses not-a-number and infinity.** `write_excel` would show them as blank
  cells, which read as "no figure". It stops instead, naming the tab, the column and the rows. A
  null is written as an empty cell, as before.
- **A spreadsheet cell cannot record a time zone**, so `write_excel` refuses a
  zone-aware timestamp. `cast_columns` it to `Date` first, with `in_zone`, deliberately, rather
  than letting a writer drop the zone quietly.
- **A text file states no types at all.** `read_csv` infers, reading the *whole* column before it
  casts. Declare `column_types` as `String` for any column that is an identifier or a name: a
  customer literally called `3600` inferred as a number stops matching the same name everywhere
  else, and nothing about that failure looks like a failure. A column of numbers that a number
  would change stops the read instead of being guessed: `02134` would lose its zero, and a whole
  number past 64 bits would be rounded. Declare it `String` to keep it as written.
- **A workbook column takes its type from its first 100 rows.** `read_excel` stops when a cell
  holds something the column's type would turn into null: text far down a column of figures, or a
  word such as `n/a` or `#N/A` anywhere in one. Set `as_text: true` and convert with `cast_columns`.
  A cell holding an error value that a formula left behind (`#N/A`, `#DIV/0!`) is the exception: it
  reads as null and is not refused, and the step's note counts them by column. In an `.xlsx`
  workbook, `error_cells: text` reads each as its error text, and `error_cells: refuse` stops the
  run at the first one.
- **`read_excel` reads `.xlsx` and `.xls`**, Excel's older format, by the same rules: the same
  cells give the same rows, the same types and the same refusals, whichever day an `.xls` counts its
  dates from. A file with an `.xls` name that holds a web page or delimited text is refused, saying
  so; read delimited text with `read_csv`.

### How a figure is shown

- **Nothing is formatted unless the tab says so.** `write_excel` writes the figures and leaves
  them under the workbook's own `General`, so `661617.4665392789` opens reading exactly that. State
  `formats` on the sheet entry to get `661,617.47`. The only format written without being asked for
  is on a date column, and that one is not decoration: without it the cell reads as a count of days
  since 1899.
- **A rule names a type or one column, never both and never neither.** A `type` rule is the one
  that reaches a column named by the data — a cross-tab gains a column every period, so
  `{type: Float64, format: "#,##0.00"}` formats next month's column too, and naming columns one at
  a time means editing the pipeline file every month. A `column` rule names one column and beats
  the rule about its type, whichever order the two were written in, which is how one column reads
  to three decimals while every other figure on the tab reads as money. Two rules about the same
  type, or the same column, are refused rather than resolved.
- **Nothing is guessed from a column's name.** A writer that treated any decimal column as money
  is wrong the first time somebody puts a reference number in one, and a writer reading the heading
  for a `%` is wrong the first time somebody renames the column — silently, in a delivered pack.
  So a column no rule matched is left alone.
- **The format code is passed to the spreadsheet as written.** It is not parsed and not checked.
  A code that is wrong is visible the moment the file is opened, and it has not touched the figure
  underneath: `formats` changes how a number is shown and never what it is.

### Ordering

- **Sorting reorders ties unless the tool holds them.** This library's `sort` keeps the incoming
  order within a tie, so the same input always gives the same page. Do not assume any other step
  preserves order — put a `sort` in front of whatever needs one.
- **`first` means "the first row as it arrives", null or not.** It is only meaningful after a
  `sort`. A `first` with no ordering in front of it is a coin toss that will land the same way in
  testing and differently in production. A group whose first row is blank gives null even when a
  later row has a value; `first_non_null` gives the first value that is there instead. `last` and
  `last_non_null` are the same from the other end.
- **A database hands rows over in no fixed order.** `read_table` keeps whatever order the database
  sent, and the database promises none. So `remove_duplicates` with `keep`, `group_by`'s `first`
  and `join_text`, `record_id`, `multi_row_formula`, `running_total` and `limit_rows` read an
  order nobody chose when they sit after a `read_table` with no `sort` in between. Put a `sort` there.

### Reading part of a database table

- **On a large table, let the database do the narrowing.** `read_table` takes `columns` (the names
  to read, in order) and `where` (a condition), and the database sends only those columns and rows:

  ```yaml fragment
  config:
    connection: SOURCE_DATABASE_URL
    table: payments
    columns: [payment_id, posted_on, amount, status]
    where: "[posted_on] >= ${rules.window_start} and [status] in ('paid', 'settled')"
  ```

- **`where` takes only comparisons.** A column compared with a value, `in` / `not in` a list,
  `is null` / `is not null`, a true/false column, joined with `and`, `or`, `not`. Text is tested for
  equal or not, never put in order. A function, a calculation or two columns compared is refused
  when the pipeline loads: put those in a `filter` after the read.
- **Some column types cannot be tested at the database**: `real`, `char(n)`, a timestamp with a
  time zone, a case-blind collation, and on SQLite a column declared `date` or with no type. The
  step names the column and stops before reading a row. Test that column in a `filter` after the
  read.
- **A whole-number column is compared with whole numbers only.** Write `[qty] >= 2`, not
  `[qty] > 1.5`.
- **With `columns`, `where` may test only columns that `columns` reads**, so each row on the page
  shows why it was kept.
- **A table with no date to cut a window by: read the rows for the keys you have.** `where_in`
  matches a column of the table against a column of an earlier step's rows, wired to the `keys`
  port. It pairs keys as `join` does, and works together with `where`:

  ```yaml fragment
  - id: amounts
    tool: read_table
    inputs: {keys: cleaned.rows}
    config:
      connection: SOURCE_DATABASE_URL
      table: settlements
      where_in: {column: order_id, key: order_id}
      where: "[kind] = 'card'"
  ```

  Both columns must hold the same kind of value: whole numbers, text, exact decimals or dates. Keys
  that arrive as floats, or as text like `ORD-1042` against a number column, are refused: convert
  them in a step before the read.
- **A window hides what is outside it.** When a later step looks rows up in the window, a key whose
  row fell outside it looks exactly like a key with no row at all. Put an `assert_rows` on the rows
  being looked up, checking that each one's date falls inside the window, so a miss stops the run
  instead of dropping quietly.

### Paths

- **A relative `path:` is read from the project folder when the `dantron-etl` command runs the
  pipeline**, wherever the command was started. From Python it is read from the working directory
  of the process, not from the pipeline file's folder; pass
  `run_pipeline(spec, base_dir=project_folder)` to read it from a folder you name.
- **A writer stops on an empty frame unless the step allows it.** `write_table`, `publish_tables`
  (per table), `write_csv` and `write_excel` (per sheet) all refuse a frame with no rows until
  `allow_empty: true` says the branch may be empty, because a table or file that is empty for a
  reason upstream looks exactly like a quiet month. Allowed, a file is written with its header and
  a tab with its headings.
- **A file writer is checked against the disk when the pipeline loads.** The folder of its `path`
  must already exist, unless the step says `make_folders: true` (`write_csv`, `write_excel`,
  `write_pdf`; on `get_api` and `land_files` it makes the folders above `land_to` or `folder`). The
  folder is then made after every check has passed, just before the first write, so a refused step
  leaves no folder; an `s3://` address needs none. Not a script that makes folders first. A file already at `path` is refused unless the step says it may be replaced,
  so a flow that runs every night needs `overwrite: true` on `write_csv` and `write_excel` from its
  first night, or its second run will not load. On `write_excel` the same word also lets a sheet
  entry replace a tab of the template. To keep a template tab's own cells, pictures and formulas
  and write the rows into it, use `template_tab: fill` with `clear` instead; it needs no `overwrite`.
- **A path can name a file inside a zip archive.** Write the archive, `!`, then the path inside it:
  `sent/2026-03.zip!reports/ledger.xlsx`. The path splits at the first `.zip!`, in any capitals;
  the part inside uses `/`. `read_csv`, `read_excel` and `read_json` read the file from the archive
  in memory, never unpacking it; a pattern such as `sent/*.zip!*.xlsx` reads every matching file in
  every matching archive, and `list_files` lists them. `file_column` and the saved run name each
  one as `2026-03.zip!reports/ledger.xlsx`. A missing or damaged archive, a missing or encrypted
  file inside, and a zip inside a zip are refused by name. Writers are refused such a path: nothing
  is written into an archive. The archive may be in S3 too. A chain counts a read inside an archive
  as a read of the archive.
- **Config names an environment variable, never a secret.** `connection: DATABASE_URL` is the name
  of the variable; the value is read from the environment. No credential may enter a pipeline file,
  so that a definition is safe to commit and safe to hand to someone else as a template.
- **A Postgres address can be given as parts** when the environment holds them separately. On
  `read_table`, `write_table` and `publish_tables`, `connection` may be a mapping; the host, port and
  database are written or named by a variable, the user and password only ever named:

  ```yaml fragment
  connection:
    host_from: DB_HOST        # or host: db.example.internal
    port_from: DB_PORT        # or port: 5432; optional
    database: sales           # or database_from: DB_NAME
    user_from: DB_USER
    password_from: DB_PASS    # optional
  ```

  Not a wrapper script that glues the variables into one address. A variable not set or blank stops
  the step, naming the variable. SQLite keeps the one-variable form.
- **A read from a system of record can insist on a read-only login.** `require_read_only: true` on
  `read_table` stops the step, before a row is read, unless the session cannot write: on Postgres
  `SHOW transaction_read_only` must say `on` (a login whose default is read-only, or a read-only
  replica); a SQLite file must be opened as `file:<path>?mode=ro`. It checks only; it never changes
  the session.

### Files in cloud storage: Amazon S3, Google Cloud Storage, Azure

- **A path can be an S3 address.** `read_csv`, `read_excel`, `read_json`, `list_files`, `write_csv`,
  `write_excel` (its `template` too) and `write_pdf` take `s3://bucket/folder/file.csv` wherever they
  take a path, and a pattern such as `s3://bucket/in/*.csv` wherever they take one. `*` stays
  within one folder of the key, and `**` crosses folders in `list_files`, as on disk.
- **Sign in as the AWS command line does.** Run `aws sso login --profile reporting` and write
  `aws_profile: reporting` on the step. Left out, `AWS_PROFILE` or AWS's usual sign-in is used. The
  region comes from the profile, or `AWS_REGION`. A pipeline file never holds a key. The `s3` extra
  (boto3) must be installed; without it the step is refused, naming the extra.
- **The file is the same file.** A read fetches the object and reads it exactly as a local file. A
  write builds the same bytes a local write makes, then uploads them.
- **The checks still come first, but when the step runs.** Loading a pipeline never reaches AWS, so
  an object already at `path` is refused (without `overwrite: true`) when the step runs, before
  anything is uploaded. `file_name_from` checks every object in the folder before uploading any,
  and `clear_matching_files` removes the matching objects only.
- **Who may open the file is the bucket's business.** No ACL is set on an upload, and
  `permissions: owner_only` is refused with an S3 path. `s3_encryption: aws:kms` (with
  `s3_kms_key_id`) or `AES256` sets how S3 encrypts each file; left out, the bucket's default applies.
- **Landing works in S3 too.** `land_files` takes an `s3://` folder, and sources listed as `s3://`
  addresses, as `list_files` gives them.
- **What stays local, for now.** `package_files` (its folder and its files) and the `logo` of
  `write_pdf` are refused as addresses in storage.
- **Google Cloud Storage and Azure work the same way.** Write `gs://bucket/folder/file` or
  `az://container/folder/file` wherever an `s3://` address goes; everything above holds for them too.
  Neither takes a step setting. Google signs in as its own tools do: `GOOGLE_APPLICATION_CREDENTIALS`
  (a key file), else `gcloud auth application-default login`, else the Google Cloud machine's own
  identity; the `gcs` extra. Azure reads the account from `AZURE_STORAGE_CONNECTION_STRING`, else
  `AZURE_STORAGE_ACCOUNT_URL` or `AZURE_STORAGE_ACCOUNT_NAME` signed in by the machine's managed
  identity or `az login`; the `azure` extra. A Data Lake Gen2 account's folders are not listed as
  files. Any other scheme is refused, naming the three that are served.
- **An AWS error is named.** An expired sign-in says to run `aws sso login --profile <name>`; a
  refused access, a missing bucket and a missing file each say so, with the address.

---

## 6. Nulls: one rule, several instances

Three tools answer "are two nulls equal?" differently, and each is right:

> **Each tool follows the SQL operation it is named after.**

- `join` mirrors `=`, under which a null pairs with nothing.
- `remove_duplicates` mirrors `DISTINCT`, under which two nulls are one group.
- `group_by` mirrors `GROUP BY`, same.

There is deliberately **no shared setting** for this. One would let a flow configure `join` into
pairing null keys, which fans every null-keyed row against every other on exactly the dirtiest data.

Two more rulings you will meet:

- **`sum` of a group whose values are all missing is null, not `0`.** Zero is a measurement; null is
  the absence of one, and nothing downstream can tell a fabricated zero from a real one.
- **A null adds nothing to a running total.** `running_total` of null, 5, null, 3 is null, 5, 5, 8,
  as SQL's `SUM(...) OVER (...)`: null only before a group's first value, and a group of nulls
  stays null.
- **`join_text` of the same group is the empty string** — deliberately the opposite. Joining no
  strings together produces the empty string in any language that has both; adding no numbers
  together produces a total nobody measured.
- **A `publish_tables` merge says what a null in tonight's row does.** `when_incoming_is_null:
  keep_published` leaves the published value standing, so one unreadable source cannot blank a
  column. `overwrite` writes the null, as SQL's `MERGE` does. There is no default: the two publish
  different figures.
- **`count` counts rows. `count_non_null` counts the values that are there.** Other libraries spell
  the non-null count `count`, so a step ported from one silently returns the other number.
- **`mean`, `median`, `std` and `quantile` skip nulls**, as SQL's `AVG` does, so a mean divides by
  the values that are there. A group with no value gives null. Of an exact `Decimal` column,
  `mean` is the exact total divided by the count and `median` the middle value (or the two middle
  values divided by 2), at 16 places or the column's own if more, the last rounded half away from
  zero: the mean of 1, 0 and 0 is 0.3333333333333333. `std` and `quantile` refuse an exact column,
  since their answer cannot be exact; convert it to `Float64` first.
  `quantile` needs `fraction`, from 0 to 1, beside it. `any_true` and `all_true` skip nulls too, and
  a group of nulls gives null, as SQL's `BOOL_OR` and `BOOL_AND`.
- **`count_distinct` skips nulls, as SQL's `COUNT(DISTINCT)` does.** `a, a, null, b` counts 2, and a
  group of nulls counts 0. To count a blank as a value too, count `coalesce([v], '(blank)')`. It
  was called `n_unique` and counted a null as one more value; the migration renames it.
- **A division by zero stops the step.** It has no answer, and the infinity or not-a-number the
  engine would give reads as larger than every number in a later `filter` or `sort`. So a `/`
  whose divisor is zero (`0`, `0.0` or `-0.0`) on any row the step uses stops the run, naming the
  step, the field, the expression and up to five of the rows; a divisor written as zero is refused
  when the file loads. A null divisor is not zero: the answer is null. Not-a-number is not zero
  either: dividing by it gives not-a-number, as before. A flow that expects zeros guards them in
  `case_when`, with a rung of their own before the rung that divides: `case_when` checks each
  division only on the rows that reach it, as SQL's `CASE` does. A guard inside one expression,
  `[b] != 0 and [a] / [b] > 1`, does not count, because every part of an expression is worked out
  on every row.
- **Not-a-number from a source is not a null.** It compares as larger than every number and equal
  to itself. So `[ratio] > 0.5` is true for it in `filter`, `case_when` and `assert_rows`, and
  `sort` puts it after every number ascending and before them descending, while `nulls` moves only
  the nulls.

---

## 7. Knowing your pipeline is right

Building it is the easy half. A pipeline that runs and produces plausible figures is worth nothing
until something independent agrees with it.

- **Compare against an oracle** — the existing implementation, a signed-off spreadsheet, a hand
  calculation. Compare the **whole frame**, not a total: a total agreeing while the rows behind it
  are wrong is the single most common way this goes wrong.
- **Check the schema first, then the values.** Two frames can hold equal values with different
  types, and a frame comparison that only looks at values will call them identical.
- **Money to the cent, everything else exactly.** Floating point makes `(a/b)/c` and `a/(b*c)`
  differ in the last bit, and a test that fails on that is a test about nothing.
- **Put `assert_rows` in the flow** for the invariants that must hold. It stops the run where the
  step that broke it can still be named, rather than three stages later.
- **A writer waits for every check.** A step of category `output` runs after every `assert` step
  that no writer feeds, so a failing check stops the run before anything is written, wherever it
  sits in the file. A check on what a writer wrote (on its `rows` or a receipt) holds no writer
  back. A writer whose job is to show what a check found (an exceptions file) says
  `before_checks: true` and runs without waiting; the key is refused on any other step. The
  viewer's step panel lists the checks each writer waits for.
- An assertion over an empty frame passes vacuously — every row of nothing satisfies everything. If
  a branch is legitimately sometimes empty, say so in writing with `allow_empty`.

### Review gates

Automated checks come first, the owner's walkthrough last, and an independent review agent between
them:

| gate | when | who or what | checks |
|---|---|---|---|
| 1. Plan review | after the plan, before any YAML | a fresh review agent, then the owner | §1b and §1c against the plan: a grain and key per table, a real key for every join, no workaround, each series written as a sentence |
| 2. Automated checks | after building | `dantron-etl check` | everything a script can check |
| 3. Parity | after building | a run on real past data, before and after | the figures: every written file the same as the old process gives |
| 4. Build review | after parity | a fresh review agent | the pipeline file against §1c and §4b, step by step |
| 5. Walkthrough | last | the owner, in the viewer | one series followed end to end from its descriptions alone |

To make a review agent useful:

- **Give it the work, not the conclusion.** Pass the plan, the pipeline file and this manual. Do not
  pass the builder's summary, or "please confirm it is fixed". A reviewer told the answer tends to
  confirm it.
- **Give it a checklist from §1b, §1c and §4b.** "Find every join whose keys are not columns both
  tables were built with" finds problems. "Review this" gives opinions.
- **Ask for findings with evidence.** Each finding names the step id and quotes the configuration.
  Check findings before acting on them: reviewers raise false alarms too.
- **Do not let a review agent replace gates 2, 3 or 5.** It cannot prove the figures, and it cannot
  tell whether a person can follow the run.

---

## 7b. Running part of a flow

A large flow is slow to run whole, and while you are working on one corner of it you are running the
other 95% for nothing. Two arguments to `run_pipeline` let you stop partway and start again from
where you stopped.

**`until`** runs a step and everything behind it, and nothing else:

```python fragment
trace = run_pipeline(spec, until="clients_joined")
```

What runs is the *ancestor closure* -- every step the named one depends on, however far back, and no
step that merely happens to be written earlier in the file. When the named step writes, the checks
it waits for run too, with the steps that feed them (§7, "A writer waits for every check"). Naming a
step the pipeline does not have is refused before anything runs.

**`cached`** hands a port back to a later run so the steps behind it do not run at all:

```python
from dantron_etl import CachedFrame, PortRef, read_pipeline, run_pipeline

spec = read_pipeline("pipelines/sales.yaml")
first = run_pipeline(spec, until="clients_joined")
port = PortRef("clients_joined", "rows")

later = run_pipeline(
    spec,
    cached={port: CachedFrame(first.frame(port), spec.fingerprint(port))},
)
```

`CachedFrame` carries the frame **and** a fingerprint, and neither is any use alone. The fingerprint
is `spec.fingerprint(port)`, a hash over the step that produced the port and every step behind it --
their ids, tools, configurations and wiring -- and over the port's name, so the `true` frame of a
split cannot be resumed as its `false` one. For a step with one output port, `spec.fingerprint(step_id)`
gives the same string. Before the run walks a cached port it recomputes that hash and compares:
if anything upstream has been edited since, the cache is **refused by name** rather than used.

That refusal is the whole feature. A cache that fails to load is a nuisance; a cache that loads
perfectly against a pipeline somebody has since edited is a wrong number nobody can see.

Deliberately **not** part of the fingerprint: `lane`, `stage`, `why` and `container`. None of them
changes a figure, so re-drawing or re-describing a flow does not throw away a cache you would still
have been right to use.

**The loop this is for:** cache the port just before the part you are editing, then run only from
there while you iterate. Run whole once at the end -- a cached run proves what your edit did, never
that the flow as a whole still agrees with its oracle.

**`retain` and `keep`** decide which frames a run holds when it ends. The default, `retain="all"`,
holds every one. `retain="live"` frees each frame as soon as nothing left in the run reads it, which
is what a scheduled run of a large flow wants. `keep` names the ports to hold on to anyway:

```python
from dantron_etl import read_pipeline, run_pipeline

spec = read_pipeline("pipelines/sales.yaml")
trace = run_pipeline(spec, retain="live", keep=["published.receipt"])
```

### The one thing a fingerprint cannot tell you

It is taken over **the file**, never over the data. `id`, `tool`, `config` and `inputs` -- nothing
else. So a cache survives a change to what the sources hold, and survives it silently:

> Cache a port. Reload the tables underneath. Resume from the cache. The steps behind that port do
> not run, so the new rows are never read, and the run reports a clean resume over yesterday's
> figures.

Nothing catches this, and nothing can: the reads did not happen, so there is no new frame for
anything to compare against. **A cache is only valid for the data that was there when it was
taken.** Throw one away whenever the sources are reloaded, and take a fresh one.

The fingerprint does not cover the library either: a cache taken before you upgrade the library, or
edit it in place, still matches afterwards even when a tool now computes something different. Take
a fresh cache after changing the library.

### What the viewer keeps of a run

The viewer and `dantron-etl run` save the rows at every port of each run in the project's runs
folder (`runs_folder` in `etl-project.yaml`, by default `output_files/runs`), so the page can show
them. Those rows can be personal or financial data.

- On Linux and macOS, each folder a run makes is for its owner only (`0700`), and so is each file
  in it (`0600`), whatever the umask. Folders that were already there keep their permissions, and so
  do older runs and the files your output steps write.
- On Windows, and on a drive that refuses the change, the permissions are not changed. The run is
  still saved, and its files are as private as the folder they sit in. Keep the runs folder
  somewhere only you can read.
- `save_rows: false` in `etl-project.yaml`, at the top or under one pipeline, keeps no rows at all:
  the run keeps its steps, timings, row counts and the columns and types at every port, and the
  viewer says where rows would be that they are not saved. A failed step's message is kept, since it
  says why the run stopped, and can name one value; the example rows it lists are left out.

`runs_folder` can be a folder in the project, a full path (a mounted drive or a share), or an
address in storage such as `s3://bucket/etl-runs` (with `runs_storage: {aws_profile: <name>}` to
sign in), `gs://bucket/etl-runs` or `az://container/etl-runs` (signed in from the environment). Use storage when runs happen on a machine that goes away, such as a cloud worker: each run
is uploaded to a folder of its own with `complete.json` last, the viewer lists and opens runs from
there, and `dantron-etl view --run <address>` opens one run, the address each save reports as
`saved_to`. Expiring old runs is the storage's own lifecycle rule. docs/where-runs-are-kept.md has
the details.

---

## 7c. Several pipelines in order: chains

When one pipeline's output is another's input, do not merge them into one file, do not write a
script that runs them in turn, and do not look for a tool that runs a pipeline. Write a **chain**: a
YAML file in the project's `chains/` folder that names the pipelines and what each runs after.

```yaml chain
title: Weekly branch report
parameters:
  week: "2026-W47"
pipelines:
  - name: load_loans
  - name: clean_loans
    after: [load_loans]
  - name: loans_by_branch
    after: [clean_loans]
```

- **Hand-offs are files and tables.** One pipeline writes, the next reads. Nothing passes in memory.
- **`after` must cover every hand-off.** Before anything runs, the library works out what each
  pipeline reads and writes and refuses the chain when a reader does not run after its writer, when
  the order is backwards, or when two pipelines write the same file or table. Fix the `after` lines
  the refusal names; never work round it.
- **Start from `dantron-etl chain suggest <name> [pipelines]`.** It writes the order the files and
  tables show. Read it before running.
- **A value every pipeline must agree on is a parameter**, such as the week. It replaces each
  pipeline's own `${rules.<name>}` value for that run. A parameter no pipeline uses is refused.
- **A value that follows from the parameters is `derived`**, never a second parameter typed by
  hand: `period_end: month_end([period])`, one expression of the language each, reading parameters
  and derived values above it. Pipelines use it as `${rules.period_end}`. It cannot be given for a
  run. Its `today()` gives the chain's one date, and its `run_started()` the moment the chain's run
  started, the same as in every pipeline.
- **A rule the values must meet is a check**, never a derived value made to give nothing:
  `checks: {quarter_end: {check: "mod(month([period_end]), 3) = 0", message: "..."}}`. A false check
  refuses the run, before anything runs, with its message. It may read every parameter, taken value
  and derived value; a value only a check reads is still refused as unused.
- **A value one pipeline works out for a later one is `from_pipelines`**: `as_at: {pipeline:
  find_as_at, file: out/as_at.csv, column: as_at, example: 2026-03-14}`. The chain is checked with the
  example; in a real run the value is read from that one-row file once `find_as_at` has finished,
  and the chain is checked again before anything else starts. Every pipeline using it must run after
  `find_as_at`. Never have a script read the file and pass it on.
- **Run it:** `dantron-etl run <chain>` checks it and prints the plan; `--write` runs it for real
  after listing every write; `--set name=value`, `--from <pipeline>`, `--until <pipeline>`.
  `dantron-etl check chains/<chain>.yaml` checks it alone.
- **A failure stops only what waits for it.** The other branches finish.
- **One real run per chain and values at a time.** A second is refused with `ChainAlreadyRunning`,
  naming who holds the lock and since when. A lock left by a killed run on the same computer is
  cleared by the next run; one from another computer names the file to delete.
- **A `list_files` step with `patterns_from`**, and a reader with `paths_from`, is taken to read
  any file, so its pipeline must run after every pipeline in the chain that writes a file. Give it
  `reads_under: [inbox/]` and it reads only the files under those folders: it refuses, before
  reading anything, a row naming a file elsewhere, and the chain waits only for pipelines writing
  there. `after:` never overrides the check.
- **A landing folder is a hand-off.** get_api's `land_to` and land_files' `folder` write every file
  in the folder, and land_files' `manifest_to` writes that one file too. get_api's `replay_from` reads every file in it, and so does a read of a file or a
  pattern inside it, such as `read_json` of its manifest. The pipeline that replays or reads must
  run after the one that lands.
- **`max_parallel`** (default 2) is how many pipelines run at the same moment. It never changes a
  figure, only memory and time. Lower it to 1 for a large pipeline.
- **Under Prefect**, run `dantron-etl prefect <chain or pipeline> --pool <kind>`. It writes
  `<name>_flow.py` and `prefect.yaml`: one task per pipeline, `after` as `wait_for`, the date and
  the moment read once, and a report per task with the line that opens its run in the viewer. The
  deployment lists, by name only, every environment variable the pipelines read. Both files are the
  project's to change, and are never overwritten without `--overwrite`. Never hand-write a flow
  that reshapes data. The library never imports Prefect. See the docs page `docs/prefect.md`.
- **From the viewer**, a chain's page has a form for its parameters, **Check**, and **Real run**,
  which asks for the chain's name. It is the same run as `--write`.

### Setting up a project, and the work around a chain

- **In a repo that already exists**, run `dantron-etl init` from its top folder. It adds
  `etl-project.yaml`, the launchers, a `viewer` target in the Makefile and a `.gitignore` line for
  saved runs, and never overwrites a file. Then `make viewer` opens the viewer. For a new folder,
  `dantron-etl new <folder>` writes all of that plus an example.
- **Connection variables on your own computer** go in a gitignored file named by `env_file: .env`
  in `etl-project.yaml`, one `NAME=value` per line. The command (`view`, `run`, `check`, `prefect`,
  `chain suggest`) reads it when it starts; a variable already set wins, and `--no-env-file` skips
  it. A file git tracks is refused. The Python API never reads it: a scheduler sets its own
  environment. The viewer shows beside the run buttons which variables the steps read and whether
  each is set, by name only. See `docs/concepts.md`, "Secrets and the env file".
- **Work before or after a chain that no tool does** (checking which database a session is on,
  recording what was sent so it is not sent twice) belongs in the project's own script, not in a
  pipeline and not in a new tool. Have the script run the chain with `load_chain` and `run_chain`,
  give it a `--dry-run`, and list it under `actions:` in `etl-project.yaml`. The viewer then shows it
  as a form with Preview and Run. The script must still never reshape data: the figures come from
  the chain. See `docs/actions.md`.

---

## 8. When a tool really is missing

You have worked through §2 and no combination of existing tools does the job. Then:

### 8.1 Open an issue first

Describe **the shape of the reshape**, not the tool you imagined:

- what is in the frame, and what needs to come out of it
- the sequence of existing tools you tried, and precisely where it stops working
- whether this is one column out of one column (a function) or a change to the frame's shape (a tool)
- a small worked example: input rows, output rows

An issue lets the capability be placed correctly. Several requests that arrived as "we need tool X"
were better answered as a new whitelisted function, or as a field on a tool that already existed,
and one of them was already possible.

### 8.2 Then open a pull request

If you build it, it has to meet the contract every other tool meets. A tool declares:

- `name`, one-line `description`, `category` (one of: input, preparation, transform, combine, text,
  assert, output)
- `input_ports` and `output_ports`, named
- `config_template()` — every field typed (`string`, `integer`, `number`, `boolean`, `array`,
  `object`, `expression`, `string_or_object`), described, and marked required or given a default
- `help()` — a detailed description, **at least one worked example**, notes carrying the rulings,
  and per-field help
- `validate_config(config)` — cross-field rules only; the boundary already checks the template
- `validate_inputs(inputs, config)` — everything answerable from the **schema**, so a frame of a
  million rows and a frame of none are refused identically
- `execute(inputs, config) -> Ports`

And the standards a reviewer will hold it to:

1. **Every worked example is executed and compared** by the conformance suite. An example whose
   stated output is wrong fails the build. This is what makes the catalog trustworthy, so there is
   no exemption from it — if your tool needs a database, write the example against an in-memory one.
2. **Refuse on the schema, not on the data.** A configuration a frame's *shape* cannot satisfy must
   be refused whether the frame has rows or not, and the message must name the column, what it
   holds, and what was asked of it.
3. **Vectorised only.** No row-by-row iteration inside a tool — it cannot stream, and it is
   thousands of times slower.
4. **Do not mutate the input.**
5. **No client vocabulary anywhere** — not in code, not in docstrings, not in examples. This library
   ships to people who have never heard of your data. A test enforces it.
6. **Name a ruling, do not imply one.** If your tool decides something about nulls, ordering, or
   empties, say which SQL operation it mirrors and put the answer in `notes`.
7. **A guarantee stated in prose is not a guarantee.** This project's most repeated lesson: every
   rule that lived only in a docstring was found violated somewhere when it was finally measured. If
   your tool's documentation claims something, there must be a test that fails when it stops being
   true.
8. **No `eval`, no `exec`, no `getattr` on user text.** Configuration is a file that a non-developer
   edits.

### 8.3 Where

Open the issue or pull request against the repository this package is distributed from: the
`Source` URL in the distribution's metadata (`project.urls` in its `pyproject.toml`). Its
`CONTRIBUTING.md` lists how to set up, the tests to run and the standards a change is held to.

---

## 9. A worked shape, end to end

A common pattern: reduce a group to one row, keep the detail that would otherwise be lost, and check
the result. These steps continue the file in section 4.

```yaml fragment
  - id: ordered_rows
    tool: sort
    lane: figures
    stage: summary
    why: >
      The order the notes are read in is stated here rather than inherited from whatever order the
      source happened to return. Everything below that says "first" depends on this step.
    config:
      by:
        - {column: customer}
        - {column: reference}
    inputs: {rows: recent_orders.true}

  - id: per_customer
    tool: group_by
    lane: figures
    stage: summary
    why: >
      One row per customer. The references are joined rather than one of them picked: a customer
      with three orders behind a figure needs all three named, or a reader goes looking for money
      the one named order does not hold.
    config:
      by: [customer]
      aggregations:
        - {name: total, function: sum, value: "[amount]"}
        - {name: orders, function: count}
        - {name: references, function: join_text, value: "[reference]", separator: ", "}
    inputs: {rows: ordered_rows.rows}

  - id: every_customer_has_a_total
    tool: assert_rows
    lane: figures
    stage: summary
    why: >
      A customer reaching this point with no total means a row upstream carried no amount at all,
      which is a source problem and not a rounding one. Stopped here, where the step that produced
      it can still be named.
    config:
      label: every customer states a total
      predicate: "[total] is not null"
    inputs: {rows: per_customer.rows}
```

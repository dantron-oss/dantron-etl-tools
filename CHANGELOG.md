# Changelog

What changed in each release, for people who use the library. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Before 1.0, a minor version (0.2, 0.3) may rename
things; each such release says how to upgrade.

## [Unreleased]

## [0.31.2] - 2026-12-08

0.31.0 and 0.31.1 were tagged but not published to PyPI: each failed a test on Windows. Install
0.31.2. It holds everything those two list below, and this fix.

### Fixed

- **The viewer's live progress file is written at most once every tenth of a second, as it says.** A
  state held back inside that gap started a timer, and when a later state was written at once, the
  timer still wrote again inside the gap. Only how often the file is written changed; no figure did.

## [0.31.1] - 2026-12-08

Not published to PyPI; see 0.31.2.

### Fixed

- **`dantron-etl manual` on a Windows terminal that cannot show every character** now ends each line
  the Windows way, as it does everywhere else, instead of with a bare line feed.

## [0.31.0] - 2026-12-08

AI agents are sent to the manual, and the README says first why the library exists. Not published
to PyPI; see 0.31.2.

### Added

- **`dantron-etl manual` prints the manual for AI agents.** It is the copy that ships with the version
  installed. `--path` prints where the file is instead. `dantron-etl --help` points agents to it.
- **`new` and `init` write `AGENTS.md` and `CLAUDE.md`.** They tell an AI agent to read the manual
  before it builds a pipeline, and list the rules that matter most. When a repo already has either
  file, `init` adds a short section at the end instead, unless the file already names
  `dantron-etl manual` (or, for `CLAUDE.md`, reads `AGENTS.md` in with `@AGENTS.md`).

### Changed

- **The README leads with why the library exists**: an agent builds pipelines from tested tools
  instead of writing new code each time, so each change is a few lines you can read, and the viewer
  shows what every step did.

## [0.30.0] - 2026-12-07

The command reads a project's env file, and the viewer shows a run's progress while it goes,
wherever the run was started.

### Added

- **The command reads the project's env file.** Name it in `etl-project.yaml` as `env_file: .env`.
  `view`, `view --run`, `run`, `check`, `prefect` and `chain suggest` read it once as they start and
  set each variable the environment does not already have; a variable already set wins. Steps, a
  chain's pipelines and actions see what it set. `--no-env-file` skips it. A missing file, a file git
  tracks, a line that is not `NAME=value` and a name given twice are refused before anything runs, by
  file and line number, never by the value. The Python API never reads it. See "Secrets and the env
  file" in the concepts page.
- **The viewer shows which environment variables a run needs.** A pipeline's page, a saved run's page
  and a chain's page list each variable the steps name, and whether it is set. Names only, never values.
- **`init` names a `.env` that is there and keeps it out of git.** `new` writes the setting as a
  comment and a `.gitignore` with `.env` in it.
- **The viewer shows a run's progress while it goes.** A pipeline's page shows the step running now
  and each step's rows in and out as it ends; a chain's page marks each pipeline as waiting, running,
  finished, failed or skipped. A run started from the command line, or from a viewer since closed,
  shows too. When the run ends the page says how, and links to the saved run. A run whose process
  stopped without finishing shows as stopped. The progress file holds names, counts and times, never a
  row's values.

### Changed

- Saved run pages from before 0.30.0 keep their old progress line until the next run is saved.

## [0.29.0] - 2026-12-04

Pipelines can run fully in the cloud, under Prefect or any scheduler, and keep the viewer: runs are
kept in storage that lasts, and one command writes a Prefect flow and deployment.

### Added

- **Runs can be kept in storage that lasts.** `runs_folder` takes a full path, such as a mounted drive,
  or an address: `s3://bucket/etl-runs` (S3-compatible stores through `AWS_ENDPOINT_URL_S3`),
  `gs://bucket/etl-runs` or `az://container/etl-runs`. Each run is saved here first, then uploaded to a
  folder of its own with `complete.json` last. A run whose upload did not finish is never shown, and a
  failed upload stops naming the copy kept here. `runs_storage: {aws_profile: <name>}` signs in to S3.
  See "Where runs are kept" in the docs.
- **The viewer opens runs kept in storage.** It lists them from there and fetches a port's rows the
  first time the page asks, into a cache outside the project. The page says where the run is kept.
- **`dantron-etl view --run <folder or address>` opens one saved run wherever it is**, with no project.
  Every saved run reports this address as `saved_to`.
- **Files in Google Cloud Storage and Azure.** Any file tool's path, a landing folder, and `runs_folder`
  can be a `gs://bucket/key` or `az://container/key` address, as `s3://` already could. Google signs in
  as its own tools do. Azure reads its account from `AZURE_STORAGE_CONNECTION_STRING`, or from
  `AZURE_STORAGE_ACCOUNT_NAME` with a managed identity or `az login`. Install the `gcs` or `azure` extra.
- **Run a chain or a pipeline under Prefect with one command.** `dantron-etl prefect <name> --pool <kind>`
  writes `<name>_flow.py` and `prefect.yaml` for your own server, Docker, Kubernetes, Prefect's managed
  machines, AWS ECS, Google Cloud Run or Azure Container Instances. Each task runs one pipeline for real,
  saves the run, and posts a report to Prefect ending with the line that opens the run in the viewer.
  The deployment lists every environment variable the pipelines and the runs folder read, by name only,
  and the extras they need. The library still never imports Prefect. See `docs/prefect.md`.
- **A scheduler's task can run one pipeline and say how it went.** `dantron_etl.scheduling.run_task`
  runs a pipeline for real, alone or in a chain, saves the run and returns a short markdown report.

### Changed

- **A runs folder written as an unsupported address is refused by name**, listing the addresses
  served. Before, `runs_folder: s3://...` quietly became a local folder named `s3:`.
- **Chain run locks and action records stay on the machine, in `.dantron/`**, so they work when runs
  are kept in storage. A chain's lock stops two runs on the same machine only.

## [0.28.1] - 2026-12-04

A preview never changes anything outside the viewer.

### Fixed

- **A preview never lands in get_api's `land_to`.** The viewer's preview, and `dantron-etl run` without
  `--write`, land the answers in the run's own folder, under `landed/<step id>`. The `land_to` folder,
  on this computer or in S3, is not made, written or replaced, even with `overwrite: true`. The step's
  notes and the run's page say where the answers went. A real run lands in `land_to` as before, with
  the same rows.
- **A preview says when the real run would be refused at `land_to`.** For a folder on this computer, a
  preview makes the same checks a real run makes, reading only. When one fails, a note on the step says
  "the real run will be refused" and why, and the preview still finishes. An S3 folder is not checked,
  and the note says so.

## [0.28.0] - 2026-12-04

A fetch's first run, with nothing saved yet, now finishes, and manifests from many runs stack into one
table.

### Added

- **A first run reads no file instead of stopping.** `read_json` with `paths_from` and
  `allow_empty: true` now gives an empty table, typed by `column_types`, when the port has no rows, such
  as when nothing is saved yet. The step notes that it read no file, and the viewer shows "no files".
  Without `allow_empty` it is refused as before, and the message says to set it.
- **`read_json` takes `fields` with `key_column`.** It picks those keys from each inner object, after
  the key column. With `missing_columns: fill_blank`, a missing key is null, so files whose objects
  carry different keys read as one table.

### Changed

- **get_api's manifest entries all have the same keys.** A key that does not apply is null. Under
  `on_error: record` every entry has `error`, so manifests from many runs stack with `read_json`.
  Replay still reads manifests written before.

## [0.27.1] - 2026-12-04

### Added

- **get_api can leave a blank header out.** `omit_when_blank: true` on a header in `headers`, as on a
  parameter, means a blank value is not sent at all, so a full fetch sends no `If-Modified-Since` and a
  later one sends it. With `land_to`, each manifest entry names the headers left out, as
  `headers_left_out`, never their values.

## [0.27.0] - 2026-12-04

Writers now wait for a pipeline's checks, a timestamp's zone must match the database column it goes
into, and get_api can page by the last record, carry on past failed requests, leave blank parameters
out and ask again after a lost connection.

### Added

- **get_api pages by the last record.** `paging: {after_param: after, after_from: seq, after_start: '0'}`
  asks for the records after the value the last record of each page holds, and stops at an empty page.
  A value that does not move forward stops the run, so the paging cannot loop. `after_start` may come
  from a rule, which makes a fetch incremental.
- **get_api can carry on past a failed request.** With `requests_from`, `on_error: record` leaves a
  request that gets an error status or no answer out of `rows`, whole, and puts it on a new `failures`
  port (request, url, status, error) and in the manifest. A 403 is recorded, since it usually means
  one item is closed to the caller. A 401, every request failing, or an answer that cannot be read
  still stops the run.
- **get_api can leave a blank parameter out.** `omit_when_blank: true` on `params[]` or
  `requests_from.params[]` means a blank value is not sent at all, so one file serves a full fetch and
  an incremental one. The manifest says what was left out.
- **get_api can ask again after a lost connection.** `retry_on_connection_error: true` repeats a GET
  whose connection was reset, refused or closed, under the same retries as a timeout. A name that does
  not resolve is never asked again.
- **`with_zone(moment, zone)` gives a timestamp with no zone its zone.** `with_zone([paid_at], 'UTC')`
  reads each time as the clock time in that zone and gives the same moment with the zone attached. A
  time the clocks skip or show twice stops the step. It undoes `local_time`.
- **`run_started_utc()` gives the moment the run started, in UTC,** for comparing with timestamps from
  the data such as `from_epoch()`. A freshness check no longer depends on the computer's time zone.
  The clock is read once with its UTC offset, so the value is right even in the autumn hour that
  repeats. The trace, `run.json` and a chain's saved run record it. `run_started()` is unchanged.
- **`before_checks: true`** on a writer lets it run without waiting for the checks, for a file that
  shows what a check found. It is refused on a step that does not write.

### Changed

- **A step that writes waits for the pipeline's checks.** Every `output` step now runs after every
  `assert_rows` that no writer feeds, so a failing check stops the run before anything is written,
  wherever the check sits in the file. Running only a writer with `until=` runs its checks too.
  Figures and fingerprints do not change; only the run order does, and a writer no longer writes when
  a check fails. The step panel and `dantron-etl run --write` list the checks each writer waits for.
- **A timestamp's zone must match its Postgres column.** `write_table` and `publish_tables` now refuse a
  timestamp with no zone for a `timestamp with time zone` column, because the database read it in the
  login's own zone and could store it hours off. This can stop a publish that used to succeed, wrongly.
  The fix is one formula step: `with_zone([col], 'UTC')`. A zoned timestamp for a plain `timestamp`
  column is refused too; use `local_time([col], '<zone>')`.
- **`publish_tables`' stamp is the right moment in a zoned column.** In a `timestamp with time zone`
  column it is now the UTC moment, whatever the login's zone. In a plain column it is the UTC clock
  time, as before.
- **A list named in `fields` is kept as its JSON text, whatever it holds.** read_json and get_api
  refused a field holding a list of objects; now it is kept as text, as it is without `fields`, so a
  list in records that leave keys out reaches json_to_rows. A field holding an object is still refused.
- **`load_pipeline(run_started=...)` takes a moment with its UTC offset,** such as
  `datetime.now().astimezone().replace(microsecond=0)`. A moment with no offset still works for
  `run_started()`; a flow that calls `run_started_utc()` is refused with one, naming the step.

### Fixed

- **Two timestamps on different clocks are refused by name in a comparison.** A timestamp with no zone
  compared with one in a zone, or two in different zones, stopped the step with the engine's own error.
  It is now refused before any row is read, naming `with_zone()` and `local_time()` as the fix.
- **A saved run cut short with `until=` no longer lists steps it ran as held back.**

## [0.26.0] - 2026-12-03

API answers saved as JSON can now be taken apart in a pipeline: a list held in a column becomes
rows, a count of milliseconds becomes a moment, and a moment is shown on a named zone's clock.

### Added

- **Turn a JSON list held in a column into rows with `json_to_rows`.** Each item becomes a row beside
  the parent's `keep` columns, numbered by `position_column`. Its keys become columns as read_json
  makes them: nested keys dotted, a list kept as text for a second json_to_rows step, a decimal kept
  exact. A parent whose list is empty or null goes whole to `no_items`, so nothing disappears unseen.
  `records_at` reads a list inside each row's JSON, `key_column` reads an object keyed "0", "1", and
  `value_column` reads a list of plain values. `fields`, `missing_columns` and `column_types` follow
  read_json. A row that cannot be read stops the run, named by its place and its `keep` values.
- **A count since 1970 becomes a moment: `from_epoch([created_ms], 'ms')`.** It reads a count of
  seconds (`'s'`), milliseconds (`'ms'`) or microseconds (`'us'`) since 1970-01-01 UTC as a moment in
  UTC. A count outside the years 1 to 9999 stops the step rather than give a wrong date. The cookbook
  shows how to read text such as `/Date(1767225600000)/`.
- **A moment shown on a zone's clock: `local_time([paid_at], 'America/New_York')`.** It gives the time
  a clock in that zone showed, clock changes included, as a timestamp with no zone, ready for a report
  or a spreadsheet. A timestamp with no zone needs a third argument saying where it was written:
  `local_time([t], 'America/New_York', 'UTC')`. A time that zone's clocks skip or show twice stops the
  step; it is never guessed.

### Changed

- **read_table reads a Postgres json or jsonb column as its JSON text.** It arrives as String, the
  numbers inside keeping their digits as the database holds them, in a full, empty or narrowed read
  alike, ready for json_to_rows. Before, rows of different shapes stopped the read with an engine
  error. SQLite keeps JSON as text already and reads as before.
- **read_json's and get_api's help point to `json_to_rows`** for a list kept as JSON text.

### Fixed

- **A blank time zone name is refused.** A blank `in_zone` was accepted, and the engine then read the
  timestamp in its own zone, so a rule that came out empty gave a date with no refusal. It is now
  refused by the field that holds it, like an unknown zone.

## [0.25.1] - 2026-12-03

A check can now guard a derived value, the plan prints each hand-off once, and `check` can check a
chain with the values a run would be given.

### Added

- **Check a chain with real values: `dantron-etl check <chain file> --set NAME=VALUE --as-of DATE`.**
  A chain is checked with its defaults unless values are given. A default that only holds a place can
  name a file that is not there, such as a template in a run's folder, and the check is refused for
  it, as a run would be. Give the run's values to check what the run will load. A missing template is
  still refused, never passed as a warning. A pipeline file takes `--rules`, and is refused `--set` and
  `--as-of`.

### Fixed

- **A check can guard a derived value.** A check is now worked out as soon as every value it reads is
  known, so one reading only parameters runs before any derived value. A parameter written wrongly,
  such as `month: Nov 2026`, is refused with the check's own message, not with the error of a derived
  value that cannot read it. Checks ready together still go in file order.
- **The plan prints each hand-off once.** A read that meets several files one pipeline writes, such
  as a folder it fills, was printed once per file. The plan text and the chain page now show each
  distinct line once.

## [0.25.0] - 2026-12-03

Chains can refuse wrong values with your own message, a step whose files come in rows can say which
folders they are in, a column no file has can be read as blank, and a plain expression is no longer
refused as too large.

### Added

- **Chains can refuse wrong values with your own message.** A new `checks:` key holds tests the
  chain's values must pass, each a `check` expression and a `message`. A false check refuses the run
  before anything runs, naming the check, your message and the values it read. Checks run again when
  the run starts and once a value is taken from a pipeline. A changed check needs a new confirmation.
- **Say which folders a step's files come from: `reads_under`.** `list_files` with `patterns_from`,
  and `read_csv`, `read_excel` and `read_json` with `paths_from`, can list the folders their rows may
  point into. A row naming a file anywhere else stops the run before anything is read. In a chain the
  step then counts as reading only the files under those folders, so two pipelines that each list
  their own folder and land the files elsewhere no longer have to wait for each other. `after:` still
  never overrides the hand-off check.
- **A column no file has can be blank: `missing_everywhere: fill_blank`.** With
  `missing_columns: fill_blank`, `read_csv`, `read_excel` and `read_json` can read a listed column that
  no file has as blank on every row, typed as `column_types` declares it or as text. This is for files
  that all predate a new column. Left out, such a column is still refused as a likely typo.

### Changed

- **A derived helper value no longer lists every pipeline.** The plan and the chain page show a
  derived value as used by the pipelines that name it, then "read by" the derived values and checks
  that read it. Parameters and taken values still list every pipeline they reach. On the chain page's
  data, each derived value has `used_by` (the pipelines naming it) and `read_by`.
- **A pipeline with a too-large formula now loads, and is refused at that step.** The refusal names
  the field, on the step's columns, before a row is read, as a type mistake in a formula is.

### Fixed

- **A plain expression is no longer refused as too large.** An expression such as
  `format_date(month_end(make_date(year([d]), month([d]) * (1 - least(mod(month([d]), 3), 1)), 1)), '%Y-%m-%d')`
  was refused as "more than 100,000 parts for the engine" in a chain's derived value and in a formula
  step, though it is small on its step's columns. The size is now counted only where the column types
  are known. A derived value that really is too large says to split part of it into another derived
  value. The refusal is `ExpressionTooLarge`, still an `ExpressionError`.

## [0.24.1] - 2026-12-02

A chain's plan no longer shows a start time it cannot know, and get_api can ask again after a timeout.

### Added

- **get_api can ask again after a timeout.** `retry_on_timeout: true` asks again when an answer does
  not come within `timeout`, under the same `retries` and waits as a 429, for a GET and for a POST that
  reads. When the retries run out, the refusal says how many times it timed out. post_api and put_api
  have no such setting, because a send that timed out may have arrived.

### Fixed

- **A chain's plan no longer shows a moment it cannot know.** A derived value worked out from
  `run_started()`, directly or through another derived value, is shown as "set when the run starts" in
  the plan, on the chain's page and in its check. A file or table named with it has that part shown as
  `<set when the run starts>`. Before, the plan showed a time that the run then did not use, so a person
  confirmed a file name that never appeared. The run still reads the clock when it starts, and its
  saved record holds the real value.

## [0.24.0] - 2026-12-02

A step that shows key lines when a run ends, readers that pick columns and take their files from a
step before, the run's start time as a function, today() in a database `where` and in chain values,
a land_files manifest kept elsewhere, and owner-only folders.

### Added

- **Show a few key lines when a run ends.** The new `show_message` tool takes a text column and shows
  each row as a line, such as "3 invoices due; total 1,234.56". `dantron-etl run` prints the lines
  after the run's other output, for a preview and a real run, and a chain prints each pipeline's lines
  at its end. The run page shows them under "Messages". Past `max_lines` (50 by default), a last line
  says how many more there are. A null line is refused, naming its row. It is Alteryx's Message tool.
  It never stops a run; that is still `assert_rows`.
- **Read only some columns from every file.** `columns: [invoice, amount]` on read_csv and read_excel
  keeps those columns, in that order, from each file; other columns are left out unchecked. A listed
  column a file lacks stops the run, naming the file, unless `missing_columns: fill_blank`; a column no
  file has is refused either way. read_json takes `missing_columns` with its `fields`.
- **Read the files a step before picked.** `paths_from: {port: paths, column: path}` on read_csv,
  read_excel and read_json reads the file each row names, as list_files writes it, zip entries
  included. So list_files, then filter, then a reader picks files by any rule. No rows, a blank path or
  a path given twice is refused. In a chain such a reader runs after every pipeline that writes a file.
- **New function `run_started()`.** It gives the moment the run started, by the real clock, to the
  second, the same in every row and step: Alteryx's DateTimeNow, read once. `--as-of` does not move it.
  A chain gives every pipeline and derived value one moment, and its confirmation still matches when
  the run starts later. The run records it as `run_started`.
- **land_files `manifest_to`.** Writes the manifest at another path, with the same content, so the
  landing folder gets only the landed files. It is refused inside the folder, inside a zip archive, or
  given with `manifest`. A manifest already at that path is replaced only with `overwrite: true`, and
  only if land_files wrote it.

### Changed

- **today() works out a window in read_table's `where`.** `[loaded_at] >= add_days(today(), -120)`
  now reads the last 120 days. The library works the date out with the run's date and sends it as a
  value; the database's clock is never asked.
- **A chain's derived values may call today().** It gives the chain's one date, the same date every
  pipeline gets, from `--as-of` or the project's time zone. 0.23.0 refused it.

### Fixed

- **Owner-only folders.** With `permissions: owner_only`, every folder a step makes, including those
  `make_folders` makes above it, is now the owner's alone (0700) in write_csv, write_excel, write_pdf,
  package_files, land_files and get_api. Before, those folders got the usual permissions. A folder
  already there keeps its own.

## [0.23.0] - 2026-12-02

Chain values worked out from parameters or taken from an earlier pipeline, files read inside zip
archives, a database connection built from parts with a read-only check, and an old bundle moved
aside instead of refused.

### Added

- **A chain can work values out from its parameters.** `derived:` gives each one as an expression,
  such as `period_end: month_end([period])`, so a period's first day, last day and label can never
  disagree. Each may read the parameters and the derived values above it. Pipelines use them as
  `${rules.name}`, and a derived date reaches them exactly as a date parameter does. They cannot be
  given for a run; give the parameters they read. `today()` is refused in them.
- **A chain can take a value from an earlier pipeline's result.** `from_pipelines:` names the
  pipeline, the one-row file it writes, the column, and an `example` to check the chain with. Once
  that pipeline finishes, the value is read, the derived values are worked out again, and the whole
  chain is checked again before anything else starts. Every pipeline that uses it must run after that
  pipeline. Zero rows, two rows or a blank value are refused. When that pipeline does not run in this
  run, the value must be given; a file an earlier run left is never read.
- **Read files inside zip archives.** A path can name a file inside a zip archive:
  `sent/2026-03.zip!reports/ledger.xlsx`. `read_csv`, `read_excel` and `read_json` read it where it
  sits, on disk or in S3, without unpacking it. A pattern such as `sent/*.zip!*.xlsx` reads every
  matching file in every matching archive, and `list_files` lists them. A missing or damaged archive,
  a missing or encrypted file, and a zip inside a zip are refused by name. A chain counts a read
  inside an archive as a read of the archive.
- **A database connection can be built from parts.** On `read_table`, `write_table` and
  `publish_tables`, `connection` may be a Postgres address's parts: `host`, `port` and `database`
  written or named by a variable (`host_from` ...), and `user_from` and `password_from`. The user and
  password never sit in the file and are never shown.
- **`read_table` can insist on a read-only login.** `require_read_only: true` stops the step, before a
  row is read, unless the session cannot write: Postgres must report `transaction_read_only` as `on`,
  and SQLite must be opened as `file:<path>?mode=ro`. It checks only; it never tries a write.
- **`package_files` can keep a bundle's name.** `on_existing: move_aside` moves the old folder and its
  zip into `_replaced_<UTC time>` beside it, then puts the new bundle in its place, all or nothing. A
  bundle is never deleted or overwritten.

### Changed

- **Writers refuse a path containing `.zip!`.** A file named like `out/a.zip!b.csv` used to be written
  as is. It is now refused, because nothing is written into an archive.

## [0.22.0] - 2026-12-02

Grid formulas keyed on row and heading, files and bundles named from one row of data, folders made
when missing, landed files kept to their owner, a date written as text, and JSON keys picked by name.

### Added

- **A grid of SUMIFS keyed on the row and the heading.** `write_excel`'s `across` takes `match` (or
  `match_this` and `match_other`), so each cell adds up only its row's rows under its column's
  heading: `=SUMIFS(...,D$4,...,$A5)`. Keys match and are escaped as in `sum_from`, a weighted
  `across` takes them in both halves, and every cell is still checked against the flow's figure.
- **A fixed criterion on `sum_from`, `average_from` and `count_from`.** `where: {partner: Partner A}`
  adds a criterion that is the same on every row, with a `match` or alone, such as a total beside a
  label. Values are text, whole numbers or true/false. Text matches ignoring capitals, and `* ? ~` or
  a leading `< > =` match only themselves. A value or column that cannot match is refused before
  anything is written.
- **One file named from a port of one row.** `write_csv`, `write_excel` and `write_pdf` take
  `file_name_port: <port>` with `file_name_from`. The name comes from that port's one row, and the
  step writes one file. The other ports need not carry the column and are not split by it. Zero rows
  or several are refused before anything is written. Every check a per-value name gets still applies.
- **Make a missing output folder.** `make_folders: true` on `write_csv`, `write_excel`, `write_pdf`,
  `package_files`, `land_files` and `get_api` (`land_to`) makes the folder and any folder above it.
  It is made only after every check has passed, just before the first write, so a refused step leaves
  no folder. Left out, a missing folder is refused as before. An `s3://` address needs none.
- **Landed files can be the owner's alone.** `permissions: owner_only` on `land_files`, and on
  `get_api` with `land_to`, makes a landing folder the step makes, every landed file, the manifest and
  `landing.json` open to the account that ran the flow alone, from the moment each is written. A
  folder already there keeps its permissions. It is refused on Windows, for an `s3://` folder, and on
  `get_api` without `land_to`.
- **`package_files` can name its bundle from data.** Write `folder: out/bundles/Bundle_*` with
  `folder_name_from: name`, and wire one row to the new `folder_name` port. No row or several rows
  stop the run, and the name must be safe on any computer.
- **`package_files` checks a file's name against a pattern.** A row's `must_match` is a regular
  expression its name must match, such as `November|Nov|2026-11`. Every pattern is checked before
  anything is copied.
- **`format_date` writes a date as text.** `format_date([report_date], '%Y%m%d')` gives `20261130`,
  and `'%B'` and `'%b'` give `November` and `Nov`. Names are English on every computer. A part that
  follows the language settings, a flag such as `%-d`, or a time of day on a date is refused when the
  file loads.
- **Read only the keys you name from JSON records.** `get_api` and `read_json` take
  `fields: [id, database_id]`. Each record keeps only those keys, one column each, in that order; a
  dotted name such as `owner.name` reads a nested key. An answer that is one object holding lists of
  objects, such as a saved report's description, is then one row. It was refused before, and still is
  without `fields`. A named field missing from a record, or holding an object or a list of objects, is
  refused, naming the record.

### Changed

- **write_csv works out its input ports from its settings**, as the other writers do, so it can read
  a naming port. Existing pipelines load and run unchanged.

### Fixed

- **A write_excel lookup's key is checked as one column** when a workbook leaves columns out with
  `drop_empty_columns`. It was read letter by letter, so a dropped key was refused later without
  naming the workbook.

## [0.21.1] - 2026-12-02

get_api reads rows given as lists, and checks the rows it read against the source's own count.

### Added

- **Rows given as lists, named elsewhere in the answer.** `get_api` and `read_json` read
  `{"cols": [...], "rows": [[...]]}` with `column_names_at` and `column_name_key`. Each list becomes
  a row in the names' order, read exactly as an object's values are. A row of the wrong length, a bad
  or repeated name, and pages that name different columns are refused, naming the page and the row.
- **Check the rows against the source's own count.** `get_api`'s `total_at: '@odata.count'` reads the
  total from the first answer of each request. The run stops, before anything is landed, when the rows
  read differ from it. Each manifest entry records it as `total`, and `replay_from` checks it again.

## [0.21.0] - 2026-12-02

Exact refs and a count in write_excel formulas, writers that share a folder, and dates and times read
the same way everywhere. Two changes can stop a flow that ran before; see Changed.

### Added

- **write_excel `count_from` counts the rows of another table that match a row's keys.** It writes
  `=COUNTIFS(...)`, matching and escaping keys as `sum_from` does, with `match` or
  `match_this`/`match_other`. A row nothing matches gives 0, and so does every row when the other
  table has no rows.
- **A one-file-per-value writer can leave other files alone.** write_csv, write_excel and write_pdf
  take `except_matching`, a list of file names in the folder that fit the path but are not the step's,
  such as `['report_*_backup.xlsx']`. They are never counted as left over and never removed by
  `clear_matching_files`. A value that would give such a name is refused. A pipeline whose other step
  writes such files now loads.

### Changed

- **Breaking: cast_columns reads text dates and times as read_csv does, and no longer drops a time
  zone.** Text with `Z` or `+02:00`, a comma fraction, a second of 60 or a single-digit part now stops
  the run. Before, the zone or the fraction was lost, or the second rolled over, without a word. A
  Time now reads `10:00:00`, and refuses `10`, which used to read as 10 nanoseconds.
- **Breaking: a write_excel `sum_from` or `average_from` whose key columns cannot match is refused
  however many rows the table has.** Before, a table with no rows let it through. Now a missing key
  column, or keys of different types, is refused on every run, as `count_from`'s are.
- **A write_excel ref keeps the type of the column it points at.** A Decimal amount times a ref to a
  Decimal rate is now worked out exactly, where before it was refused as an exact value meeting a
  float. A ref to a template cell is still a float. An exact result is checked against an exact figure
  exactly, and saved as held.

### Fixed

- **A declared Datetime reads the forms people write.** With no `format`, `column_types` in read_csv,
  read_json and get_api refused `2026-11-30`, `2026-11-30 14:05` and even `2026-11-30T14:05:09`;
  only a value with a fraction of a second was read. They now read all of those, and
  `2026-11-30T14:05:09.5`. A Time reads `14:05`, `14:05:09` or `14:05:09.5`. A given `format` reads
  as before.
- **write_excel `average_from` refusals name `average_from`**, not `sum_from`.

## [0.20.5] - 2026-12-02

repair-pivots rebuilds caches whose rows are gone, and never relinks a cache to a copy of another's
rows.

### Added

- **`dantron-etl repair-pivots --rebuild-on-open` mends workbooks whose pivot caches' rows are
  gone.** In some files openpyxl wrote the first cache's rows into every part, so the other caches had
  nothing to relink to and were refused. With this flag, each such cache keeps no rows and is rebuilt
  from its tab when the file is next opened in a spreadsheet. Until then its pivot's cells keep their
  last values, which a program reading the file without a spreadsheet will see. A cache reading
  another workbook or a connection, or a file where a cache's rows could be in two places, is still
  refused.

### Fixed

- **`repair-pivots` no longer links a cache to a copy of another cache's rows.** 0.20.4 could relink a
  cache to a byte-identical copy of another cache's records, so its pivot showed the other cache's
  figures until refreshed. Such a file is now listed as "cannot be repaired without
  --rebuild-on-open". Run `--check` again over files repaired with 0.20.4.

## [0.20.4] - 2026-12-02

A command to repair existing workbooks whose pivot caches read another cache's rows.

### Added

- **`dantron-etl repair-pivots` mends workbooks whose pivot caches read another cache's rows.**
  openpyxl's save, and this library before 0.20.3, wrote a workbook of several pivot caches with
  every cache linked to the first cache's rows, so a spreadsheet asked to repair it or showed a pivot
  built on the wrong rows. `--check` lists the workbooks affected and changes nothing; `--out` writes
  repaired copies and `--in-place` repairs the files themselves. Only the links change. A workbook
  whose rows cannot be matched to their cache for certain is named and left alone.

## [0.20.3] - 2026-12-02

Templates with pivot caches: each cache linked to its own rows, and pivot rows copied instead of read,
so a large template fills about ten times faster.

### Fixed

- **A workbook with several pivot caches links each cache to its own rows.** Since pivot support
  (0.17), every cache of a template with more than one was saved linked to the first cache's rows,
  and a spreadsheet could repair the file on opening. A pivot sharing its cache with a pivot on
  another tab could also be linked to the wrong cache. Both come from the spreadsheet library's save
  and are now corrected whenever a template is opened.
- **A template's pivot rows are no longer read.** write_excel turned every row a pivot cache keeps
  into objects, once for every tab, which was most of the run on a large template. The rows are now
  copied into the written workbook byte for byte. A fill on a template of six tabs and four caches of
  100,000 rows went from 183 s to 17 s.

### Changed

- **A template is read fewer times.** With `template_values_only`, the checks share one read and the
  saved values are read once for every workbook a step writes. With `file_name_from`, the template
  opened to check tab names is the one the first workbook is written into.

## [0.20.2] - 2026-12-02

Four defects an adversarial review of 0.20.1 proved, one of them a wrong figure.

### Fixed

- **A formula can no longer read only the first tab of a tab with `overflow`.** A `terms` row naming
  such a tab is refused before any file is written, naming the tab, the port and its column. In
  0.20.1 it was written as a SUM over the first tab only, while the saved figure covered every row.
- **read_json and get_api no longer read nested or empty records as one row.** An object is one
  record only when it holds no list, at any depth, that is empty or holds objects. So
  `{"status": "ok", "result": {"items": [...]}}` and `{"count": 0, "items": []}` are refused again,
  naming the path to put in `records_at`, such as `result.items`. Lists of plain values are still kept
  as text. This narrows 0.20.1's "one object is one row" change.
- **A streamed tab keeps a date's number format.** A date or timestamp column given a format that is
  not a date's, such as `0`, shows that format, as without `streaming`.
- **A streamed tab no longer stops when `drop_empty_columns` removes a formula's column.** The rule
  for that column is skipped, as without `streaming`.

## [0.20.1] - 2026-12-02

Joins that declare how their keys relate, one-row summaries, one streamed tab in a pack, and tab
fonts that reach every title.

### Added

- **join says how its keys relate.** `expect: many_to_one`, `one_to_many` or `one_to_one` stops the
  run before joining when a key repeats on a side that must hold it once, naming the side, the keys
  and their row counts. A null key is never a repeat. Left out, join is unchanged. Use
  `many_to_one` for joins against reference tables, so a repeated rate or term cannot double money.
- **group_by can summarise every row into one.** Leave `by` out for a single row of totals, even
  from no rows (counts give 0, as SQL's aggregate without GROUP BY). `by: []` is refused.
- **Stream one long tab of a pack.** `streaming: true` on a sheet entry writes that tab a slice of
  rows at a time, while the other tabs (a notes cover, a tab of blocks) are built as usual in the same
  workbook. The cells are the same as without it, and memory stays flat for the long tab.
- **One tab name from different ports in different files.** Two sheet entries may name the same tab
  when both set `omit_when_empty: true`. Each workbook takes the tab from the entry with rows there; a
  workbook where both have rows is refused, naming both ports.
- **A text style can name a font.** `text_styles: {h1: {font_name: Georgia}}` beats the tab's `font`
  for text in that style.

### Changed

- **read_json and get_api read one object as one row.** An object whose values are all objects
  still needs `key_column` in read_json, and is refused by get_api. With `records_at` left out, an
  object holding a list of objects is refused, naming the key to put in `records_at`.
- **A formula rule that picks no row is skipped.** A rule whose `when` is false or empty on every
  row of a workbook no longer refuses a table that `omit_when_empty` left out of that workbook.

### Fixed

- **A tab's font reaches its title rows.** `font` on a sheet entry now also sets the title rows,
  fixed cells, header band and block title rows, not only the tables.

## [0.20.0] - 2026-12-02

APIs in both directions: get_api reads by POST, reads CSV, makes many requests from a plan, and lands
and replays its answers; post_api and put_api send rows; land_files lands hand-made files the same
way (42 tools now).

### Added

- **get_api reads a saved query by POST.** `method: post` sends a JSON `body`, or `body_from` a
  one-row port. A body that is not JSON is refused before anything is sent.
- **get_api reads CSV answers.** `format: csv` reads each answer by read_csv's rules, `column_types`
  included.
- **One get_api step can make many requests.** `requests_from` makes one request per row of a plan
  table, in order, and `request_column` says which request each row came from. `max_rows` stops a
  request whose answers reach an export cap, so a capped export cannot look complete.
- **API answers can be landed and replayed.** `land_to` saves every answer as it came, named by
  `land_name` or `land_name_column`, with a `manifest.json` keyed by file name (request, source,
  method, status, received_at, bytes, sha256, rows, page) that holds no secret. `replay_from` reads
  the answers back, checked against their SHA-256, without calling the API, and gives exactly the
  rows the live call gave.
- **Land hand-made files the way get_api lands answers.** The new `land_files` tool copies files
  byte for byte into a landing folder, with the same manifest, so one `read_json` with
  `key_column: file` reads either. A file that changes while it is landed stops the run; a folder
  whose manifest another step wrote is refused, and `manifest: files.json` gives the step its own.
- **Send rows to a web API: `post_api` and `put_api`.** Each row goes as its own JSON request, or
  all rows in one with `send: all_rows`. The address can take a column, as in
  `invoices/{invoice_id}`. A Decimal is sent as its exact digits. Every answer is a row on
  `responses`. A failed request stops the run, saying first how many requests were already
  accepted; `on_error: record` carries on. Nothing is sent until everything is checked; a POST is
  sent again only after 429 or 503, a PUT also after 500, 502 or 504; redirects are never followed;
  a preview never sends.
- **Chains order landings.** `land_to` and `land_files`' `folder` count as writing every file in the
  folder, and `replay_from` or any read inside it as reading them.

### Fixed

- **No part of a secret in an error message.** A response body quoted in a refusal has its secrets
  hidden before it is cut short.
- **A landing never writes over another step's file.** get_api refuses to land a name already in the
  folder unless its own manifest listed it and `overwrite` is set.

## [0.19.4] - 2026-12-02

A PDF title per document, date headings in workbooks, and side-by-side block titles.

### Added

- **A PDF table's title can come from a column.** `title_from: <column>` on a write_pdf table block
  gives each document its own title. Every row of a document must hold the same value; an empty one
  draws no title. The column is not drawn.
- **Date headings in a workbook.** `date_headings: {format: "mmm yy"}` on a write_excel sheet entry
  or block writes headings such as `2026-03-31` as real dates in that format, or only the listed
  `columns`. The column keeps its name for every rule and formula.

### Fixed

- **A block beside the table, with its own title, is no longer refused next to the tab's title
  rows.** A title row takes only the cell it is written in; a block or cell on that cell is still
  refused.

## [0.19.3] - 2026-12-02

Nested exact arithmetic no longer exhausts memory; number rules keep their places; wildcard keys in
sum_from; faster template fills.

### Added

- **A number in a rules file keeps the places you wrote.** `rate: 1.10` is written into an expression
  as `1.10`, so beside an exact decimal column it counts 2 places, as `1.10` typed there does. This
  applies to rules files and the project settings files; a whole number stays a whole number. A
  pipeline whose rules hold such numbers gets a new fingerprint once, so a cached port is not reused
  that first time.

### Changed

- **write_excel `sum_from` and `average_from` match a key with `* ? ~` or a leading `< > =` exactly**
  instead of refusing it. The formula escapes it with `SUBSTITUTE` and `"="&`, only in a key column
  that needs it.
- **write_excel reads a template fewer times when filling a tab**, and scans the tab's cells faster.

### Fixed

- **Nested exact arithmetic no longer exhausts memory.** Each exact operation read its values
  several times, and a value that was itself a calculation was copied at every read, so nesting
  multiplied the work: `round([a] * round([g], 12) * [r], 10)` never finished and could use tens of
  gigabytes. Each such value is now worked out once. That expression compiles in a fraction of a
  second and works out 20,000 rows in about a tenth of a second. Every answer is the same as before.
- **The same fix covers functions that read a value many times** when nested: `mod`, `month_end`,
  `months_between`, `days_between`, `round`, `greatest`, `floor` and `ceil`.
- **An expression too large for the engine is refused before any row is read.** A compiled
  expression past 100,000 parts stops the step, naming the expression and saying to split it across
  formula steps. Nothing written plainly within the expression limits reaches it.
- **A sort saved inside a filled tab's filter dropdowns is kept.** One saved on the tab itself is
  refused as `saved_sort` unless listed in `accept_template_losses`, as before.

## [0.19.2] - 2026-12-02

A new tool, read_json (39 tools now), a `fill()` function for text, error cells read on purpose, and
more control over templates and hidden columns.

### Added

- **Read a JSON file with `read_json`.** It reads one `.json` file, or every file a pattern
  matches, on disk or in S3, one row per record, the way `get_api` reads JSON: `records_at`, nested
  keys as columns with dots, lists kept as their text, and an exact `Decimal` from `column_types`. An
  object of objects, such as a manifest keyed by file name, is read with `key_column: file`, one row
  per key, in the file's order. Invalid JSON is refused, naming the file, line and column, and so is
  a key named twice in one object. The saved run records each file's SHA-256.
- **Fill placeholders in text with `fill()`.** `fill('Fee is {pct} of {base}', 'pct', [pct_text],
  'base', [base_label])` gives "Fee is 15% of revenue". Every placeholder must be filled: a template
  written in the file is checked when it loads, and one read from a column stops the step on a row it
  cannot fill, naming the placeholder and the rows. `{{` and `}}` write a brace. Values must be text;
  use `format_number()` for figures. A null gives null, as `concat()` does.
- **read_excel `error_cells: empty | text | refuse`** says what a cell holding an error value such
  as #N/A reads as: empty (the default, as before), its error text, or a refusal at the first one.
  Error cells are found in `.xlsx` workbooks only.
- **write_excel `accept_template_losses`** lists, by name, what a filled template tab may lose, such
  as `threaded_comments`. A listed kind is dropped instead of refused, and the run's note says what
  was dropped. Formulas that spill cannot be accepted.
- **write_excel `hidden_columns`** hides written columns on a sheet entry or a block. Each column
  keeps its width and its cells.

### Changed

- **read_excel notes error cells it reads as empty**, counted by column. The values are unchanged.
- **Every refusal of a tab to fill names the kind of loss** to list in `accept_template_losses`.
- **write_excel says how to round a Decimal that is too long for a cell**: the refusal suggests
  `round([column], N)` in a step before it, or says when rounding cannot help.

### Fixed

- **`template_values_only` no longer refuses a formula whose saved result is empty text**, such as
  `=IF(A1>0,"",1)`. It is written as an empty cell. A formula with no saved result is still refused.

## [0.19.1] - 2026-12-02

S3 for an account that may use only one folder of a bucket.

### Fixed

- **S3 works for an account kept to one folder of a bucket.** S3 answers a question about a missing
  file with 'access denied' when the account may not list the whole bucket, so writing a new file
  under such an account was refused before anything was written. The check now lists the file's own
  name, which needs only that folder: a new file is written, an existing one is found, and a file
  outside the folder is still refused.
- **The list of what a real run will write shows an S3 address as written**, not joined onto the
  project folder as a local path.

## [0.19.0] - 2026-12-02

Getting data in from web APIs and in and out of Amazon S3: a new tool, get_api (38 tools now), and
`s3://` addresses in the file tools.

### Added

- **Read records from a web API with `get_api`.** It asks a service that answers in JSON, such as
  the Bank of Canada's exchange rates, and gives a table. `records_at` finds the list, nested keys
  become columns named with dots, and `paging` follows every page: a next link (OData's included),
  page numbers, offsets, a cursor or the Link header. Needing more than `max_pages` stops the run;
  it never cuts the rows short. Busy or failing servers are retried, honouring Retry-After.
- **Credentials come only from environment variables.** `auth` takes `bearer`, `basic` or
  `oauth2_client_credentials`, and `header_from` sends an API key. A secret never appears in a
  message. Plain http is refused except to this computer, and a redirect to another host is refused.
- **A `Decimal` from an API is exact.** `column_types` builds it from the number as the answer
  wrote it, never through a float. Too many places is refused, as in read_csv.
- **Files in Amazon S3.** read_csv, read_excel, list_files, write_csv, write_excel (and its
  template) and write_pdf take an `s3://bucket/key` address wherever they take a path or a pattern.
  A write uploads the same bytes a local write makes, after the same checks. Sign in with
  `aws sso login` and name the profile in `aws_profile`. A pipeline never holds a key. Install the
  `s3` extra.
- **S3 encryption is the bucket's unless you ask.** `s3_encryption: aws:kms` (with `s3_kms_key_id`)
  or `AES256` sets it per upload. No upload sets an ACL, and `permissions: owner_only` is refused
  with an S3 path.
- **Some things stay local for now.** package_files and write_pdf's logo refuse an S3 address.
  Other storage (`gs://`, `az://`) is refused, naming what is supported.

## [0.18.4] - 2026-12-02

A bare date read as midnight, and one PDF that some weeks is not written. One receipt status is new: see Changed.

### Added

- **A bare date reads as its midnight.** cast_columns to `Datetime` reads '2026-01-05' as
  2026-01-05 00:00, and accepts a space or a 'T' before the time, so a column mixing the forms (as
  a spreadsheet read as text gives) converts in one step.
- **write_pdf `allow_empty` for one file.** Without `file_name_from`, a run where every port is
  empty writes no PDF.

### Changed

- **A writer's receipt says `removed` when a skipped file took last run's copy away.** write_excel
  (`skip_file_when_empty`) and write_pdf (`allow_empty`) remove a file left at the same path, so it
  cannot stand in for this run's, and now say `removed` rather than `skipped`. package_files leaves
  out `removed` rows as it does skipped ones. A step checking for exactly 'skipped' should allow both.

## [0.18.3] - 2026-12-02

A template pivot whose date field is grouped is written again.

### Fixed

- **A template pivot with a grouped date field is no longer refused.** A field the pivot derives,
  such as 'Quarters (Date)', or a calculated field, was looked for among the written columns and
  refused. They are rebuilt on refresh, so they are skipped now; the field a grouping is built from
  must still be written, and its absence is refused naming both.

## [0.18.2] - 2026-12-02

Layout gaps found while rebuilding real workbooks and PDF invoices on 0.18.1.

### Added

- **A blank heading can keep the heading row's look.** `blank_headings_styled: true` gives each
  blank heading cell the same bold, border, fill and alignment as its neighbours, so a boxed heading
  row has no gap. Left out, a blank heading is a bare cell, as before.
- **A tab named from another port can hold blocks.** `sheet_name_from_port` names one tab, so a
  table and blocks under it work there as on any tab. A test now pins it.
- **write_pdf column alignment.** `align: [{column, align}]` on a table block lines a column's
  cells and heading up left, center or right, so figures written as text sit flush right like
  numbers. Rules also take a `type`; a column rule beats a type rule.
- **write_pdf table position.** `position: center | right` places a table narrower than the page
  across it. Left out, left, as before.
- **write_pdf letterhead labels.** `label_style: {bold, align}` on the letterhead draws plain labels
  set against their values. Left out, bold and lined up left, as before.

## [0.18.1] - 2026-12-02

Two layout gaps found while rebuilding real workbooks on 0.18.0.

### Added

- **A tab named from another port.** `sheet_name_from_port: {port, column}` fills the `*` in a tab's
  name from one value in another port, such as `Billed in *` and a month label made in the flow.
  The tab is named even in a month when its own port has no rows, so with `allow_empty` it is
  written with headings only instead of being left out. With `file_name_from`, a names port carrying
  that column gives each workbook its own name.
- **Leave a notes tab's row heights to the spreadsheet.** `paragraph_heights: auto` on a notes tab
  stores no height for its paragraph rows, so a spreadsheet fits each wrapped row to its text when
  it opens the file. Left out, the counted estimate is stored as before.

## [0.18.0] - 2026-12-02

What the writers still lacked to lay out every invoice, statement and workbook without a script:
filling partners' templates in place, empty columns and blocks left out per file, heading labels,
large tabs streamed, and more. Two changes can affect an existing flow: see Changed.

### Added

- **Fill a template tab in place.** `template_tab: fill` keeps a template tab's own cells, styles,
  pictures, formulas and dropdowns, and writes the rows into it at `at`. `clear` empties last run's
  values first, keeping their styles. Anything the tab holds that would be lost on saving, or a
  written cell landing on a formula, a merged range, a table or a pivot, is refused by name.
- **Formulas can read a template cell.** A `refs` entry may give `template_cell: "'Ledger'!L2"`.
  The formula reads that cell and is checked against the figure the template saved there.
- **Keep or blank a template's formula errors.** `template_formula_errors: keep | blank` lets
  `template_values_only` write a saved #N/A as an error, or leave the cell empty, and the run says
  how many on which tabs. Left out, it still refuses.
- **Empty columns left out per file.** `drop_empty_columns` on a write_excel table, or a write_pdf
  table block, leaves out a listed column, or every column of a listed type, that is empty in that
  workbook, tab or document. A partner with figures for one quarter gets one quarter column. A
  formula reading a left-out column is refused before anything is written.
- **Empty blocks left out.** `omit_when_empty: true` on a write_excel block leaves it out where its
  port has no rows. Later blocks move up or across.
- **Heading labels.** `heading_labels` and `heading_labels_from` change the text of a heading cell,
  in write_excel and write_pdf. The column keeps its name for every rule and formula. A labels port
  is split per file when it carries the `file_name_from` column.
- **Blocks side by side.** `columns_after_previous: N` puts a block N blank columns to the right of
  the table before it, on the same heading row.
- **Turned tables.** `orientation: columns` writes the column names down the first column and each
  row in the next column along.
- **A large tab is written a slice of rows at a time.** `write_excel` takes `streaming: true`.
  Memory stays flat however many rows there are, and the workbook holds the same cells as without
  it. What it cannot write the same way is refused with it, naming the setting.
- **Rows past a tab's limit go on to new tabs.** With streaming, `overflow: {sheet: "Ledger *",
  start: 2}` puts rows past the 1,048,575 a tab holds on `Ledger 2`, `Ledger 3` and so on, each
  repeating the headings.
- **Text in formulas.** A `value` formula may use `len`, `left`, `right` and `concat`, written LEN,
  LEFT, RIGHT and &, and checked against the flow's figure. Text a spreadsheet would count or read
  differently is refused.
- **A blank weighted average.** `across` takes `zero_weight: blank`: a cell whose weights add up to
  0 is written `=IF(...=0,"",...)` and shows blank. The flow's figure there must be empty.
- **A live total under a table.** `sum_of: {port, column}` writes `=SUM` over a whole column of
  another table in the workbook, or 0 when it has no rows. The flow works out the total; the cell
  shows where it comes from.
- **Columns beside a table.** `table: {exclude_columns: [...]}` writes the right-most columns
  outside the spreadsheet table, such as a check column.
- **Smaller write_excel layout options.** `fit_min_width`, `notes_width`, `row_height` in a text
  style, `header: {height}`, and a header band's own `style` with `fill_unbanded`.
- **write_pdf look and empty runs.** `blank_headings`, `heading_style`, `title_style`,
  `widths_fit: shrink` (narrow stated widths to fit the page instead of refusing), `logo_width` and
  `logo_height`. With `file_name_from` and no rows, `allow_empty: true` writes no PDF and hands on
  one `skipped` row.
- **Grid columns in calendar order.** `cross_tab` takes `names_order_from`, a column whose value
  sets the order of the new columns, so `Jan 2026, Feb 2026, Mar 2026` no longer come out in text
  order. Each label must have exactly one order value.
- **List the files a table of patterns names.** `list_files` takes `patterns_from`, an input port
  with one pattern per row; the row's other columns follow each file. Patterns that matched nothing
  come out on a new `unmatched` port and the run goes on.
- **Empty folders in a bundle.** A `package_files` row with no path and a `folder` makes that
  folder, empty, in the bundle and the zip.
- **One real run of a chain at a time.** A second real run of a chain with the same values is
  refused, naming who started the first and when. A lock left by a killed run on the same computer
  is cleared by the next run.

### Changed

- **`**` in a list_files pattern now crosses folders.** A pattern that already held `**` lists
  more files than before. read_csv and read_excel patterns are unchanged.
- **A ref no longer needs `where` in the pipeline file's shape**, since a `template_cell` ref has
  none. A ref with neither is still refused.

## [0.17.0] - 2026-12-01

A template's pivot tables follow the rows written and are worked out again on opening. A flow
whose template pivot reads a tab the step rewrites must now say `pivots: {refresh_on_open: true}`:
see Changed.

### Added

- **write_excel `pivots: {refresh_on_open, clear_filters}`.** A pivot table in the template that
  reads a tab the step writes is pointed at the rows written, its old figures are cleared from its
  cells, and a spreadsheet works it out again when it opens the file. `clear_filters` shows every
  item, clearing the template's filters, with '(All)' beside each page filter's label. Every column the pivot uses must be written.

### Changed

- **A template's pivot table that reads a tab the step rewrites is now refused without
  `pivots: {refresh_on_open: true}`.** Before, it went on showing the template's figures until
  someone refreshed it by hand. Add the setting to keep such a flow running.

### Fixed

- **package_files wrote its README with Windows line endings on Windows**, so the same bundle had
  different bytes and checksums on different computers. Lines now end with a line feed everywhere.

## [0.16.0] - 2026-12-01

A new tool, list_files (37 tools now). Fixed columns in cross_tab, exact Decimal formula columns,
owner-only files from every writer, more write_excel layout and template settings, and receipts
that read the same on Windows.

### Added

- **cross_tab `names`** makes exactly the listed columns, in that order, such as a quarter's three
  months. A month with no rows still gets its column, all null, so a later step that reads it by name
  works every period. A value not listed stops the run, naming it.
- **formula `places`** writes a column as an exact Decimal with those places, so a typed-in `0.00`
  stacks under a Decimal column without a cast_columns step. A value that does not fit without
  rounding stops the run.
- **`permissions: owner_only` on write_excel, write_csv and write_pdf**, as on package_files: only
  the account that ran the flow can open each file, from the moment it is made, including a file
  overwritten that others could read before. Refused on Windows.
- **write_excel layout:** `headings: false` writes a table or block with no heading row, so lines
  can continue the table above with `gap_after_previous: 0`; `tab_colour`; and `row_height` for
  every row of a tab. A notes paragraph that wraps onto several lines now gets a row tall enough
  for them, so a notes tab with long paragraphs is written with those row heights.
- **select_columns `drop_when_empty`** leaves out the named columns that are empty on every row,
  such as a summary's optional columns that appear only when used.
- **write_excel on a template:** `keep_template_tabs` keeps only the listed template tabs, leaving
  out the others the step does not write; `template_values_only: true` writes each formula on a
  template tab that stays as the result the template last saved. A formula with no saved result, or
  with an error, is refused before any file is written.
- **A new tool, `list_files`**, makes a table of the files a pattern matches: path, name, folder,
  size and when each last changed, without reading them. A pattern that matches nothing stops the
  run unless `allow_empty: true`.

### Fixed

- **A writer's receipt names each file as the step was given it.** On Windows, a file per value was
  reported with every `/` turned into `\`, and package_files' `source` likewise, so the same flow
  gave different receipts on different computers.

## [0.15.0] - 2026-12-01

A period grid in write_pdf, four more formula kinds in write_excel, and a fix for formula cells
saved without their figure when lxml is installed.

### Added

- **write_pdf lays out a period grid.** Format rules by `type` as well as `column`, and per row with
  `when`; `percent`; `zero_text` and `empty_text` such as "-"; `cell_styles` for one column of the
  rows picked; single rules with `line_above` and `line_below` on a row or a cell, at a
  `line_weight`; and column `widths` in inches.
- **More write_excel formula kinds.** `lookup` takes a value, text or a number, from the one
  matching row of another table (`=IFNA(INDEX(...,MATCH(...,0)),default)`); `average_from` is
  `sum_from` averaged (`=AVERAGEIFS`); `count` is another table's row count (`=ROWS(...)`); and
  `total: subtotal` writes `=SUBTOTAL(9,...)`. A formula may now give text, checked against the
  flow's text and saved in the cell.

### Fixed

- **With lxml installed, formula cells were saved without their figure.** openpyxl writes through
  lxml when it is installed, and writes an empty value differently there, so the figure was not put
  in. A program reading the file before a spreadsheet recalculated it saw blanks. Both ways are now
  filled, and a figure that cannot be saved stops the save instead of going missing.
- **With lxml installed, a workbook written onto a template had unreadable properties.** The
  template's date made was copied in a way only one of openpyxl's two writers accepts. Now only the
  date is copied.

## [0.14.2] - 2026-12-01

The last layout points for real workbooks, and every journal and summary example made synthetic.
0.14.1 was tagged but not published to PyPI, so this is the first version there with its changes as
well: see 0.14.1 below.

### Added

- **More layout:** a title row may set its own
  `column`; a fields list takes `label_width` and `value_width`.

### Fixed

- **A blank heading no longer carries the heading's fill, border or bold.** It has neither text nor
  look, as in the workbooks it replaces.

## [0.14.1] - 2026-12-01

What rebuilding real workbooks on 0.14.0 showed was still needed, and two fixes
to column widths. Column widths in every workbook change slightly: see Fixed.

### Added

- **write_excel layout and formulas:** `blank_headings` leaves a column's
  heading empty; `sum_from` pairs differently named columns with `match_this` and `match_other`;
  a notes tab takes blocks under its paragraphs; a block placed `gap_after_previous` rows down
  takes its own `column` and `title` rows, so a labelled block follows a table of any length; and
  `text_styles` changes the named styles (h1, h2, body, note, warn) for a workbook.
- **write_excel lists and totals:** `kind: fields` writes a list
  of labels and values each of its own type and format, which a formula can reference; a `label`
  text style; `wrap_paragraphs: false` on a notes tab; and `row_total` across one row of another
  table, picked by `port` and `where`.

### Fixed

- **A width below 13 was written as 13.** Since 0.14.0, any stated or fitted width under 13
  characters came out 13 wide. It is written as given.
- **Column widths are the characters shown.** A width of 14 now shows 14 characters, stored as
  14.71 as xlsxwriter and pandas store it. Before, every stated or fitted column showed about 0.7
  of a character less than asked.

## [0.14.0] - 2026-12-01

Pipelines can now produce their finished deliverables themselves: styled and laid-out workbooks
with checked formulas, PDF invoices and statements, and a checked folder to send. Existing
pipelines run as before. reportlab is a new dependency.

### Added

- **write_excel styles a tab the way a finished deliverable looks.** On a sheet entry: `font`
  for every cell; a fuller `header` (fill, border, colour, alignment, wrapping, beside bold and
  size); `row_styles` to style whole rows where a true/false column is true, such as a bold total
  row; `cell_styles` for one column or every column of a type, on every row or only where a
  true/false column is true; `body` for every data cell, such as a thin box border;
  `header_styles` for one column's heading; `freeze`, `autofilter` and `gridlines`; and `fit_max_width` to change
  the 60-character cap of `fit_widths`. A column that only picks styled rows is not written. No
  style changes a value or a number format.
- **write_excel builds packs, not only tabs.** `title` puts rows of text above a table;
  `kind: notes` makes a cover tab of styled paragraphs, such as READ ME; `first: true` puts a tab
  first, before the template's; `sheet_name_from` writes one tab per value of a column; and
  `file_name_from` now works with several sheet entries, each workbook getting every tab with
  that value's rows. `valign` sets where text sits up and down a cell.
- **write_pdf draws invoices and statements.** A logo (or a name in its place) and letterhead
  fields at the top, then tables and paragraphs from ports; one PDF per value with
  `file_name_from`. Numbers are written as each `formats` rule states, a total row can be bold,
  filled and boxed, and the same rows always give the same file. reportlab is now a dependency.
- **package_files puts a run's deliverables into one folder, checked.** Each file is copied to
  its place in the bundle, with a README.txt and, if asked, a zip. Every file is checked before any
  is copied: there, not damaged, named with the text it must hold, no two on one name. A bundle
  already there is never replaced (`on_existing: new_version` makes `_v2`), and
  `permissions: owner_only` keeps it to its owner on Linux and macOS.
- **Writers say what they wrote.** write_excel and write_csv hand on `written`, one row per file
  with its path and `written` or `skipped`, so package_files or assert_rows can run after them.
  write_excel's `skip_file_when_empty: <port>` writes no workbook when that port has no rows.
- **write_excel writes formulas that show how a figure is reached.** `formulas` on a table puts
  a spreadsheet formula in a column's cells: `value: "round([gross] * [rate], 2)"` becomes
  `=ROUND(B5*C5,2)`; `total: sum` totals the rows above; `sum_from` adds up matching rows of
  another table (SUMIFS). The flow still works out every figure: each formula is checked against
  it, and a formula giving another figure stops the run. The figure is saved in the cell too, so
  read_excel sees it. For journals and summaries: `refs` names one cell of another table (a rate
  in a parameters table, another tab's total, or a row of the same column); `row_total` sums
  across a row; `terms` builds each journal line from a port of SUMIFS terms with rates;
  `across` fills a table of period columns by matching each column's heading. A rule may fill
  several `columns` or a `column_type`, and a `formats` rule may hold only where a `when` column
  is true.
- **write_excel places tables where a layout needs them.** `at` puts a table at a cell; `blocks`
  adds more tables to a tab, each from its own port, at a cell or a few rows under the one before,
  with settings of its own; `cells` writes a fixed label; `header_band` merges a band, such as a
  year, over its columns in a row above the headings. Two things on the same cells are refused.
- **`omit_when_empty` leaves a tab out when its port has no rows.** It is off by default: an empty
  port still stops the run, or writes headings with `allow_empty`. A template tab of that name is
  removed rather than kept with old figures.

### Changed

- **write_excel writes the same bytes for the same rows.** The moment of saving is no longer
  recorded in the file, so a rerun on unchanged data gives an identical workbook, and a changed
  file always means changed content. A new workbook no longer records when it was created; one
  built from a template keeps the template's date.

## [0.13.0] - 2026-11-30

`join` can pair every row with every row, with `how: cross`. Existing pipelines run as before.

### Added

- **`join` with `how: cross` pairs every left row with every right row**, with no key, as SQL's
  CROSS JOIN and Alteryx's Append Fields do. Use it for a grid of every customer with every month,
  or to put a one-row table of this run's settings on every row. `max_right_rows` is required: a
  right side with more rows stops the run, so a table expected to hold one row cannot quietly double
  every figure. An empty side stops the run unless `allow_empty: true`. Before, this took a constant
  column on both sides joined as a key, which the manual now forbids. The cookbook's cross tab with
  zeros uses it.

## [0.12.0] - 2026-11-30

A new tool, `list_to_rows`, makes a table from a list typed for one run. Every tool has its own
icon, and the manual says how to plan, build and review a pipeline. Existing pipelines run as before.

### Added

- **`list_to_rows` makes a table from a list a person types for one run.** `text:
  "${rules.names}"` with `A;B` gives two rows; a list rule goes in `values`. It needs no input.
  Spaces around each item are removed and empty items left out, both by default. Nothing typed gives
  zero rows with the column still there, so a join against it finds nothing and the run completes.
  It replaces splitting the text on another table's rows, which showed one name as many rows.
  docs/cookbook.md, "Turn a typed list into a table", shows both.
- **The manual says how to plan and review a pipeline.** New sections 1b and 1c: confirm the
  deliverable, give every table a grain and a key, plan each join by its key and shape, never join
  on a made-up key, treat a workaround as a stop sign, account for every output. Section 4b now
  gives an order for writing a `why`, and section 7 the review gates from plan to walkthrough.

### Changed

- **Every tool has an icon of its own** on the drawing and in the catalog. Before, tools of one kind
  mostly shared one, so the ten preparation tools looked nearly alike.
- **A chain no longer stops at a reading step that names no file or table**, such as
  `list_to_rows`. Before, it said it could not tell what that step read.

## [0.11.3] - 2026-11-30

The data pane scrolls as one. Nothing a pipeline does changes. 0.11.2 was tagged but never published to
PyPI, so this is the first version there with its changes as well: dragging the drawing, and a
table's column names staying in view.

### Changed

- **The data pane scrolls as one.** It has one scroll bar on the right and one at the bottom; a
  table no longer has a scroll box of its own inside it. The column names and filter boxes stay at
  the top of the pane while the rows scroll, previous, next and download stay at its bottom, and the
  pane can be dragged with the mouse like the drawing. A filter box still takes typing, and a click
  still opens a port.

## [0.11.2] - 2026-11-30

Two things that make the viewer easier to move around in. Nothing a pipeline does changes.

### Added

- **Drag the drawing to move around it.** On a pipeline's page and a chain's page, press and drag
  anywhere on the drawing and it follows the mouse, as a map does. A click still opens a step; a drag
  never does. The scrollbars, the arrow keys and the zoom controls work as before.
- **A step's column names stay in view.** In the data pane, a port's rows scroll inside their own
  box, and the column names and the filter boxes stay pinned at its top while you scroll down.

## [0.11.1] - 2026-11-30

The library is on PyPI, and every example uses everyday names. Nothing a pipeline does changes.

### Added

- **The library is on PyPI.** Install it with `uv add dantron-etl-tools==0.11.1`, or
  `pip install dantron-etl-tools`. Installing from GitHub still works. README.md's links and picture
  are full addresses, so they work on PyPI's page too.

### Changed

- **The demo project is now a lending library's weekly report**, in `examples/library/`. It has the
  same parts as before: four pipelines that count a branch's loans for one
  week and set aside the loans on cards not on the member list, a chain with the week as its
  parameter, and an action whose script checks the week before running the chain and records it
  after. Its script prints paths with forward slashes on every system. [The tour](docs/tour.md) and
  its pictures are taken from it.

- **Examples use everyday names.** The chain and action examples in the docs follow the same weekly
  library report, and the examples in the help of `read_excel`, `write_csv` and `write_excel` write
  one file per region and read sales files. Only example text changed: no setting, port or result
  did.

## [0.11.0] - 2026-11-30

People who do not use a terminal can now start a project's real runs from the viewer. Nothing an
existing pipeline or chain does changes, and no figure moves.

### Added

- **Actions: a project's own scripts, started from the viewer.** List a script under `actions:` in
  `etl-project.yaml`, with the fields it takes. The viewer shows it as a form with **Preview** and
  **Run**, and shows what the script prints as it runs, with its exit code. Run opens only after a
  preview with the same values ended well, and asks for the action's name to be typed. The script
  stays the one way the run is done, so every check it makes still applies. The command is a list of
  words, never a shell line, and each value is passed as a word of its own; a value starting with `-`
  is refused. A run keeps going if the viewer is stopped. See [Actions](docs/actions.md).

- **A chain can be run from its page in the viewer**, with a form for its parameters, filled in with
  the defaults. **Check** shows the plan and everything it will write; **Real run** asks for the
  chain's name. It is the same run as `dantron-etl run <chain> --write`: the same records, the same
  `max_parallel`, the same stop on a failure. A chain that an action names offers no real run of its
  own: the action's page is where it starts.

- **`dantron-etl init` adds the viewer to a repo that already exists.** It writes `etl-project.yaml`,
  the "Open ETL viewer" launchers and the VS Code task when they are missing, adds a `viewer` target
  to the Makefile, and makes sure saved runs are ignored by git. It never overwrites a file, and says
  what it left alone. `dantron-etl new` now writes a Makefile too, so `make viewer` opens the viewer.

- **A demo project and a tour of the viewer.** A complete project to try: four pipelines, a chain,
  and an action whose script checks its input before running the chain and records the run after.
  [The tour](docs/tour.md) shows each page of the viewer with screenshots taken from it. 0.11.1
  replaced this demo with the lending library one.

### Changed

- **A pipeline or chain can no longer be called `actions`**, because the viewer uses `/actions/` for
  action pages. A file with that name is skipped and listed as a problem; rename it.

## [0.10.0] - 2026-11-29

Six smaller requests from a client: list parameters, reading files by pattern, finding a header row,
writing one file per value, `today()`, and a recipe for splitting a cell. Nothing an existing pipeline
does changes, and no figure moves, except that a chain parameter's number is now read in base 10.

### Added

- **`read_excel` can find the header row by what it holds.** `header_row_containing: [Store Name,
  Sales Total]` makes the header the first row holding every heading listed, in any column. It
  is for a client file whose title block is a different height each time, where `skip_rows` would
  read the wrong row. A sheet with no such row is refused, and a near miss in capitals or spaces is
  named.

- **A list parameter takes several values in one run, written `A;B`.** `--set regions="A;B"` gives
  a chain parameter whose default is a list the two values, used in a pipeline as
  `[region] in ${rules.regions}`. `[A, B]` still works. Each value is read as the kind the
  default's values are.

- **`read_csv` and `read_excel` can read every file a pattern matches.** `paths_matching:
  inbox/bank_*.csv`, in place of `path`, reads each matching file with the same settings and stacks
  the rows, with `file_column` saying which file each row came from. Files are read in name order. A
  pattern matching no file is refused, so is a file whose columns differ (naming it), and so is a
  spreadsheet's lock file (`~$name.xlsx`) left beside an open workbook. The saved run records each
  file's name, rows and SHA-256 hash, on the step's page and in `run.json`. A chain treats the
  pattern as every file it could match when it checks the order.

- **`write_excel` and `write_csv` can write one file per value of a column.** `file_name_from:
  file_name` with `path: output/regions/*.xlsx` writes one workbook per value, the value taking the
  place of the `*`; the column is not written into the files. `write_excel` writes the one tab its
  sheet entry names, from the template if there is one. Before any file is written, every value is
  checked as a safe file name (no `/`, `..`, blank, or names that differ only in capitals), every
  workbook against the 1,048,575 rows a tab holds, and the folder for files this run would leave
  behind: those stop the run unless `clear_matching_files: true` removes every matching file first.
  Names are compared ignoring capitals, as Windows and macOS do. A folder or link where a file would
  go, a lock file left by an open workbook, and another step in the pipeline writing a file the
  pattern fits are refused.

- **`today()` gives the run's date.** `[due_on] < today()`. The date is read once when a run starts,
  in the time zone `etl-project.yaml` states (`time_zone: America/New_York`), saved with the run and
  shown on its page. `dantron-etl run ... --as-of 2026-11-30` gives a date instead, to repeat a past
  run. A chain reads one date for all its pipelines. When the rules also hold `as_of`, the two must be
  equal or the run is refused. A cached frame from a step calling `today()` carries the date, so a
  resumed run on another date is refused. In Python, `load_pipeline(..., as_of=...)` gives the date,
  and a flow calling `today()` without one is refused before any step runs.

### Documentation

- **A cookbook recipe splits a cell holding several values into rows**, such as `A; B;C` into three
  rows, with `regex_extract_groups` and `all_matches`. No new tool was needed.

### Fixed

- **A chain parameter's number is read in base 10.** `--set id=0100` was read as YAML reads it, the
  octal 64; `1:30` became 90 and `0x10` 16. Now `0100` is 100 and the other two are refused. A list
  written `[0100, 0200]` is read the same way, value by value.

### Changed

- **A list rule may be empty.** `--set regions=`, or `regions: []` in a rules file, used to be
  refused. It is now written `in ()`, which keeps no row, while `not in ()` keeps every row with a
  value. A week with no regions to add is a normal week. `read_table`'s `where` accepts it too.

## [0.9.0] - 2026-11-29

`read_table` can read only the rows for keys an earlier step holds, for a table with no date to cut
a window by. Nothing an existing pipeline does changes, and no figure moves.

### Added

- **`read_table` can read only the rows for keys an earlier step holds.** `where_in: {column, key}`
  with the step's `keys` input wired to the earlier step reads only the rows whose `column` holds one
  of the values in `key`. It is for a table with no date to cut a window by: 300,000 keys read 300,000
  rows' worth, not the table. Keys pair as `join` pairs them: a blank key matches nothing and each row
  arrives once. It works together with `where`. Both columns must hold the same kind of value (whole
  numbers, text, exact decimals or dates); a float key, or text keys against a number column, is
  refused before a row is read. All the keys go to the database in one statement, and every row that
  arrives is checked against them again.

## [0.8.0] - 2026-11-29

`read_table` can read part of a table: the columns a flow needs, and the rows a condition keeps.
Nothing an existing pipeline does changes, and no figure moves.

### Added

- **`read_table` can read part of a table.** `columns` names the columns to read, in the order they
  should arrive. `where` is a condition the database answers before it sends anything, such as
  `[posted_on] >= ${rules.window_start} and [status] in ('paid', 'settled')`. A weekly or monthly
  job then reads its window instead of the whole table. The condition is written in the expression
  language, never as SQL, and each value in it is sent to the database apart from the SQL text.
  Only comparisons, `in`, `is null` and a true/false column are taken, joined with `and`, `or` and
  `not`. Anything else, and a column the database compares differently from this library (such as
  `char(n)` or a timestamp with a time zone), is refused before a row is read; put a `filter` after
  the read for those. After the read every row is tested again, and a row the condition does not
  keep stops the step. Existing pipelines are unchanged: both settings are optional.

## [0.7.1] - 2026-11-28

### Fixed

- **The viewer and chains load on Python 3.11 again.** Since 0.6.0, importing them on Python 3.11
  stopped with "mutable default ... for field chains is not allowed". Python 3.12 and later were not
  affected.

## [0.7.0] - 2026-11-28

The viewer has a new look: light, mostly black and white, with colour kept for meaning. A port's rows
can now be downloaded as a CSV file. Nothing a pipeline does changes, and no figure moves.

### Added

- **Download a port's rows as a CSV file.** In the viewer, the download button under a port's rows
  saves every row of that port, not only the hundred on screen. If you have typed in the column
  filters, chosen a status level or picked one entity to follow, it saves just the rows those leave,
  the same ones the page shows. A run saved with `save_rows: false` has no rows to download, and says so.

### Changed

- **The viewer has a new look.** It is light and mostly black and white, and colour means something.
  Each kind of tool has its own colour and icon, on a small chip in its box. Lines carrying rows on
  are charcoal. Rows set aside are coral: a port nothing reads now ends in a box saying how many rows
  stop there. Lines into or out of a step that did not run are gray and dashed. Steps are numbered in
  the order of the pipeline file. On a pipeline's page the flow takes the full width, with the chosen
  step's settings and its rows side by side underneath. A step's settings name the step that feeds it
  as a link. The home page, the catalog and the chain pages use the same colours. Pages follow the
  system's light or dark setting, and a sun/moon button in the top bar switches between them and
  remembers the choice in that browser. Pipelines and their figures are untouched.

## [0.6.0] - 2026-11-27

Chains run several pipelines in order. A chain is a short file in `chains/` naming the pipelines and
what each runs after; the order is checked against the files and tables they pass on before anything
runs. It runs from the command line, shows as a graph in the viewer, and runs under Prefect with the
recipe in [docs/chains.md](docs/chains.md). Nothing an existing pipeline does changes.

### Added

- **Chains run several pipelines in order.** A chain is a YAML file in `chains/` that names the
  pipelines and what each runs after. Before anything runs, the order is checked against the files
  and tables the pipelines read and write: a pipeline that reads what another writes without running
  after it is refused by name, as are two pipelines writing the same file. Parameters such as the
  period are set once for the whole chain and replace each pipeline's own value for that run.
  `dantron-etl run <chain>` prints the plan; `--write` runs it, side by side where the order allows,
  at most `max_parallel` (default 2) at a time, each pipeline in a process of its own. A failure
  stops only the pipelines that wait for it. `dantron-etl chain suggest` writes a first chain file
  from existing pipelines. The viewer draws each chain as a graph and shows how each pipeline did.
  The docs show how to run a chain under Prefect. See [docs/chains.md](docs/chains.md).
- `etl-project.yaml` takes `chain_folders`, by default `[chains]`.

## [0.5.0] - 2026-11-26

Three new tools. `match_one_to_many` matches each whole, such as a deposit, to the one set of parts
whose amounts add up to it, and sets aside anything ambiguous for a person. `running_total` and
`multi_row_formula` work like Alteryx's Running Total and Multi-Row Formula. The cookbook shows how
to match within a date window with `join` and `filter`. Nothing a pipeline already produces changes.

### Added

- **`running_total` adds running sums of number columns**, like Alteryx's Running Total: each row
  gets the total so far, in the order the rows arrive, starting again for each `group_by` group. A
  null adds nothing. Whole numbers give `Int64` totals, floats `Float64`, and an exact `Decimal`
  column exact totals at its places. A running value that does not fit stops the step, naming the
  group and the column. Put a `sort` in front for a meaningful order.
- **`match_one_to_many`** pairs each whole with the one set of its candidate parts whose amounts add
  up to it, such as a deposit with the payments it holds. A whole with no such set, more than one,
  or a part another whole also needs is set aside with a reason, never guessed. Amounts are whole
  numbers or `Decimal`, compared exactly, within an optional `tolerance`.
- **`multi_row_formula`**, Alteryx's Multi-Row Formula: set one column with an expression that can
  read other rows. `[Row-1:amount]` is `amount` one row up and `[Row+1:amount]` one row down, in
  arrival order, within each group of `group_by`; a row that is not there reads as null. An
  earlier row of the column being written reads what the step already wrote, so
  `coalesce([amount], [Row-1:amount])` fills blanks down and `coalesce([Row-1:balance], 0) +
  [amount]` keeps a running balance. Every other tool still refuses `[Row-1:amount]` as a column
  the input does not have.

## [0.4.2] - 2026-11-26

### Changed

- **The library's home is public**, at https://github.com/dantron-oss/dantron-etl-tools. The install
  lines, the package's links and the changelog's comparisons point there. A project that installs
  from the old address changes its dependency to the new one; the code and every version tag are
  the same.

## [0.4.1] - 2026-11-26

### Fixed

- **`write_table` writes its rows to Postgres again.** In 0.4.0 it read the table's column
  declarations on the writing connection before its own transaction began. psycopg opened a
  transaction for that read, the write became a savepoint inside it, and closing the connection
  discarded every row without an error. Reading the declarations now ends the transaction it began.
  `publish_tables` read them inside its own transaction and was not affected. SQLite was not
  affected. Use 0.4.1 rather than 0.4.0 wherever a pipeline writes a table to Postgres.

## [0.4.0] - 2026-11-26

This release makes exact decimals a proper type. A pipeline names one as `type: Decimal` with
`places: 2`, and arithmetic on it is exact: only `round` rounds, and a division gives 16 places.
A pipeline with no exact column gives the same results as before. Two things may now stop a step
that ran before: an exact column meeting a `Float64` column, and a write of a number that a
database's `numeric(p,s)` column would have rounded. Each is listed under Changed with what to do.

### Added

- **`Decimal` is a type name**, for exact decimals, with `places` (0 to 38) stated beside it. It is
  listed in `COLUMN_TYPES`.
- **`cast_columns` converts to `Decimal`**, written `{column: price, type: Decimal, places: 2}`. Text
  written as plain digits, whole numbers, exact columns of other places and `Float64` convert
  exactly; a float is read to 15 significant digits first. A value that does not fit the places
  without rounding (`1.005` at 2 places) stops the step, saying to round first, or with
  `on_invalid: set_null` is emptied, counted and marked.
- **`read_csv` reads `Decimal` columns**, named in `column_types` with `places`. Each value must be
  written as plain digits that fit the places, or the run stops naming it; a blank field is null.
  A column is never worked out as `Decimal` by itself.
- **`unpivot` takes `values_type: Decimal`** with `values_places`, converting every turned column
  exactly by `cast_columns`' rule. Without `values_type`, exact columns of different places, which
  were refused, are stacked at the larger places. An exact column beside a `Float64` one is refused,
  naming the float column.
- **`mean` and `median` of an exact `Decimal` column**, which were refused, are exact in `group_by`
  and `cross_tab`: the total divided by the count, or the middle value (the two middle values divided
  by 2), at 16 places or the column's own if more, the last rounded half away from zero. One that
  needs more than 38 digits stops the step. `std` and `quantile` still refuse an exact column, now
  saying why.
- **`join` pairs exact keys by value**: a `Decimal` key with a `Decimal` key of other places (1.50
  with 1.5000), and with a whole-number key (5.00 with 5). Both used to be refused, so no join that
  ran before gives a different answer. A `Decimal` key beside a `Float64` key is still refused, now
  naming the float column to convert. `make_groups` links two `Decimal` columns of different places
  by value too, at the larger places.
- **`write_excel` writes a `Decimal` column** when every value has at most 15 significant digits,
  the most a cell keeps; it used to refuse every `Decimal` column. A value with more refuses the
  column, naming the rows. A `formats`, `widths` or `wrap` rule for `type: Decimal` reaches every
  `Decimal` column, whatever its places.
- **The viewer shows an exact column's type in words**: `Decimal, 6 places` where it showed
  `Decimal(precision=38, scale=6)`, in each column heading and in a saved run's `ports.json`. Cells
  show the digits as held, including a tiny figure such as `0.0000001000`, which a drawn slice used
  to show as `1.000E-7`.
- **`union` stacks `Decimal` columns of different places** at the larger places (0.07 over 0.0725
  gives 0.0700 and 0.0725), where it used to refuse them. A `Decimal` column over a `Float64` or
  whole-number column is still refused; that refusal, and every other type refusal in `union`, now
  says to use `cast_columns` on one side.
- **`read_table` reads a Postgres `numeric` as an exact `Decimal` it controls.** A value a `Decimal`
  cannot hold (more than 38 digits, or `NaN`) stops the step naming the column, instead of an engine
  error. A `numeric` with no places stated still arrives at the places of its data; the notes now say
  so and recommend declaring them.
- **`/` divides exact decimals**, where it was refused. The answer has 16 places, or more if either
  side has more, and the last place is rounded half away from zero: 100.00 / 7.00 is
  14.2857142857142857, and 2 / 3 is 0.6666666666666667. Each side may have at most 22 whole digits
  at 16 places; a larger one stops the step by name. A zero divisor stops the step, as before, and
  a null gives null.

### Changed

- **`cast_columns` from an exact decimal to `Float64` lands on the nearest double.** It now goes
  through the value's digits. The figure changes only where the value's digits, counting every
  place the column holds, make a whole number larger than 2^53, or the column holds more than 22
  places: there the old conversion could miss by one step (457,200,000,000,000,000,000,000.00 gave
  4.5720000000000004e+23, and gives 4.572e+23 now). Any 2-place price under 90 trillion converts
  exactly as before. Nothing to do.
- **`unpivot` of exact columns gives 38 digits in all.** Turned exact columns that all held, say,
  `Decimal(18, 2)` came out as `Decimal(18, 2)`; they come out as `Decimal(38, 2)` now, with the same
  values. Nothing to do, unless a later step compared the type by its digits.
- **`group_by` and `cross_tab` give an exact total 38 digits in all.** A `sum`, `min`, `max`,
  `first` or `last` of a `Decimal(18, 2)` column gave `Decimal(18, 2)` (and on polars 1.38 a sum
  past 16 digits before the point came out wrong); it gives `Decimal(38, 2)` now, with the right
  value. Nothing to do.
- **An exact total past 38 digits stops the step.** A `sum` in `group_by`, or a `cross_tab` cell,
  of an exact column whose total needs more than 38 digits gave a wrong number without a word (and
  on polars 1.38 could crash the run later); it now stops, naming the group and the column. Convert
  the column to `Float64` for figures that large, or round it to fewer places first.
- **`read_table` types a Postgres `numeric(p,s)` from its declaration.** An empty table's column used
  to arrive as `Null`; it now arrives as `Decimal` with s places, as a full table's does. A column a
  driver handed over with fewer than 38 digits in all (`numeric(12,2)` through ADBC) now arrives with
  38, keeping its places. The figures are the same. If a later step compared that column's type
  with a `Null` one, look at it again.
- **`write_table` and `publish_tables` refuse a number a `numeric(p,s)` column would round.** Before,
  a `Float64` value with more places than the column holds (10.255 into `numeric(12,2)`) was rounded
  by Postgres without a word, and stored as it was by SQLite; a not-a-number went into Postgres as
  `NaN`; a whole number with too many digits was refused by Postgres in its own words and stored by
  SQLite. Now each stops the step before anything is written, naming the column, the declaration and
  the rows. A `Float64` that fits is written as its reading to 15 significant digits, which is what
  Postgres stored anyway for any figure of 15 digits or fewer. What to do: round the column in a
  formula step to the table's places (`round([amount], 2)`), or widen the table's column. Writes of
  `Float64` to `double precision`, `real` or `float` columns, and to a `numeric` with no places
  stated, are unchanged.
- **A `Decimal` column is refused by a `double precision`, `real` or `float` column**, where it used
  to be written as its nearest binary value. Convert it with `cast_columns` to `Float64` first. A
  `Decimal` column that fits now goes into a `numeric(p,s)` column on SQLite too, sent as its digits;
  before, SQLite refused it with a driver error.
- **Adding or subtracting a typed number to an exact column stays exact.** `[amount] + 0.0725`,
  where `amount` is a `Decimal` column, gave a `Float64`, so the figure was a nearby double and the
  column was no longer exact. It now gives an exact decimal with the larger places, 812.4725, as two
  exact columns and an exact column beside a whole number already did. A sum too large for 38
  digits stops the step and names the rows, where the engine stopped with its own error, and a
  column whose places differ no longer turns such a sum into a blank. If a step relied on the float, convert the column with
  `cast_columns` to `Float64` first.
- **Multiplying exact values no longer rounds.** `[price] * [rate]` on two `Decimal` columns gave the
  larger of the two places, rounded half to even: 0.07 × 0.07 was 0.00, and 812.40 × 0.07 was
  56.87. It now gives the two places added, with nothing rounded: 0.0049 and 56.8680. A typed
  number counts its written places, so `[price] * 0.0725` is exact too, where it gave a `Float64`.
  A product whose places would pass 38 is refused when the step starts, and one too large for 38
  digits stops the step and names the rows. Where a step needs the old figure, write
  `round([price] * [rate], 2)`.
- **An exact column meeting a float column stops the step.** `[amount] * [ratio]`, `[amount] =
  [ratio]`, `coalesce([amount], [ratio])`, `least`, `greatest` and `nullif`, with `amount` a
  `Decimal` column and `ratio` a `Float64` one, gave a float or compared as floats, without a word.
  They now stop when the step starts, naming the float. Convert one side first with `cast_columns`.
  A typed number or a whole number beside an exact column is exact instead: `coalesce([amount], 0.0)`
  gives 0.00, where it gave a `Float64`. `mod` on a `Decimal`, which was refused, is now exact.
- **Exact values compare by value, whatever their places.** `[amount] in (0.3, 812.4)` on a
  `Decimal` column matched as floats; it now matches 0.30 and 812.40 exactly, and never rounds
  (0.12 is not in `(0.125)`). A value with many whole digits compared with one with many places,
  such as a 30-digit count against a price with 10 places, gave a blank; it now gives the answer.
- **`round(x, n)` on an exact value gives exactly `n` places.** `round([price], 2)` on a `Decimal`
  column with 3 places kept the 3 places (1.005 became 1.010); it now gives a `Decimal` with 2 places
  (1.01), as PostgreSQL's `round` does, and pads with zeros when the value has fewer. `round` of an
  exact product gave a `Float64`; it is now exact. `floor`, `ceil` and `round` on a value at the very
  top of what its column holds, which gave a number too large for the column without a word, now
  stop the step and name the rows. Figures are unchanged; only the places written after them move.
- **A calculation made only of typed numbers is exact beside an exact column.** `[amount] = 0.1 + 0.2`
  compared as floats, so 0.30 was not equal to it; it is now. `[amount] * (1 + 0.0725)` gave a
  `Float64`; it now gives an exact decimal, 871.299000 for 812.40. Beside a float column, or on its
  own, such a calculation is the float it always was.
- **`case_when` keeps an exact ladder exact.** A ladder with one `Decimal` branch and one `Float64`
  branch gave a `Float64` column; it is now refused when the step starts, naming the float branch.
  A typed number beside an exact branch, such as `then: "0.0"`, gave a `Float64`; it is now exact.
  Branches of different places gave the engine's own type, which held only 18 digits; every branch
  is now written with the largest places among them, in 38 digits. Convert a float branch with
  `cast_columns` first.

## [0.3.0] - 2026-11-20

This release adds to the library and changes no result a pipeline gives today. It reads Excel's
older format, says which database a real run will write to, keeps saved runs private, and adds
date, number and text functions and more aggregates. Pipeline files written for 0.2 need no change.

### Added

- **`read_excel` reads `.xls`**, Excel's older format, as well as `.xlsx`. The same cells give the
  same rows, types and refusals in both, whichever day an `.xls` counts its dates from. A file named
  `.xls` that holds a web page or delimited text is refused, saying so. The viewer's **Show file**
  previews an `.xls` as a workbook.
- **The confirmation before a real run names the database.** For each table it lists the host, the
  port when one is stated, and the database name the connection points at now, in the viewer and in
  `dantron-etl run --write`. It never shows the user or the password. If the connection points at
  another database by the time you confirm, the run is refused.
- **`save_rows`** in `etl-project.yaml`, at the top or under one pipeline. With `save_rows: false` a
  run keeps its steps, timings, row counts, columns and types, and what it wrote, but no row of data.
  The viewer still shows the flow, the settings, the counts and the columns, and says where rows
  would be that they are not saved. A failed step's message is kept without the example rows it
  lists.
- **Date functions** `month`, `day`, `quarter` and `day_of_week` (Monday is 1), `add_days`,
  `month_start`, and `parse_date`, which reads text as a date in a stated format and stops the step
  on text that does not match, instead of leaving the date blank.
- **Number functions** `floor`, `ceil`, `sign`, `mod`, `least`, `greatest` and `nullif`. `mod`
  keeps the sign of the first number, as SQL does, and `mod` by zero stops the step, as `/` by zero
  does.
- **Text functions** `left`, `right`, `substr`, `split_part`, `pad_left` and `pad_right`. They count
  characters, not bytes. `pad_left` and `pad_right` never cut a longer value. `substr`'s length may
  be left out, the first argument in the language that may be.
- **Aggregates** for `group_by` and `cross_tab`: `mean`, `median`, `std` (the sample standard
  deviation), `quantile` with a `fraction` from 0 to 1, `last`, `last_non_null`, `any_true` and
  `all_true`. They skip nulls, and a group with no value gives null. The statistics refuse an exact
  `Decimal` column; cast it to `Float64` first.

### Security

- **Saved runs are readable by their owner only** on Linux and macOS. Each folder a run makes is
  `0700` and each file in it `0600`, whatever the umask. Folders you made, older runs and the files
  your output steps write are left as they are. On Windows, and on a drive that refuses the change,
  the run is saved without it.

### Changed

- The package's **Documentation** and **Changelog** links, and the README's Postgres install line,
  point at `main`, the latest release, instead of the working branch.
- **For tool authors: `refuse_division_by_zero` is now `refuse_rows_without_an_answer`**, in
  `dantron_etl.authoring`, since it stops a step on any row an expression has no answer for. There
  is no alias; a tool of your own that called the old name must call the new one. Pipeline files
  are not affected.

### Fixed

- **`add_months` stops the step on a count that takes a date past what the engine can hold**, and
  names the count and the rows, instead of crashing the engine. Dates run from the year -262143 to
  262142; a timestamp kept to the nanosecond runs from 1677 to 2262, and moved past that it used to
  give a wrong date without a word. A count written in the file that no date from the year 1 to
  9999 can take (beyond 3,145,703 forward or 3,265,715 back) is refused when the file loads. Every
  other count gives the date it gave before.
- **`add_days` stops the step on a timestamp kept to the nanosecond moved past 1677 to 2262**,
  where it gave a wrong date without a word, and refuses a count written in the file beyond 106,751
  days when the file loads.
- **`mod` of the most negative whole number** (-9223372036854775808, or a 32-bit column's
  -2147483648) now gives the right remainder, with the sign of the first number: `mod` of it by 3 is
  -2, where it gave -1.
- **A null with no type gives a null answer** in `year`, `month`, `day`, `quarter`, `day_of_week`,
  `add_months`, `add_days` and `abs`, instead of an engine error. That is the literal `null`, or a
  column whose every value is missing and which was read with no type. `year` and the other parts
  of a date give a null whole number (Int32); `abs`, `add_months` and `add_days` give a null with no
  type, as `round` already did, since their answer takes the type of what went in.

## [0.2.0] - 2026-11-20

This release makes the library easier to start with and to read. It adds a command and a viewer
you can open from any project, renames the tools and settings whose names said less than they
meant, and changes a few results that were quietly wrong. Pipeline files written for 0.1 are
refused until they are migrated; one command does it. See [docs/upgrading.md](docs/upgrading.md).

### Added

- The library is released under the Apache License 2.0 (`LICENSE`, `NOTICE`).
- **The `dantron-etl` command.** `new` makes a project with a working example. `view` opens the
  viewer in your browser. `run` runs a preview, or a real run with `--write`. `check` checks a file
  without running it. `tools`, `help <tool>` and `functions` describe the library in the terminal.
  `catalog` writes the tool catalog. `migrate` rewrites old pipeline files.
- **The viewer is part of the package.** It lists a project's pipelines with their last run, runs a
  preview from the page, and asks you to confirm before a real run, listing every file and table it
  will write. It listens on this computer only. A failed run is kept beside the last good one.
- **A project file**, `etl-project.yaml`, saying where pipelines and runs live, and each pipeline's
  rules and the column the viewer follows. It is optional.
- **Launchers** to double-click on Windows and macOS, and a VS Code task, in every new project.
- **Expression functions** `months_between`, `days_between`, `make_date` and `month_end`, so a
  pipeline no longer turns dates into numbers to subtract them.
- **`first_non_null`**, an aggregate giving the first value that is there.
- **`allow_empty`** on `write_csv` and `write_excel`, and **`when_incoming_is_null`** on a
  `publish_tables` merge.
- **`base_dir`** on `run_pipeline`, so relative paths can be read from a folder you name.
- **Everything needed to load and run a pipeline is importable from `dantron_etl`** itself.
- **Documentation for people** under `docs/`: a first-pipeline walk-through, concepts, the pipeline
  file, expressions, a page per tool, a cookbook, checking your figures, the command and upgrading.
- `py.typed`, so type checkers read the library's annotations.
- **Show file, in the viewer.** Each setting that names a file (`path` on the read and write tools,
  `template` on `write_excel`) has a **Show file** button. It shows the full path the run uses,
  whether the file is there, its size and when it last changed, and offers **Preview** (the first
  rows of a CSV or a sheet of a workbook) and, where the viewer can reach a file manager, **Open
  location** (Explorer, Finder, Explorer from WSL, or a Linux desktop's file manager). The real-run
  confirmation shows the same for each file it is about to write. A tool whose setting is marked as
  a file path gets this without any change to the viewer.

### Changed

- **Renamed tools, settings, ports, values and one function** so their names say what they do: for
  example `join`'s `matched` port is now `joined`, `write_workbook` is now `write_excel`,
  `connected_components` is now `make_groups`, a pipeline's `groups` are now `containers`, and
  `strip()` is now `trim()`. The full list is in [docs/upgrading.md](docs/upgrading.md). An old
  name is refused with the new one, and `dantron-etl migrate --write` rewrites the files.
- **`round` rounds a half away from zero**, as a spreadsheet does, on the number as written:
  `round(1.005, 2)` is `1.01`. `format_number` agrees with it.
- **Dividing by zero stops the step** and names the rows, instead of giving infinity.
- **`count_distinct` (was `n_unique`) skips blanks**, as SQL's `COUNT(DISTINCT)` does.
- **A decimal cast to a whole number stops** unless every value is already whole, instead of
  cutting off the fraction.
- **A timestamp with a time zone needs `in_zone`** to become a date, in `cast_columns`, `date_diff`
  and `expand_date_range`.
- **`write_csv` and `write_excel` stop on an empty result** unless the step allows it.
- **`write_excel` refuses not-a-number and infinity** instead of writing a blank cell, and builds
  each workbook from its template or from nothing, never from the file already at its path.
- **A pipeline file with a key the loader does not know is refused**, with the nearest name.
- **Many more mistakes are refused when the file loads**, before any data is read: a CSV writer's
  missing folder, join keys whose types cannot be compared, expressions that can never be true.
- `date_diff`'s `counting` is now required, and time units are spelled in the singular.
- The test suite runs in about a minute and a half instead of four.
- The version is written in one place, and `dantron-etl --version` prints it.
- **Python 3.11 and 3.12 are supported**, not only 3.13. CI runs the tests on all three.
- An engine error inside a refusal no longer carries the engine's own note about its internal
  expression, which newer polars versions add.

### Removed

- The unused SQL output of the expression compiler. Expressions compile to polars only.
- The old single-sheet `write_excel` (the one with a `sheet` setting). Use `write_excel` with one
  entry under `sheets`.
- The old module paths `dantron_etl.pipeline` and `dantron_etl.tool`, and the viewer scripts that
  lived outside the package.

### Security

- The viewer listens on `127.0.0.1` by default, refuses requests addressed to any other host, and
  serves only the files a run refers to.
- The source package lists what goes into it, so a local `.env`, key or data file cannot ship.

## [0.1.0] - 2026-11-10

The first version: the tools, the pipeline file, the expression language and the run trace.

[Unreleased]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.31.2...HEAD
[0.31.2]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.31.1...v0.31.2
[0.31.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.31.0...v0.31.1
[0.31.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.30.0...v0.31.0
[0.30.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.29.0...v0.30.0
[0.29.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.28.1...v0.29.0
[0.28.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.28.0...v0.28.1
[0.28.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.27.1...v0.28.0
[0.27.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.27.0...v0.27.1
[0.27.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.26.0...v0.27.0
[0.26.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.25.1...v0.26.0
[0.25.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.25.0...v0.25.1
[0.25.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.24.1...v0.25.0
[0.24.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.24.0...v0.24.1
[0.24.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.23.0...v0.24.0
[0.23.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.22.0...v0.23.0
[0.22.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.21.1...v0.22.0
[0.21.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.21.0...v0.21.1
[0.21.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.20.5...v0.21.0
[0.20.5]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.20.4...v0.20.5
[0.20.4]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.20.3...v0.20.4
[0.20.3]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.20.2...v0.20.3
[0.20.2]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.20.1...v0.20.2
[0.20.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.20.0...v0.20.1
[0.20.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.19.4...v0.20.0
[0.19.4]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.19.3...v0.19.4
[0.19.3]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.19.2...v0.19.3
[0.19.2]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.19.1...v0.19.2
[0.19.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.19.0...v0.19.1
[0.19.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.18.4...v0.19.0
[0.18.4]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.18.3...v0.18.4
[0.18.3]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.18.2...v0.18.3
[0.18.2]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.18.1...v0.18.2
[0.18.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.18.0...v0.18.1
[0.18.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.14.2...v0.15.0
[0.14.2]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.14.1...v0.14.2
[0.14.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.14.0...v0.14.1
[0.14.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.11.3...v0.12.0
[0.11.3]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.11.2...v0.11.3
[0.11.2]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.11.1...v0.11.2
[0.11.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.4.2...v0.5.0
[0.4.2]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/dantron-oss/dantron-etl-tools/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/dantron-oss/dantron-etl-tools/releases/tag/v0.1.0

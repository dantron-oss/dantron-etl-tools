# The viewer: design notes

Why the viewer (`dantron-etl view`) works as it does. The code in `src/dantron_etl/viewer/` says what
it does; these notes keep the decisions, the alternatives that lost, and what was measured.

## What the owner asked for

Owner's approval, 2026-11-18: opening the viewer must be "one easy command in their terminal, or
something that they can click", then "select the pipeline from the listing and then view". So:

- `dantron-etl view`, no arguments, from a project folder. It finds the pipelines, starts the server on
  127.0.0.1, opens the browser and prints a clickable address. A second `view` reuses a running viewer
  instead of failing on the port. The server stays in the foreground with a "press ctrl-c to stop" line.
- A home page lists every pipeline: name, steps, when it last ran, whether that run succeeded.
  Opening the viewer never runs anything.
- `dantron-etl new` writes a starter project, a double-click launcher for Windows and macOS, and a VS
  Code task, so there is something to click instead of a command to type.

The viewer is not imported by `import dantron_etl`: a flow that only runs never loads it. The
dependency runs one way: the viewer reads pipelines, and a pipeline never imports the viewer. It
renders and runs; it never transforms data.

## Preview runs and real runs

**The Run button's default is a preview.** A preview runs every step except the writers (tools in the
`output` category: tables and files) and every step fed by one, so nothing leaves the project. The page
says it was a preview and lists the steps held back.

**A real run is a separate, labelled action, never one click.** Before it starts, the page shows exactly
what it will write: each writer step's file or table, and what happens to what is there. The reader
confirms by typing the pipeline's name.

**The confirmation is tied to what was shown.** The server works out a digest (SHA-256) of every write:
step, tool, target, and the writer's whole configuration as compact JSON, so any setting change alters
it, not only the ones put into words. The page sends back the digest it showed. If the pipeline file
changed since, the digests differ and the run is refused with "what this pipeline writes has changed
since it was shown. Look again.", and the new plan is returned. A run is refused before anything runs
or is saved.

**A table write names its database, and the digest covers it.** The words for a table write say which
database the connection's environment variable points at when the list is made: host, port when
stated, and database name (`describe_connection` in `db.py`, used by both the page and the command).
They are part of what the digest covers, so pointing the variable at another database between looking
and confirming refuses the run. A change of password alone leaves the digest as it was: the target is
the same. The user and password are never shown. An address is read the way the Postgres driver reads
it, and if that reading would put any part of the password into the host, port or database name (an
`@` or `/` not written as `%40` or `%2F`, or a password that is also the database name), nothing of
the address is shown and the words say why.

**A run never loses the last good one.** A run is written into a hidden folder first and then renamed
into place. A run that fails or is refused goes into `<name>.failed`, leaving `<name>` (the last good
run) as it was. A later good run deletes the stale failed one. A lock is held while slot folders are
swapped, and a swap interrupted half way is recovered on the next read. A pipeline already running is
refused a second start.

`save_run` lets a project's own script save a run it made, so the viewer lists it like its own.

**A saved run is for its owner only.** The hidden folder a run is written into is made `0700` before
anything goes in, so no other user can open a file in it while it fills; every folder and file in it
is then set to `0700` and `0600` before it is renamed into place, and the runs folder and any folder
above it that the run had to make are `0700` too. `chmod` is used, so the umask cannot loosen it.
Folders that already existed, older runs and the files a pipeline's output steps write are not
touched. A system that refuses the change (Windows keeps only a read-only flag; some mounted drives
refuse) does not fail the run.

**`save_rows: false` keeps the shape of a run, not its rows.** Requested by a second project whose
data must not be copied to disk. The run is the same in memory; what is saved changes. `ports.json`
still lists every port's row count, columns and types, with `file` set to null, and no Parquet or
status file is written; `entities.json` is not written; each panel shows a port's columns and the
reason in place of a grid that would fetch rows; the page has no picker; `run.json` says
`rows_saved: false`, and the server answers a request for rows or entities with the same sentence.
A failure's message is kept, because a run that stopped needs to say why, but the example rows a
`DataError` appends are cut out (`examples_text` is the exact text it appended). A refusal's own
sentence can still name a value; that is the line drawn, and the docs say so. Nothing in the viewer
feeds saved rows back into a run (`cached=` is only ever passed by a caller), so the setting needs
no rule about reuse. **Show file** reads the file a step names, live, and keeps nothing, so it is
unchanged.

## A preview lands in its own run

Owner's approval, 0.28.1: a preview never changes anything outside the viewer. Holding back the
writers was not enough. get_api is a reader, so a preview runs it, and with `land_to` it saved its
answers in the real folder, replacing an earlier landing under `overwrite: true`. A month-end's replay
could then read the preview's answers.

**The preview names a folder; the tool lands there.** `viewer/runs.py` makes a hidden folder beside
the runs, `.<name>.landing-<random>`, and sets it for the run with `preview_lands_in`
(`preview_landing.py`, a context variable like the run's date in `expr/today.py`). The runner says
which step is running (`running_step`). get_api asks `preview_landing_folder()`: in a preview it is
`landed/<step id>` in that hidden folder, so two steps never meet; in a real run it is None and the
step lands in `land_to`. When the run is saved, the `landed` folder moves into the saved run, good or
failed, and `run.json` and the page name each step's copy. The hidden folder is deleted either way, and
a stale one is cleared like a stale save.

**Not a setting.** Nothing is added to the step's configuration, so the fingerprint, the writes
digest and a real run are unchanged. A script that calls `run_pipeline` itself sets no folder and
lands in `land_to`, as before.

**The real folder is checked, never written.** A preview should still say what the real run will
meet. For a `land_to` on this computer, get_api makes the same checks a real landing makes, reading
only: a manifest already there without `overwrite`, another step's manifest or a file of a landed
name someone else put there, a missing folder above it without `make_folders`, a `land_to` that is a
file. A problem becomes a second note, "the real run will be refused: ...", and the preview still
finishes. An `s3://` folder is not checked, since that would be a call to S3; the note says so. The
real run still refuses all of these before it asks the web API anything. The preview folder is new each time,
so it is made whatever `make_folders` says and `overwrite` does not matter. `permissions` still
applies, and the saved run is the owner's alone anyway.

**Rejected:** making get_api an output tool. A reader that is held back gives a preview no rows, and
every step after it would be held back too.

## Live progress

Asked for by a client's project owner, 0.30.0: a six-pipeline chain run from its page took a minute
and showed no sign of how far along it was. The reference point is Alteryx, which outlines the tool
running on the canvas. So the pages now show, while a run goes, which step or pipeline it is on.

**A small file per run, read on each poll.** Every run of a pipeline (`execute` in `viewer/runs.py`:
the viewer's runs, `dantron-etl run`, a chain's pipelines, a scheduler's task) and every chain's run
(`run_chain`) writes one JSON file while it goes, in `<runs folder>/.live/`, named
`pipeline.<name>.<id>.json` or `chain.<name>.<id>.json` (`viewer/live.py`). The runs folder is the
one on this computer: `.dantron/runs` when the runs are kept in storage. The viewer reads the file
each time a page asks for progress. That is how a run started from a terminal, or from a viewer that
was closed and opened again, shows on the page: the server needs no record of its own.

**Rejected: a pipe or a queue from each process.** A chain's pipelines run in processes of their own.
A pipe back to the chain only reaches the chain's process, not a viewer opened later, and adds a
moving part. A file per run needs nothing new and also answers "what is running now?" for a page
opened mid-run.

**What the file holds.** Names and states, step ids and tools, each finished step's rows in (the sum
over its inputs) and rows out (per output port), the time it took, when the run started and ended,
the process id and the computer's name, and at the end where the run was saved (`saved_to`). Never a
row value, a setting, a message or an environment value: a failure's message can list rows, so the
file says only which step failed. A test runs a failing pipeline and searches every version of the
file written during it, as bytes. A pipeline with `save_rows: false` still has its counts: counts are
the shape of a run, which that setting keeps.

**Which step is running.** The runner reports a step when it ends. The file keeps the steps the run
will run, in order (`walk_for`), so the step running now is the first that has not ended. After the
last step, the page says the run is being saved.

**A chain's file points at its pipelines' files.** The chain gives each pipeline the name of its
file when it starts it, and records that name. The chain's own process writes only the chain's
file and each pipeline's process only its own, so no file has two writers. A pipeline is waiting,
running, finished, failed (a refused pipeline did not run: it failed), or skipped because one it runs
after did not finish. A pipeline left out with `--from` or `--until` is "not in this run".

**Written whole, rarely, and never at the run's cost.** Each write goes to a temporary file beside
it, then `os.replace` moves it into place, so a reader never sees half a file. On Windows a reader
holding the file open makes the replace fail for a moment; it is tried again a few times. The file is
written at most every 0.1 s: a state held back is written by a timer once the gap has passed, and
the last state is always written at once. A 300-step pipeline whose steps take a millisecond each
writes it a handful of times. A write that fails is logged once and the run carries on.

**A run whose process has gone.** A file that still says "running" while its process is no longer
running on this computer (`process_alive`, as the chain lock uses) is shown as "stopped without
finishing", and the file is rewritten so. A file from another computer is never judged here. A
file whose run has ended stays an hour, so the page can say how the run ended; the next run of the
same pipeline or chain removes it sooner.

**On the page.** The run bar has a live box: one line ("Running a real run for 1 min 4 s: step 48 of
114: join_orders."), then each step that has ended, with its rows in and out. On a run's page the
step graph outlines the step running now and the finished ones, with their counts under each box;
once a run has failed, the step it stopped at stays marked. On a chain's page each box is coloured by
its pipeline's state and says, while it runs, how long it has run and which step it is on. Pages poll
about once a second; there are no websockets. When the run ends the page loads again, and the live
box says how it ended, with a link to the saved run, or for a run kept in storage the
`dantron-etl view --run` line. The server works out every line, class and count (`pipeline_view`,
`chain_view`), so the tests check them without a browser; the scripts only put them in place.

## A local-only server with a token

The server binds 127.0.0.1 by default (finding G-01) and answers only this machine:

- **Host check.** A request whose `Host` header is not a loopback name (127.0.0.1, localhost, ::1) is
  refused. This stops a web page elsewhere from reaching the viewer through DNS rebinding.
- **Run token.** The server makes a random token (`secrets.token_urlsafe(32)`) when it starts and writes
  it into every page it serves (`<meta name="run-token">`). Starting a run needs that token, compared in
  constant time, so another site cannot start a run by posting to the port.
- **Origin check.** A POST that carries an `Origin` header must come from a loopback name.
- **Names are looked up, never joined onto paths.** A pipeline or run name in a request is looked up in
  what was found on disk, so a crafted name cannot reach a file outside the project. The source route
  serves only files a run references, never dotfiles.
- **Small bodies.** A POST body is capped; a run request is a few short fields.

When the server is deliberately bound to a non-loopback address (for example inside a container),
the Host check is off and the server's own host is accepted as an origin; the token still applies.

The project is read from disk again on every request, so a new pipeline file appears on the next reload.
Reading a project reads YAML only; project code (a rules loader) runs only when a pipeline is run.

## Looking at a file a step names

Owner's request, 2026-11-19: "click a file and it will open, because then I can see exactly what file
is being brought in", and "like click to open the file location", as a browser's downloads list does.

**Which settings are files.** A setting is a file path when its tool's template marks it
`file_path=True` (the marker the runner's `base_dir` already reads). The viewer reads the marker, not a
list of tool names, so a new tool that reads or writes a file gets **Show file** with no change here.
Only top-level settings are looked at, because only those are joined onto `base_dir` by the runner.

**The path is the run's path.** The pipeline is loaded as a run loads it (rules filled in), then the
runner's own `with_base_dir` is applied from `run_folder(project)`, the folder the viewer's runs pass
as `base_dir`. A path still holding a `{...}` placeholder cannot be worked out and is shown as such.

**The browser never sends a path.** It sends the pipeline, the step and the setting, and the server looks
the path up. So the only files the viewer can preview or open are files a pipeline names, and a
crafted request has nothing to name a different one with. A file outside the project is allowed when
a step names it, since that is the pipeline author's choice, and the page says it is outside. A link
is followed, because the run follows it, and the page names the file it leads to. Looking a path up
loads the pipeline, which may run a project's rules code, so the GETs need the run token, as the plan
does.

**The server opens the location, not the page.** A browser page cannot open a folder on the computer.
The local server can, so "Open location" is a POST with the run token, like starting a run. The
command is chosen by one pure function from plain facts (the platform, the environment, which programs
are on `PATH`), so every case is tested without a desktop, in this order:

| machine | command |
|---|---|
| Windows | `explorer /select, <file>` (Explorer's exit code means nothing, so it is ignored) |
| macOS | `open -R <file>` |
| WSL (a WSL kernel, a WSL session, `explorer.exe` and `wslpath`) | `explorer.exe /select, <wslpath -w file>` |
| A Linux desktop (`DISPLAY` or `WAYLAND_DISPLAY`, and `xdg-open`) | asks the file manager over D-Bus to select the file, falling back to `xdg-open <folder>` |
| none of these | nothing; the page does not offer the button, and leaves the path and Preview |

**Never an editor.** An earlier version opened the file in VS Code when the viewer ran from a VS Code
terminal, which covers a dev container. The owner tried it and turned it down: he wants the file's
location in the file manager, as a browser's "show in folder" gives, not the file open in an editor.
A dev container has no file manager to reach, because the viewer runs inside it, walled off from the
computer's desktop, and its files are on the container's own disk. So there the page shows the full
path and Preview, and no "Open location" button. `has_file_manager` decides this once, when the server
starts, from the same facts `how_to_open` uses, and a test keeps the two in agreement.

A file not written yet has its folder opened instead, and the reader is told. Commands are argument lists, never a shell, every path is
absolute so a file named `-n.csv` cannot read as an option, and the server waits at most five seconds.

## Actions: a project's own scripts, started from the viewer

Agreed with the owner on 2026-11-30. People who do not use a terminal start a project's regular
runs. A run can be a chain started by a project script that does work the library does not: before
the chain, it checks where it is about to read from and works out the run's dates; after it, it
records what the run produced, so the next run does not produce it again. Running the chain alone
would skip both.

**Decided.**

- An action is declared in `etl-project.yaml`: a command as a list of words, and typed inputs. The
  viewer draws a form, runs the command in the project folder and shows what it prints. The script
  stays the single way the run is done. The library never runs its own copy of the steps around it.
- **No shell.** The command and every value are separate words. A value starting with `-` is refused,
  so a typed value can never become another option of the script. Values with a line break or
  another control character are refused too.
- **Preview first.** When an action declares `preview` words, a real run is refused unless the last
  preview this viewer ran for it ended with exit code 0, with the same command and the same values.
  The page sends back the preview's id. One preview allows one real run. This is the same idea as the
  digest a pipeline's real run sends back: what was shown is what runs. The approval is held in
  memory only, so a preview from before the viewer started opens nothing.
- **The typed name.** A real run needs the action's name typed, as a pipeline's does.
- **One at a time.** A run holds its action. A real run of an action naming a chain also holds the
  chain and every pipeline in it, so none of them starts from the viewer while the script runs. A
  preview holds only the action. Chain runs from the chain's page hold the same names, so the two
  refuse each other.
- **A chain an action names offers no real run of its own.** Its page links to the action. Otherwise
  a reader could start the chain without the checks and the record the script adds.
- **The environment is passed on, unread.** The viewer never reads, shows or saves it. What the
  script prints is shown and saved as printed, so keeping credentials out of it is the script's job.
  Reading the output needs the run token.
- **A run is not cut off when the viewer stops.** The command runs in a session of its own, so the
  ctrl-c that stops the viewer does not reach it. On Windows it gets a console of its own with no
  window, so closing the viewer's window does not close it either. It prints into a file in the action's runs folder,
  which the viewer follows, not into a pipe: with a pipe, the script's next line after the viewer
  had gone would fail, part way through its writes. A test stops a real viewer process with ctrl-c
  during a run and checks that the script finishes its write.
- **A run outlives its viewer, and the next viewer knows.** Each run leaves a marker in its
  action's runs folder while it goes: its process, its kind, its start and its output file. A viewer
  that finds a marker whose process is still running shows the run as going, refuses another run of
  the action, and refuses to start any pipeline of its chain alone. Once the process has ended, it
  saves the run's record from what it printed, with no exit code (no one saw it), and the outcome
  "unknown". Without this, a viewer restarted during a real run lost its record and could start a
  second real run on top of it: exactly what a script that records each run exists to prevent. Whether
  the process still runs is asked of the system without signalling it: on Windows, `os.kill` ends a
  process. If the number is reused after a restart, the action stays refused with a sentence naming
  the marker to delete.
- **Refused as commands:** a Windows batch file, because Windows reads its words through `cmd.exe`
  even from a list; and an empty `preview`, which would make Preview a real run.
- **What is kept.** The last preview and the last real run of each action, with every line printed
  (the last 5,000), in `<runs folder>/<action>.action/`, readable by the owner only.

**Rejected.**

- `before:` and `after:` commands on a chain, run by the library. They would let a chain run any
  program and hand secrets to the chain's processes. Actions cover the projects that need this, with
  their own scripts. Revisit when a project needs it without a script.
- A shell string as the command. It would make every typed value a chance to run something else.
- Killing the script when the viewer stops. A half-written record is worse than a run that finishes
  with no one watching.

## Why the page is plain files

A run's page is a template (`templates/*.html`) with markers such as `@@canvas@@`, plus a stylesheet
and a script (`static/`). Python builds only the fragments that carry data and fills the markers in one
pass, so text from the data that happens to contain `@@` is never searched for another marker. The CSS
and JavaScript are real files, so they can be read, linted and edited as what they are, rather than as
strings inside Python. The saved page inlines them, so it is still one file that opens on its own:
opened without the server it still shows every step and its configuration; the rows need the server.

There is no front-end build step and no framework: one less toolchain for a consumer to install, and
nothing between the file on disk and what the browser runs.

## Keeping the page small

**Panels are fetched, not embedded.** Measured on a real flow of 672 steps, carrying every step's data
panel in the page was 7.76 MB of an 8.98 MB page, and 24,937 search boxes for the browser to lay out
before it could paint, for the 671 steps the reader was not looking at. Each panel is now saved beside
the run and fetched when its step is opened; only the first step's panel is in the page, since the page
opens on it before any fetch could answer. A panel that arrives after the reader has clicked elsewhere is
not drawn over the step they moved to.

**A served port carries no rows in the page.** Its header and search boxes are drawn; a window of rows is
fetched when it is opened. A page then stays the same size as a flow grows by steps. A slice for one
entity is not a port the server knows, so it still carries its rows.

**Search is per column.** The question a reader brings is about a column (which rows carry this account
code), and one box over the whole row would answer a different question. On a served port the search
goes to the server and covers every row; the note under the table says whether a count covers the
window drawn or the whole port.

**A download is the whole port.** The button under a port's rows saves it as CSV: every row the
reader's narrowing leaves (column filters, level, the entity followed), not the window on screen, since a
reader downloads to look further than the page shows. The page sends the same narrowing it sends for a
window, and the store applies it in one place (`PortStore._narrowed`), so the file and the page cannot
disagree about which rows match. The file has the port's own columns, as the run saved them, and no
status column. It is fetched rather than followed as a link, so a refusal is said under the table
instead of replacing the page.

**The status column.** When a step marked rows (cast_columns' `set_null`, for example), a first column
shows a tick, a warning mark or a cross per row, with the reason (the column and what the cell held) as
the cell's announced text, so a screen reader gets it too. It is drawn only for ports some step marked;
a column of ticks on every port is one a reader stops looking at. It is set apart in the markup, carries
no dtype, and its filter is a choice of three levels, not a text box.

## The canvas

**Everything is placed from the pipeline and the run.** Nothing is placed by hand; the shape comes from
the edges. Steps that share a lane and a depth get separate slots, or one would be drawn on top of the
other and its data would appear from nowhere.

**Containers claim a rectangle of the grid.** A container spanning columns c0..c1 with `deep` members in
its busiest column claims that rectangle plus the slot above for its header, and nothing else is put
there. The outline is then exactly the claim, so "no stranger inside an outline" and "no two outlines
crossing" both reduce to "no two claims share a cell". The margins make that hold across boundaries:
`GROUP_PAD` 12 < (COL_W - NODE_W) / 2 = 28 keeps an outline inside its columns, and `GROUP_PAD` +
`GROUP_HEAD` = 58 < 2 x `LANE_PAD` + `LANE_GAP` = 70 keeps it inside its lane. Change a margin past those
bounds and containers collide where `_slots` never looks. Widest containers are placed first, in a fixed
tie-broken order so two renders of one file draw the same page. A flow with no containers is laid out
exactly as before containers existed.

**What containers cost, measured.** On a real flow of 672 steps, 150 containers and 152 columns, the
canvas grows from 3,146px unboxed to 8,346px boxed (2.65 times). Turning one cause off at a time: the
header row costs 2,240px (a header needs 46 of a slot's 80px but takes the whole slot; a finer grid
could win most of the rest back); the claims' column spans cost 1,840px (claiming only the members'
columns gives 6,506px, but the outline is a bounding box, so a step in between would be inside a
container that does not own it). Placement order is not where the height is: widest-first gives 8,346px,
left to right 8,826, declaration order 8,666, and the busiest column of the busiest lane needs 52 rows on
its own. There is nothing left in the packing.

**A header at the top of a lane takes no extra slot,** because the gap above a lane is already larger
than a header. The lane's name is drawn last, over a halo, because a container starting at column 0
writes its header in that same gap (1 container in 150 on the real flow); the name is the one label a
reader cannot recover from anything else on screen.

**A closed container keeps its width.** The bar it shrinks to carries the title across its width; a
narrower bar would cut every title. Closing gives back height and, mostly, clutter: on the real flow,
483 of 765 connections (63%) are internal to a container and go away with it. Its steps are drawn inside
the container element, so closing is one class on one element. Connections stay at the root of the
drawing, because a lit connection is raised with `appendChild` and one inside a container would leave
its box; each connection names its container at both ends (as `""` when there is none, since
`undefined === undefined` in a browser would make every ordinary connection look internal) and its
end coordinates, so re-opening puts it back without re-deriving geometry in JavaScript.

**Following a connection.** A thin line behind six other tools cannot be traced by eye on a flow of 900
connections. Clicking a step lights its whole chain to the ends in both directions and fades everything
else: the step's own lines in ink, the rest of its chain in charcoal. Each connection has a transparent 14px twin along the same path to make it clickable. A container's
header strip has a hit area sized from the title's character count (the page is written without a
browser to measure text); it does not cover the whole box, which would steal clicks from connections.

**Zoom** scales the SVG viewBox, so nothing is laid out twice. The lower bound is small because fitting a
wide flow into a pane can mean about 8%; the page opens at actual size because a reader comes to read a
step, and fit is one click away.

**Row counts on containers are grouped** (`11,834`), like every other count on the page; the tooltip
carries the plain figures for copying.

**Lines bend at right angles.** A line runs along from its port, turns up or down at the midpoint
between the two columns, and runs along into the next port, with 10px rounded bends. Each port has its
own height on the box, spread round the middle, so a filter's `true` and `false` leave from two places.
`layout.py` and the page script both draw this line (`wire`); the script redraws it when a container
closes, so the two must stay alike.

**Rows set aside end in a box.** A port that no step reads, on a step that is not a writer or a check
(`TERMINAL_CATEGORIES`), is drawn as a coral line into a dashed box in the next column: "5 rows set
aside, nothing reads them further". A writer's or a check's unread port is not set aside: its rows went
where the step sent them, and a coral box there would say the opposite. The box takes the lowest free
slot in that column after every step is placed, so no step moves for it. A lane can grow taller, and the
canvas one column wider, to make room. It is drawn inside its step's element, so it fades with the step
and a click on it opens the step. The boxes need a run's row counts, so a canvas drawn from a run with
none (the layout tests) has no boxes and is laid out exactly as before.

**Count pills show on lit lines.** A pill ("true · 7") is wider than the 56px gap between two columns, so
at rest it would sit half under a step. It shows when its line is lit, because a lit line is raised
above the steps.

**Long names are cut, not overflowed.** A step's name and its tool are cut with an ellipsis to fit the
box, from a character-width estimate, since the page is written without a browser to measure text. The
full name is in the box's tooltip, in the settings pane and in the steps list.

## The look

Light, mostly ink, gray and white. Colour means something or it is not used. Owner's design spec,
2026-11-28 ("Jewel tones on charcoal").

**Colour by meaning.** Each of the seven tool categories has a jewel colour, used only as a pale chip
behind a dark icon or word: never a filled box, never a line. Lines carry rows: charcoal for rows that
carry on, coral for rows set aside, gray and dashed for a line into or out of a step that did not run.
The selected step is solid ink. Everything else is ink, gray and white.

**The colours are tokens.** Every colour is a variable in `static/theme.css`, given once for light and
again for dark (which follows the system setting, or `data-theme`). A page's stylesheet names tokens,
never colours. A tool's category is a class, `cat-<category>`, which sets `--tint` and `--hue` for
everything inside it. The category is read from the tool, so a new tool in an existing category is
coloured with no style change. The icons are in `icons.py`, chosen by category, with a few tools that
readers look for by shape (`filter`, `group_by`, `formula`, `read_table`) given their own.

**Light or dark is the reader's choice.** A page follows the system setting until the reader presses the
sun/moon button in the top bar. The choice is kept in the browser (`localStorage`) and set as `data-theme`
on the page, which the dark tokens already answer to. `theme.js` runs in the page's head, so a page is
drawn in the chosen theme from the start. If the browser refuses storage, the choice lasts for that page.

**Every text colour passes 4.5:1** on the background it sits on, in both themes, including the 11px
captions. Colour is never the only signal: a line that did not run is also dashed, rows set aside also
end in a box that says so, a step that did not run also carries the words, and every pill names its port.

**Nothing is downloaded.** System fonts only (`--sans`, `--mono`). Icons are inline SVG, and the few in the
page chrome (the mark, the search glass, the play button) are drawn with CSS borders and shapes. Two
reasons the chrome has no inline `<svg>`: a page opened offline must not ask another server for anything,
and the page tests find the canvas as the first `<svg>` in the document.

**The pipeline page, top to bottom.** The top bar (the mark, where the reader is, whether the run was a
preview, the run buttons), the figures (steps, ports, rows in, ports nothing reads, when it ran) with the
entity search and the pane switches, then the flow across the full width with the step's settings and its
rows side by side underneath. The panes are one grid; the two grips change two variables, `--split-y`
(the flow's height, 45% at first) and `--split-x` (the settings' width, 30%). The steps list starts shut,
because every node carries its step number; the list button opens it. Step numbers follow the order of
the pipeline file.

**The rows pane keeps its out and in switch and its closed ports,** restyled as tabs and rows. A closed
port is not laid out and fetches nothing, which is what keeps a page of wide tables cheap
(see "Keeping the page small").

**Node size.** The spec drew 180 by 68 boxes on a 280px column. The canvas keeps 176 by 62 on 232px,
because a test pins the box width and a recorded layout of a 672-step flow pins every position. Changing
either is a decision for the owner, with those tests changed in the same commit.

## The catalog page

One card per tool, grouped by category, generated from the registry, so it cannot drift from the tools.
Each setting is drawn as the control it would be in an editable panel, disabled for now: a reader sees
the shape of what they will fill in, and three allowed values read visibly as a choice of three.

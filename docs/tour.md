# A tour of the viewer

The viewer is a page in your browser that shows what every pipeline in a project did: each step,
its settings, why it is there, and the rows that went in and came out. It also starts runs, so
someone who does not program can check a count and produce the week's report without a terminal.

Every picture on this page is of the demo project in
[`examples/library`](../examples/library/README.md): the weekly lending report of a made-up public
library with three branches. You can run it yourself and click through the same pages.

## Getting the demo running

The demo is in the repository, so get a copy and install the library from it:

```bash
git clone https://github.com/dantron-oss/dantron-etl-tools
cd dantron-etl-tools
uv sync                            # the library and its command, in .venv
source .venv/bin/activate          # on Windows: .venv\Scripts\activate
cd examples/library
dantron-etl view
```

Your browser opens on the viewer. Nothing has run yet, so open **Publish the week's report** first
and follow the steps in [The action](#the-action-a-script-with-its-own-checks) below. That runs every
pipeline once, and the other pages then have rows to show.

## The home page

![The home page, listing the project's action, pipelines and chain](images/tour/01-home.png)

The home page lists everything in the project. **Actions** are the project's own scripts, such as
the one that publishes the week's report. **Pipelines** are the YAML files in `pipelines/`, each with
when it last ran, how it ended, and whether that was a preview or a real run. **Chains** run several
pipelines in order.

**Run preview** runs a pipeline without writing any file, so you can try a change safely. Click a
pipeline's name to see its steps.

## A pipeline, step by step

![The loans_by_branch pipeline drawn as a flow, with the join step open on the loan whose card is not on the member list](images/tour/02-pipeline.png)

This is the pipeline that counts the week's loans by branch. The top half draws its steps as boxes,
in lanes, with the number of rows on each line. Red lines are rows a step set aside: the loans of
other weeks, and the member who borrowed nothing that week. Drag the drawing with the mouse to move
around it, and hold ctrl (command on a Mac) while turning the wheel to zoom. The rows can be dragged
the same way; their column names stay at the top, and previous, next and download at the bottom.

Click a step to open it. On the left is what the step is for, in a sentence, and its settings. On
the right are the rows it gave out. Here the join step is open on `left_only`: the one loan made on
card 1199, which is not on the member list. Nothing is dropped without a trace. The loan is on its
own port, and the next step, `card_not_found`, writes it to a file for the desk to look into.

Each column can be filtered, every row can be paged through, and the arrow button saves the rows as
a CSV file. The top bar also says which date `today()` gave this run, because a loan's overdue mark
depends on it.

## Following one card

![The same page following card 1104: the join shows that member's two loans of the week](images/tour/03-follow-a-card.png)

Type a card number in the box at the top and pick it. Every step now shows only that card's rows.
This is how you answer "why is this count what it is?": open the steps one by one and watch the
rows change.

Here card 1104 has two loans in the week, both still out. The member list repeats this card, and
the `load_members` pipeline keeps it once, so each loan is counted once. The column to follow is set
in `etl-project.yaml` with `focus: card_number`.

## A chain of pipelines

![The weekly_report chain: four pipelines as boxes, all finished, with a Check of the next week below](images/tour/04-chain.png)

A chain runs several pipelines in order. The page draws one box per pipeline and one line per file
that passes between them. After a run, each box says how its pipeline did. Click a box to open that
pipeline.

Below the drawing is a form with the chain's values, here the Monday of the week to report on.
**Check** shows what a run with those values would do, file by file, and runs nothing. Here it was
asked about the week of 16 November.

This chain is run through an action, which makes its own checks, so its page sends you there to
run it.

## Running a chain for real

![The confirm dialog for a real run of the chain, listing every file each pipeline will write](images/tour/05-chain-real-run.png)

A chain that no action runs has a **Real run** button. Before anything runs, it lists every file
each pipeline will write and asks you to type the chain's name. If a pipeline or a value changes
between being shown and being confirmed, the run is refused and the new list is shown. While the
chain runs, its progress appears on the page line by line, and each pipeline's box shows whether it
is waiting, running (with the step it is on), finished, failed or skipped. A pipeline's own page does
the same for its steps: the step running now is outlined, and each finished step shows its rows in
and out. A run started from a terminal shows too.

## The action: a script with its own checks

![The Publish the week's report action after a preview: the form, and what the script printed](images/tour/06-action-preview.png)

An action is one of the project's own scripts, listed in `etl-project.yaml`, which the viewer shows
as a form. This one, `scripts/publish_week.py`, refuses a week not written as its Monday, a week
still to come, or one already published. Then it runs the chain for the week and records it in
`output/published_weeks.csv`.

**Preview** runs the script with `--dry-run`. It makes its checks and prints what a real run would
write, without running anything. Its output appears line by line as it comes.

```yaml fragment
actions:
  publish_week:
    title: Publish the week's report
    chain: weekly_report
    command: [python, scripts/publish_week.py]
    inputs:
      - name: week
        flag: --week
        type: date
        default: 2026-11-09
    preview: [--dry-run]
```

## Running the action for real

![The confirm dialog for a real run of the action, showing what the preview printed and asking for the action's name](images/tour/07-action-real-run.png)

**Run** opens only after a preview with the same values has ended well. It shows what the preview
printed and asks you to type the action's name. The real run's output then streams onto the page,
as the preview's did. Run it a second time for the same week and the script refuses it, because the
week is already published.

Change a value after the preview and Run closes again until you preview with the new value.

## The tool catalog

![The tool catalog, open on the make_groups tool](images/tour/08-catalog.png)

**Tool catalog** in the top bar lists every tool a pipeline can use, by kind: input, preparation,
transform, combine and so on. Each tool's entry says what it does, which ports it reads and gives,
its rules (such as what happens to a blank value), its settings, and worked examples with their
rows. Every worked example is run by the test suite, so the catalog shows what the tools really do.

## Retaking these pictures

The pictures are made by `docs/_build/screenshots.py`, which runs the demo in a temporary folder
and clicks through these pages in a headless browser. From the top of the repository:

```bash
make screenshots
```

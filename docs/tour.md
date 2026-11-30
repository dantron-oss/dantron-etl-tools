# A tour of the viewer

The viewer is a page in your browser that shows what every pipeline in a project did: each step,
its settings, why it is there, and the rows that went in and came out. It also starts runs, so
someone who does not program can check a figure and run the month without a terminal.

Every picture on this page is of the demo project in
[`examples/month_end`](../examples/month_end/README.md): a month-end close for a made-up business
with eight customers. You can run it yourself and click through the same pages.

## Getting the demo running

The demo is in the repository, so get a copy and install the library from it:

```bash
git clone https://github.com/dantron-oss/dantron-etl-tools
cd dantron-etl-tools
uv sync                            # the library and its command, in .venv
source .venv/bin/activate          # on Windows: .venv\Scripts\activate
cd examples/month_end
dantron-etl view
```

Your browser opens on the viewer. Nothing has run yet, so open **Close a month** first and follow
the steps in [The action](#the-action-a-script-with-its-own-checks) below. That runs every pipeline
once, and the other pages then have rows to show.

## The home page

![The home page, listing the project's action, pipelines and chain](images/tour/01-home.png)

The home page lists everything in the project. **Actions** are the project's own scripts, such as
the one that closes a month. **Pipelines** are the YAML files in `pipelines/`, each with when it
last ran, how it ended, and whether that was a preview or a real run. **Chains** run several
pipelines in order.

**Run preview** runs a pipeline without writing any file, so you can try a change safely. Click a
pipeline's name to see its steps.

## A pipeline, step by step

![The revenue pipeline drawn as a flow, with the join step open on the entry whose customer is not on the list](images/tour/02-pipeline.png)

This is the pipeline that totals the month's revenue by customer. The top half draws its steps as
boxes, in lanes, with the number of rows on each line. Red lines are rows a step set aside: the
filter's other months, and the customers with no entries this month.

Click a step to open it. On the left is what the step is for, in a sentence, and its settings. On
the right are the rows it gave out. Here the join step is open on `left_only`, the one November
entry for a customer, `C009`, who is not on the customer list. Nothing is dropped without a trace:
it is on its own port, and the pipeline writes it to a file for someone to look into.

Each column can be filtered, every row can be paged through, and the arrow button saves the rows as
a CSV file.

## Following one customer

![The same page following customer C005: the join shows that customer's three entries, one of them a reversal](images/tour/03-follow-a-customer.png)

Type a customer in the box at the top and pick it. Every step now shows only that customer's rows.
This is how you answer "why is this customer's figure what it is?": open the steps one by one and
watch their rows change.

Here `C005` has three November entries: an installation billed twice, and a credit that takes one
of them back out. The customer's total is the 2,980.00 that was really earned. The column to
follow is set in `etl-project.yaml` with `focus: customer_id`.

## A chain of pipelines

![The month_end chain: four pipelines as boxes, all finished, with a Check of October below](images/tour/04-chain.png)

A chain runs several pipelines in order. The page draws one box per pipeline and one line per file
that passes between them. After a run, each box says how its pipeline did. Click a box to open that
pipeline.

Below the drawing is a form with the chain's values, here the month to close. **Check** shows what
a run with those values would do, file by file, and runs nothing. Here it was asked about October.

This chain is closed through an action, which makes its own checks, so its page sends you there to
run it.

## Running a chain for real

![The confirm dialog for a real run of the chain, listing every file each pipeline will write](images/tour/05-chain-real-run.png)

A chain that no action runs has a **Real run** button. Before anything runs, it lists every file
each pipeline will write and asks you to type the chain's name. If a pipeline or a value changes
between being shown and being confirmed, the run is refused and the new list is shown. While the
chain runs, its progress appears on the page line by line.

## The action: a script with its own checks

![The Close a month action after a preview: the form, and what the script printed](images/tour/06-action-preview.png)

An action is one of the project's own scripts, listed in `etl-project.yaml`, which the viewer shows
as a form. This one, `scripts/close_month.py`, refuses a month still to come or one already closed,
runs the chain for the month, and records the close in `output/closed_periods.csv`.

**Preview** runs the script with `--dry-run`. It makes its checks and prints what a real run would
write, without running anything. Its output appears line by line as it comes.

```yaml fragment
actions:
  close_month:
    title: Close a month
    chain: month_end
    command: [python, scripts/close_month.py]
    inputs:
      - name: period
        flag: --period
        type: text
        default: "2026-11"
    preview: [--dry-run]
```

## Running the action for real

![The confirm dialog for a real run of the action, showing what the preview printed and asking for the action's name](images/tour/07-action-real-run.png)

**Run** opens only after a preview with the same values has ended well. It shows what the preview
printed and asks you to type the action's name. The real run's output then streams onto the page,
as the preview's did. Run it a second time for the same month and the script refuses it, because
the month is already closed.

Change a value after the preview and Run closes again until you preview with the new value.

## The tool catalog

![The tool catalog, open on the join tool](images/tour/08-catalog.png)

**Tool catalog** in the top bar lists every tool a pipeline can use, by kind: input, preparation,
transform, combine and so on. Each tool's entry says what it does, which ports it reads and
gives, its rules (such as what happens to a row whose key is blank), and worked examples with their
rows. Every worked example is run by the test suite, so the catalog shows what the tools really do.

## Retaking these pictures

The pictures are made by `docs/_build/screenshots.py`, which runs the demo in a temporary folder
and clicks through these pages in a headless browser. From the top of the repository:

```bash
make screenshots
```

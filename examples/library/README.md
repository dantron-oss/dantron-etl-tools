# Lending library demo

A small, complete project to try the library on: the weekly report of a made-up public library with
three branches and ten members. It reads 30 loans over three weeks of November 2026 and the member
list, counts each branch's loans for one week, and writes the counts as CSV files and one workbook.

It shows:

- **Four pipelines** in `pipelines/`, each a YAML file of steps:
  - `load_loans` reads `data/loans.csv`, sets aside a loan returned before it was borrowed, and
    adds the Monday of the week each book went out.
  - `load_members` reads `data/members.csv` and keeps each library card once. The list repeats one
    member on purpose.
  - `loans_by_branch` picks the week, adds each loan's member and counts loans by branch: how many
    went out, how many are still out, and how many are overdue. A loan on a card that is not on the
    member list goes to the `card_not_found` step, which writes it to a file of its own.
  - `report_workbook` writes the week's counts into one workbook with three tabs.
- **A chain**, `chains/weekly_report.yaml`, that runs the four in order with the week as its `week`
  parameter, written as the week's Monday.
- **An action**, `publish_week` in `etl-project.yaml`. The viewer shows it as a form. Its script,
  `scripts/publish_week.py`, refuses a week not written as a Monday, a week still to come, or one
  already published. Then it runs the chain and adds a line to `output/published_weeks.csv`.

A loan is overdue when it is still out and its due date is before today. So the overdue counts grow
as time passes, and the same week gives different counts on different days.

## Try it

The demo lives in the repository, so get a copy of it and install the library from it:

```bash
git clone https://github.com/dantron-oss/dantron-etl-tools
cd dantron-etl-tools
uv sync                              # the library and its command, in .venv
source .venv/bin/activate            # on Windows: .venv\Scripts\activate
cd examples/library
```

Then three commands:

```bash
dantron-etl run weekly_report --write   # run the chain for the week of 9 November; type weekly_report to go ahead
dantron-etl run loans_by_branch         # preview one pipeline: every step but the ones that write
dantron-etl view                        # open the viewer in your browser
```

In the viewer:

- Open **Loans by branch** and click the `with_member` step. Its `left_only` rows are the loan made
  on card 1199, which is not on the member list.
- Pick a card in the follow box, such as `1104`, to see only that member's loans at every step.
- Open **The week's lending report** chain, change the week to `2026-11-16` and click **Check**.
- Open **Publish the week's report**, click **Preview**, then **Run**. Run it a second time for the
  same week and the script refuses it, because that week is already published.

`loans_by_branch` and `report_workbook` read files the pipelines before them write, so run the chain
once before previewing them on their own.

Everything a run writes goes in `output/` and `output_files/`. To start again, delete
`output_files/` and every file in `output/` except `.gitkeep`: a pipeline will only write into a
folder that is already there.

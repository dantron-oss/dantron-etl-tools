# Month-end demo

A small, complete project to try the library on: a month-end close for a made-up business with eight
customers. It reads a ledger of 30 entries over October and November 2026 and a customer list, works
out each customer's revenue for one month, and writes the figures as CSV files and one workbook.

It shows:

- **Four pipelines** in `pipelines/`, each a YAML file of steps:
  - `load_ledger` reads `data/ledger.csv`, checks every entry has a customer and an amount, and writes the checked ledger.
  - `load_customers` reads `data/customers.csv` and keeps each customer once. The list repeats one customer on purpose.
  - `revenue` picks the month, adds each entry's customer and totals revenue by customer. One November
    entry is for a customer who is not on the list, so it is set aside in a file of its own, and one
    invoice billed twice is taken back out by a credit.
  - `report_pack` writes the month's figures into one workbook with three tabs.
- **A chain**, `chains/month_end.yaml`, that runs the four in order with the month as its `period`.
- **An action**, `close_month` in `etl-project.yaml`. The viewer shows it as a form. Its script,
  `scripts/close_month.py`, refuses a month still to come or already closed, runs the chain, and
  adds a line to `output/closed_periods.csv`.

## Try it

The demo lives in the repository, so get a copy of it and install the library from it:

```bash
git clone https://github.com/dantron-oss/dantron-etl-tools
cd dantron-etl-tools
uv sync                              # the library and its command, in .venv
source .venv/bin/activate            # on Windows: .venv\Scripts\activate
cd examples/month_end
```

Then three commands:

```bash
dantron-etl run month_end --write    # run the chain for November 2026; type month_end to go ahead
dantron-etl run revenue              # preview one pipeline: every step but the ones that write
dantron-etl view                     # open the viewer in your browser
```

In the viewer:

- Open **Revenue by customer** and click the `with_customer` step. Its `left_only` rows are the
  November entry whose customer is not on the list.
- Pick a customer in the follow box, such as `C005`, to see only that customer's rows at every step.
- Open the **Month-end close** chain, change the period to `2026-10` and click **Check**.
- Open **Close a month**, click **Preview**, then **Run**. Run it a second time for the same month
  and the script refuses it, because that month is already closed.

`revenue` and `report_pack` read files the pipelines before them write, so run the chain once before
previewing them on their own.

Everything a run writes goes in `output/` and `output_files/`. To start again, delete
`output_files/` and every file in `output/` except `.gitkeep`: a pipeline will only write into a
folder that is already there.

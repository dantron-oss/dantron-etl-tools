# Cookbook

The shapes most pipelines need, each as a small pipeline you can copy. Every example here loads, and
a test checks that it still does. File names are placeholders: point `path` at your own files.

Most of these are two or three tools in a row. That is normal. Before deciding a tool is missing,
try two existing ones in sequence.

## Add a column from a lookup list

Each order gets its customer's region. `how: left` keeps every order, with a blank region where the
customer is not on the list. Those orders are also on `left_only`, so you can see which they are.

```yaml
name: Orders with their region

steps:
  - id: orders
    tool: read_csv
    config: {path: data/orders.csv}

  - id: customers
    tool: read_csv
    config: {path: data/customers.csv}

  - id: with_region
    tool: join
    why: Every order, with its customer's region where the customer is known.
    config:
      keys: [customer_id]
      how: left
    inputs: {left: orders.rows, right: customers.rows}

  - id: save
    tool: write_csv
    config: {path: output/orders_with_region.csv, overwrite: true}
    inputs: {rows: with_region.joined}
```

When the two files spell the key differently, use `left_keys: [customer_id]` and
`right_keys: [id]` instead of `keys`.

A lookup list with a key repeated on it gives the order once per match, and every amount is
repeated. Check the list's key is unique first: see [a check that stops the run](#a-check-that-stops-the-run).

## Report the rows that matched nothing

The same join gives the unmatched rows on its own ports. Write them to a file someone can work
through.

```yaml
name: Orders for unknown customers

steps:
  - id: orders
    tool: read_csv
    config: {path: data/orders.csv}

  - id: customers
    tool: read_csv
    config: {path: data/customers.csv}

  - id: matched
    tool: join
    config: {keys: [customer_id]}
    inputs: {left: orders.rows, right: customers.rows}

  - id: unknown_customers
    tool: write_csv
    why: Orders whose customer is not on the customer list. Each one needs a customer added.
    config: {path: output/unknown_customers.csv, overwrite: true, allow_empty: true}
    inputs: {rows: matched.left_only}

  - id: customers_without_orders
    tool: write_csv
    config: {path: output/customers_without_orders.csv, overwrite: true, allow_empty: true}
    inputs: {rows: matched.right_only}

  - id: save
    tool: write_csv
    config: {path: output/matched.csv, overwrite: true}
    inputs: {rows: matched.joined}
```

`allow_empty: true` lets a report be empty: no unknown customers is the good outcome.

## Total by group, and keep the detail

`group_by` keeps only the key and the columns it computes. `join_text` keeps a list of what went
into each total, and `count` says how many rows. Sort first, so the list is in a stated order.

```yaml
name: Paid total per customer

steps:
  - id: orders
    tool: read_csv
    config: {path: data/orders.csv}

  - id: in_order
    tool: sort
    why: The references below are listed in order number order.
    config:
      by:
        - {column: customer_id}
        - {column: order_id}
    inputs: {rows: orders.rows}

  - id: per_customer
    tool: group_by
    config:
      by: [customer_id]
      aggregations:
        - {name: total, function: sum, value: "[amount]"}
        - {name: orders, function: count}
        - {name: order_ids, function: join_text, value: "[order_id]", separator: ", "}
    inputs: {rows: in_order.rows}

  - id: save
    tool: write_csv
    config: {path: output/per_customer.csv, overwrite: true}
    inputs: {rows: per_customer.rows}
```

`join_text` needs text: if `order_id` is read as a number, add `column_types` to `read_csv` or a
`cast_columns` step to make it `String`.

To put the group's total on every detail row instead, join the totals back to the detail on the
key.

## A cross tab with zeros in the empty cells

`cross_tab` turns rows into columns: one row per customer, one column per month. A customer with no
sales in a month gets an empty cell, because no row said anything about it. To show `0` there, make
the missing rows first: every customer with every month, with `join` and `how: cross`, then the real
totals joined on.

When it is the column that may be missing, because no customer sold anything in one month, list the
months in `names: ['2026-01', '2026-02', '2026-03']`. That column is then always there, empty, and a
later step that reads `[2026-02]` works every quarter.

```yaml
name: Sales by customer and month

steps:
  - id: sales
    tool: read_csv
    config: {path: data/sales.csv}

  - id: customers
    tool: remove_duplicates
    why: Each customer once.
    config: {by: [customer_id]}
    inputs: {rows: sales_keys.rows}

  - id: sales_keys
    tool: select_columns
    why: Only the customer column, so that removing duplicates leaves one row per customer.
    config: {columns: [customer_id]}
    inputs: {rows: sales.rows}

  - id: months
    tool: read_csv
    why: Every month the table should show, whether or not anything was sold in it.
    config: {path: data/months.csv}

  - id: every_cell
    tool: join
    why: Every customer paired with every month, one row per cell of the grid. The months file holds
      at most three years, so more than 36 months stops the run rather than growing the grid.
    config: {how: cross, max_right_rows: 36}
    inputs: {left: customers.unique, right: months.rows}

  - id: totals
    tool: group_by
    config:
      by: [customer_id, month]
      aggregations:
        - {name: amount, function: sum, value: "[amount]"}
    inputs: {rows: sales.rows}

  - id: filled
    tool: join
    config:
      keys: [customer_id, month]
      how: left
    inputs: {left: every_cell.joined, right: totals.rows}

  - id: zeros
    tool: formula
    why: A month with no sales is a sale of zero.
    config:
      columns:
        - {name: amount, value: "coalesce([amount], 0.0)", replace: true}
    inputs: {rows: filled.joined}

  - id: grid
    tool: cross_tab
    config:
      by: [customer_id]
      names_from: month
      values_from: amount
      function: sum
    inputs: {rows: zeros.rows}

  - id: save
    tool: write_csv
    config: {path: output/sales_grid.csv, overwrite: true}
    inputs: {rows: grid.rows}
```

## A date as text

To write a date as `2025-01` (a month heading, say), make it text with `cast_columns`, then take the
part you want with `regex_extract`:

```yaml
name: Month headings

steps:
  - id: entries
    tool: read_csv
    config:
      path: data/entries.csv
      column_types:
        - {column: posted_on, type: Date}

  - id: as_text
    tool: cast_columns
    config:
      columns:
        - {column: posted_on, type: String}
    inputs: {rows: entries.rows}

  - id: month
    tool: formula
    config:
      columns:
        - {name: month, value: "regex_extract([posted_on], '^([0-9]{4}-[0-9]{2})', 1)"}
    inputs: {rows: as_text.rows}

  - id: save
    tool: write_csv
    config: {path: output/entries_by_month.csv, overwrite: true}
    inputs: {rows: month.rows}
```

## A moment written as a count since 1970

Some API answers give a moment as text such as `/Date(1767225600000+0000)/`: milliseconds since
1970-01-01 UTC. Take the digits out with `regex_extract`, make them a whole number with
`cast_columns`, then turn the number into a moment with `from_epoch`. `local_time` gives the time a
clock in your zone showed at that moment.

```yaml
name: Payment times

steps:
  - id: payments
    tool: read_csv
    config: {path: data/payments.csv}

  - id: digits
    tool: formula
    config:
      columns:
        - {name: created_ms, value: "regex_extract([created], '/Date[(](-?[0-9]+)', 1)"}
    inputs: {rows: payments.rows}

  - id: as_number
    tool: cast_columns
    config:
      columns:
        - {column: created_ms, type: Int64}
    inputs: {rows: digits.rows}

  - id: moments
    tool: formula
    config:
      columns:
        - {name: created_at, value: "from_epoch([created_ms], 'ms')"}
        - {name: created_local, value: "local_time(from_epoch([created_ms], 'ms'), 'America/New_York')"}
    inputs: {rows: as_number.rows}

  - id: save
    tool: write_csv
    config: {path: output/payment_times.csv, overwrite: true}
    inputs: {rows: moments.rows}
```

`/Date(1767225600000+0000)/` gives `created_at` 2026-01-01 00:00 UTC and `created_local`
2025-12-31 19:00, the evening before in New York. A count in seconds takes `'s'` instead of `'ms'`.

## A number inside a sentence

`format_number` writes a number as text with the separators you choose. `concat` puts it in the
sentence.

```yaml
name: Customer statements

steps:
  - id: balances
    tool: read_csv
    config: {path: data/balances.csv}

  - id: sentence
    tool: formula
    config:
      columns:
        - name: line
          value: "concat([name], ' owes ', format_number([balance], 2, ',', '.'), ' as at month end.')"
    inputs: {rows: balances.rows}

  - id: save
    tool: write_csv
    config: {path: output/statements.csv, overwrite: true}
    inputs: {rows: sentence.rows}
```

A balance of `1234.5` gives `Harbour Books owes 1,234.50 as at month end.`

## Stack every sheet of a workbook

One step reads every sheet whose name matches a pattern, stacked into one table, with a column
saying which sheet each row came from. A new sheet next month is read without editing the pipeline.

```yaml
name: All regions

steps:
  - id: regions
    tool: read_excel
    why: One sheet per region, all with the same headings.
    config:
      path: data/regions.xlsx
      sheets_matching: "^Region "
      sheet_column: sheet

  - id: save
    tool: write_csv
    config: {path: output/all_regions.csv, overwrite: true}
    inputs: {rows: regions.rows}
```

To stack every file in a folder that follows a pattern, such as one bank file a week, give
`read_csv` or `read_excel` `paths_matching: inbox/bank_*.csv` in place of `path`, and a
`file_column` to say which file each row came from. Every file must have the same columns. To stack
two files with different names, read each and use `union`, which matches columns by name and keeps
every row, duplicates included.

When a file made by hand has a column the others do not, list the columns you want in `columns`:
each file gives only those, in that order. When a name rule picks the files better than a pattern,
list them with `list_files`, keep the ones you want with `filter`, and give the reader the rows with
`paths_from`. A row may name a file inside a zip archive, as list_files writes it.

```yaml
name: Ledgers picked by name

steps:
  - id: listed
    tool: list_files
    config:
      paths_matching: inbox/*.xlsx

  - id: ledgers
    tool: filter
    config:
      predicate: "regex_match([name], '^ledger_')"
    inputs: {rows: listed.rows}

  - id: read
    tool: read_excel
    config:
      paths_from: {port: paths, column: path}
      sheet: Ledger
      columns: [invoice, amount]
      missing_columns: fill_blank
      file_column: file
    inputs: {paths: ledgers.true}

  - id: save
    tool: write_csv
    config: {path: output/ledgers.csv, overwrite: true}
    inputs: {rows: read.rows}
```

`missing_columns: fill_blank` leaves a workbook's rows blank in a listed column it lacks; left out,
that workbook stops the run, naming it. A column no workbook has is refused either way, as a likely
typo, unless `missing_everywhere: fill_blank` is set too: then it is blank on every row, as text, for
a column every workbook read may predate.

## Split a cell holding several values into rows

A cell such as `A; B;C` holds several codes. `regex_extract_groups` with `all_matches` gives each
code its own row, the rest of the row repeated beside it. There is no split tool: a pattern that
matches one value says the same thing, and says exactly what a value is.

```yaml
name: One row per code

steps:
  - id: orders
    tool: read_csv
    config:
      path: data/orders.csv
      column_types:
        - {column: codes, type: String}

  - id: one_row_per_code
    tool: regex_extract_groups
    why: The codes cell holds several codes between semicolons. Each becomes its own row.
    config:
      source: "[codes]"
      pattern: "\\s*(?P<code>[^;]*[^;\\s])\\s*"
      all_matches: true
      match_number_column: code_number
    inputs: {rows: orders.rows}

  - id: save
    tool: write_csv
    config: {path: output/order_codes.csv, overwrite: true}
    inputs: {rows: one_row_per_code.rows}
```

| order_id | codes | code | code_number |
|---|---|---|---|
| O1 | `A; B;C` | A | 1 |
| O1 | `A; B;C` | B | 2 |
| O1 | `A; B;C` | C | 3 |
| O2 | `D` | D | 1 |
| O3 | (blank) | (blank) | (blank) |
| O4 | `E;;F` | E | 1 |
| O4 | `E;;F` | F | 2 |

- The pattern reads "spaces, then a code that does not end in a space, then spaces". So the spaces
  around each code are left out, and a piece holding only spaces gives no row.
- A blank cell keeps its row once, with a blank code, so no order is lost. Drop it with `filter` if
  it should not count.
- Two semicolons together (`E;;F`) give no empty code between them. If an empty piece must count as
  a value, this recipe is the wrong one: say so, and it becomes a question for the library.
- For another separator, put it where `;` is, in both places. A `|` must be written `\\|`.
- `code_number` counts the codes in each cell from 1, so the first code of each order can be
  picked with `filter` on `[code_number] = 1`.

## Turn a typed list into a table

A run often takes a short list typed by a person, such as the names to add this run, written
`PARTNER A;PARTNER B`. `list_to_rows` makes it a table, one row per name, ready to join against
another table. It needs no input. In a real flow `text` is usually a rule,
`text: "${rules.names_to_add}"`, so the list can change each run.

```yaml
name: Names to add this run

steps:
  - id: names_to_add
    tool: list_to_rows
    why: The names typed for this run, one row each.
    config:
      text: "PARTNER A;PARTNER B"
      column: name

  - id: partners
    tool: read_csv
    config: {path: data/partners.csv}

  - id: add
    tool: join
    why: Look up each typed name in the partner list.
    config:
      left_keys: [name]
      right_keys: [partner_name]
    inputs: {left: names_to_add.rows, right: partners.rows}

  - id: save
    tool: write_csv
    config: {path: output/partners_to_add.csv, overwrite: true, allow_empty: true}
    inputs: {rows: add.joined}

  - id: not_found
    tool: write_csv
    why: Names typed that are not in the partner list.
    config: {path: output/names_not_found.csv, overwrite: true, allow_empty: true}
    inputs: {rows: add.left_only}
```

| name |
|---|
| PARTNER A |
| PARTNER B |

- Spaces around each name are removed, and empty places (`A;;B`, or a `;` at the end) give no row.
- Nothing typed gives zero rows with the `name` column still there. The join then finds nothing,
  and the run completes. `allow_empty: true` on the writes says an empty file is expected then.
- For a rule that is a list, such as a chain parameter whose default is `[A, B]`, write
  `values: "${rules.names_to_add}"` instead of `text`.
- `position_column: position` numbers the names 1, 2, 3 in the order typed.

**What this replaces.** Before this tool, a typed list was split on another table's rows, because
every other tool needs rows to start from. The text was copied onto each borrowed row and split, and
three more steps cleaned up. In the viewer, one name showed as 24 rows beside unrelated columns. If
a flow has steps like these, they become one `list_to_rows` step:

```yaml fragment
  - id: split_on_borrowed_rows
    tool: regex_extract_groups
    config:
      source: "'${rules.names_to_add}'"
      pattern: "\\s*(?P<name>[^;]*[^;\\s])\\s*"
      all_matches: true
      match_number_column: name_number
    inputs: {rows: some_config_table.rows}
  # then filter out blanks, remove_duplicates on name, select_columns to drop the borrowed columns
```

## Remove duplicates, keeping the latest

Sort so the row you want comes first in each group, then keep the first of each.

```yaml
name: Latest address per customer

steps:
  - id: addresses
    tool: read_csv
    config:
      path: data/addresses.csv
      column_types:
        - {column: updated_on, type: Date}

  - id: newest_first
    tool: sort
    config:
      by:
        - {column: customer_id}
        - {column: updated_on, direction: desc}
    inputs: {rows: addresses.rows}

  - id: latest
    tool: remove_duplicates
    why: The newest address for each customer. Older ones leave on the duplicate port.
    config:
      by: [customer_id]
      keep: first
    inputs: {rows: newest_first.rows}

  - id: save
    tool: write_csv
    config: {path: output/latest_addresses.csv, overwrite: true}
    inputs: {rows: latest.unique}
```

Without the `sort`, "first" means whichever row happened to arrive first, which can change from one
run to the next.

## A check that stops the run

`assert_rows` stops the run when any row does not satisfy its predicate, and names the first rows
that fail. When every row passes, they go on unchanged on its `rows` port, so a check can sit in the
middle of a pipeline or at the end of a branch. Put one wherever a wrong row would make a wrong
figure.

```yaml
name: Customer list checks

steps:
  - id: customers
    tool: read_csv
    config: {path: data/customers.csv}

  - id: every_customer_has_a_region
    tool: assert_rows
    config:
      label: every customer has a region
      predicate: "[region] is not null and trim([region]) != ''"
    inputs: {rows: customers.rows}

  - id: by_key
    tool: remove_duplicates
    config: {by: [customer_id]}
    inputs: {rows: customers.rows}

  - id: no_customer_twice
    tool: assert_rows
    why: A customer listed twice would double every order joined to it.
    config:
      label: each customer is listed once
      predicate: "false"
      allow_empty: true
    inputs: {rows: by_key.duplicate}

  - id: save
    tool: write_csv
    config: {path: output/customers.csv, overwrite: true}
    inputs: {rows: by_key.unique}
```

The second check uses a pattern worth knowing: a port that must be empty gets an assertion no row
can pass (`false`) and `allow_empty: true`. Any row that arrives stops the run.

An assertion on a frame with no rows fails unless the step says `allow_empty: true`, because "no
rows" is usually a mistake upstream.

## Match a payment to the orders it pays within a date window

A customer pays for several orders with one payment. Pair every payment with each of the customer's
orders placed in the 60 days before it, then let `match_one_to_many` find the one set of orders
that adds up to the payment. A payment that no set adds up to, or two sets do, is set aside with a
reason for a person to look at.

```yaml
name: Payments and the orders they pay

steps:
  - id: payments
    tool: read_csv
    config:
      path: data/payments.csv
      column_types:
        - {column: paid_on, type: Date}
        - {column: payment_amount, type: Decimal, places: 2}

  - id: orders
    tool: read_csv
    config:
      path: data/orders.csv
      column_types:
        - {column: ordered_on, type: Date}
        - {column: order_amount, type: Decimal, places: 2}

  - id: same_customer
    tool: join
    why: Every payment beside every order of the same customer.
    config: {keys: [customer_id]}
    inputs: {left: payments.rows, right: orders.rows}

  - id: in_window
    tool: filter
    why: An order can only be paid on or after the day it was placed, and within 60 days.
    config:
      predicate: "days_between([ordered_on], [paid_on], 'elapsed') >= 0 and days_between([ordered_on], [paid_on], 'elapsed') <= 60"
    inputs: {rows: same_customer.joined}

  - id: paid_orders
    tool: match_one_to_many
    why: Each payment with the one set of up to five orders that adds up to it.
    config:
      whole_key: payment_id
      whole_amount: payment_amount
      part_key: order_id
      part_amount: order_amount
      max_parts: 5
      reason_column: reason
    inputs: {candidates: in_window.true}

  - id: save
    tool: write_csv
    config: {path: output/paid_orders.csv, overwrite: true}
    inputs: {rows: paid_orders.matched}

  - id: to_review
    tool: write_csv
    why: Payments that could not be matched to exactly one set of orders.
    config: {path: output/payments_to_review.csv, overwrite: true, allow_empty: true}
    inputs: {rows: paid_orders.rejected}
```

Read the amounts as `Decimal`. A `Float64` amount is refused, because totals of decimal-point
numbers do not add up exactly. To allow a cent either way, add `tolerance: 0.01`. A wider window or
a larger `max_parts` finds more sets, and so more payments that add up two ways.

## Read exchange rates from the Bank of Canada

The Bank of Canada's Valet API gives daily exchange rates as JSON, with no sign-in. One request can
ask for several series: here US dollars and euros against the Canadian dollar, from the start of
2026.

```yaml
name: Daily exchange rates

steps:
  - id: rates
    tool: get_api
    why: The daily USD and EUR rates against CAD since the start of the year.
    config:
      url: https://www.bankofcanada.ca/valet/observations/FXUSDCAD,FXEURCAD/json
      params:
        - {name: start_date, value: "2026-01-01"}
      records_at: observations
      column_types:
        - {column: d, type: Date}
        - {column: FXUSDCAD.v, type: Decimal, places: 4}
        - {column: FXEURCAD.v, type: Decimal, places: 4}

  - id: save
    tool: write_csv
    config: {path: output/rates.csv, overwrite: true}
    inputs: {rows: rates.rows}
```

Each answer looks like `{"seriesDetail": {...}, "observations": [{"d": "2026-01-02",
"FXUSDCAD": {"v": "1.3708"}, ...}]}`. `records_at: observations` picks the list, and each nested
rate becomes a column named with a dot, `FXUSDCAD.v`. The rates arrive as text, so `column_types`
reads them as exact decimals and `d` as a date. Leave a rate out of `column_types` and it stays text.

A quoted `"2026-01-01"` stays text; unquoted, YAML would read it as a date and the setting would be
refused. To keep the address out of the file, for a test service and a live one, use
`url_from: RATES_API_URL` with `url_path: observations/FXUSDCAD,FXEURCAD/json`, and set
`RATES_API_URL` to `https://www.bankofcanada.ca/valet`. An API that needs a token takes
`auth: {kind: bearer, token_from: API_TOKEN}`, with the token in the environment variable
`API_TOKEN`, never in the file.

## Land API answers and replay them

A month-end run should read a web API once. Every later run, a rerun or an audit, should read the
same answers again without calling the API. `land_to` saves every answer as it came, and
`replay_from` reads them back.

Here a saved report answers a POST with CSV. A plan of weeks makes one request per week, so no
answer comes near the report's row cap, and `max_rows` stops the run if one does.

```yaml
name: Weekly invoices, landed

steps:
  - id: weeks
    tool: read_csv
    why: One row per week of the month, with the landed file's name for each.
    config:
      path: plans/weeks_2026-01.csv
      column_types:
        - {column: start, type: String}
        - {column: end, type: String}

  - id: invoices
    tool: get_api
    why: The saved report, one week at a time, every answer kept for later runs.
    config:
      url_from: REPORTS_API_URL
      url_path: api/card/4820/query/csv
      method: post
      format: csv
      header_from: [{name: x-api-key, env: REPORTS_API_KEY}]
      requests_from:
        port: weeks
        name_column: week
        params:
          - {name: start, column: start}
          - {name: end, column: end}
        land_name_column: file
      request_column: week
      max_rows: 1048575
      column_types:
        - {column: amount, type: Decimal, places: 2}
      land_to: landed/2026-01/invoices
    inputs: {weeks: weeks.rows}

  - id: save
    tool: write_csv
    config: {path: output/invoices_2026-01.csv, overwrite: true}
    inputs: {rows: invoices.rows}
```

The plan file holds `week,start,end,file` lines such as `2026-01 week 1,2026-01-01,2026-01-07,
week_1.csv`. Each week's answer is saved in `landed/2026-01/invoices` under its `file` name, and a
week that runs to a second page is saved beside it as `week_1.p0002.csv`. `manifest.json` lists
every file with its request, its address without query values, the time it arrived, its size, its
SHA-256 and its rows. No key, token or header is ever written there. Read it as a table with
`read_json` and `key_column: file`.

To replay, change one line of the step: `land_to:` becomes `replay_from:`.

```yaml fragment
      replay_from: landed/2026-01/invoices
```

The replay makes no request and needs neither `REPORTS_API_URL` nor the key. It checks each file
against its SHA-256 and builds the rows exactly as the live run did. A file edited since, a plan with
other weeks, or another `method`, `format` or `records_at` is refused. A folder that already holds a
manifest is refused for a new landing unless `overwrite: true`, so the answers a month-end was built
on are not replaced by accident. Put the period in the folder's name with `${rules.period}`, so each
month lands in its own folder. A preview runs get_api too, but never lands in `land_to`: it lands
the answers in the run's own folder, under `landed/<step id>`, and the step's notes say so. Only a
real run (`--write`) lands in `land_to`.

## Read from and write to S3

Any file tool's `path` can be an address in Amazon S3, and so can a pattern. Sign in first, as for
the AWS command line, and name the profile on each step that reaches S3:

```bash
aws sso login --profile reporting
```

```yaml
name: Monthly ledger from S3

steps:
  - id: ledger
    tool: read_csv
    why: Every partner's ledger for the month, stacked, with the file each row came from.
    config:
      paths_matching: s3://example-bucket/in/2026-11/ledger_*.csv
      file_column: file
      aws_profile: reporting

  - id: report
    tool: write_excel
    config:
      path: s3://example-bucket/out/2026-11/ledger.xlsx
      template: s3://example-bucket/templates/ledger.xlsx
      sheets: [{port: ledger, sheet: Ledger}]
      overwrite: true
      aws_profile: reporting
      s3_encryption: aws:kms
    inputs: {ledger: ledger.rows}

  - id: local_copy
    tool: write_csv
    config: {path: output/ledger_2026-11.csv, overwrite: true}
    inputs: {rows: ledger.rows}
```

Install the `s3` extra for this (`uv add "dantron-etl-tools[s3]"`). Loading the pipeline reaches no
AWS: the sign-in, the bucket and an object already at `path` are checked when the step runs, before
anything is uploaded. The workbook uploaded is the same file, byte for byte, that a local `path`
would get. Leave `s3_encryption` out to use the bucket's own default. When the sign-in has expired,
the step stops and says to run `aws sso login --profile reporting` again.

## Repair pivot caches in old workbooks

Before 0.20.3, `write_excel` saved a template with several pivot caches the way openpyxl does: every
cache linked to the first cache's rows. A script of your own that opens a workbook in openpyxl and
saves it does the same. Excel then asks to repair the file when it opens, or shows a pivot built on
another cache's rows until someone presses Refresh.

First see which workbooks are affected. This reads them and changes nothing:

```bash
dantron-etl repair-pivots --check reports
```

It looks through the folder and its subfolders for `.xlsx` and `.xlsm` files. For each one affected
it prints every pivot cache, the rows it links to, and the rows that are its own. It exits with 0
when none is affected, 1 when some are, and 2 when a file cannot be read.

Then write repaired copies into a new folder, and open a few in Excel before you replace anything:

```bash
dantron-etl repair-pivots reports --out reports_repaired
```

Each copy keeps its name and its subfolder. A copy already in that folder is left alone unless you
add `--overwrite`. Once you are happy, `--in-place` repairs the files themselves. Each one is
written beside the original, checked, and only then put in its place, so a failure leaves the
original as it was.

Only the links change. Every other part of the file, the sheets, the pivot tables and each cache's
rows, is copied unchanged. A cache's own rows are the part numbered like it, when that part holds
as many rows as the cache says and each row has one value per field. When the numbering does not
fit, the one part that does is used. When no part fits, or two could, the workbook is named with
the reason and left alone: open it in Excel and refresh its pivots instead.

### When a cache's own rows are gone

In some files openpyxl wrote the first cache's rows into every part, so the other caches' own rows
are not in the file at all, and the command refuses them with "no part of rows holds that". Add
`--rebuild-on-open` to mend those too. Each such cache is set to keep no rows and to be worked out
again from its tab the next time the file is opened in a spreadsheet, as if "save source data with
file" had been turned off. A cache that can be relinked is still relinked. See first what it would
do:

```bash
dantron-etl repair-pivots --check --rebuild-on-open reports
```

For each cache it names the range it will be rebuilt from, such as `'North'!A1:D13`. Then repair
with `--out` or `--in-place` as above, keeping `--rebuild-on-open`. Until a spreadsheet opens a
repaired file and refreshes it, a rebuilt pivot's cells keep their last values, and a program that
reads the file without a spreadsheet, such as a script or a later step, sees those. So open each
one in Excel and save it before anything else reads it. A cache that reads another workbook or a
connection cannot be rebuilt this way, and a file where a cache's rows could be in two places is
still refused: those are named and left alone.

A part of rows that is a byte-for-byte copy of another cannot show which cache it belongs to, so
it is matched only to the cache of its own number. A file where another cache's only rows are such
a copy is listed as "cannot be repaired without --rebuild-on-open". Before 0.20.5 such a cache could
be relinked to the copy and show another cache's figures, so run `--check` again over files
repaired with 0.20.4: any it lists that way need `--rebuild-on-open`.

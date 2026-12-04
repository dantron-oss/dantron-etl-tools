# Tools: design notes

Why each tool behaves as it does. The code says what it does; these notes keep the decisions behind
it, the alternatives that lost, and what was measured. One section per tool that has a ruling worth
keeping. The general rule they all share: **each tool follows the SQL operation it is named after**,
and that is how its handling of nulls is decided.

## join

**Three output ports instead of a `how` with many options.** One pairing gives `joined`, `left_only`
and `right_only`. A right join is the same join with the inputs swapped, an outer join reads all
three ports, and an anti join reads `left_only`, so none of those is an option. Two spellings of the
same result would be one more thing to get wrong. The unpaired rows become an edge a flow can send to
a report or an assertion, instead of a second join someone has to remember to write. `how: left`
was added because a left join is the join a flow asks for most, and building it from two steps was
the commonest piece of boilerplate.

**Fan-out is kept and shown.** A key that appears twice on the right turns one left row into two, and
an amount on that row is repeated, not split. Picking one match would need a rule the configuration
does not give. Keeping the key unique is the caller's job (remove_duplicates or assert_rows before
the join). The repetition stays visible so a reader sees it before trusting a total.

**`expect` states the relationship, and is not the default.** A flow with hundreds of joins against
reference tables (rates, terms, rosters) needs each one to say "this table holds each key once", and
an assert_rows before every join is a step per join. `expect: many_to_one` says it on the join
itself, read left to right as pandas' `merge(validate=...)`; `one_to_many` and `one_to_one` are the
other two. It is checked before any row is joined, and keys are counted as the join compares them:
a null key pairs with nothing, so it is never a repeat, and exact keys are counted at the places the
pair is compared at. A breach is a data error, naming the side, the first repeated keys and how many
rows each has. Leaving it out keeps the join exactly as it was, because changing every existing flow
was not asked for; the help recommends `many_to_one` for reference tables. It is refused with `how:
cross`, which has no key, and has `max_right_rows` for the same worry.

**A null key never pairs.** This follows SQL's `=`: a missing key is missing information, and pairing
two of them would invent a relationship. On dirty data it would also pair every null-keyed row on one
side with every null-keyed row on the other, turning a small gap into a large wrong number.
remove_duplicates decides the other way because it follows `DISTINCT`, where two nulls are one group.
Both are right for the operation they follow.

**Row accounting is about rows, not counts.** With fan-out, `joined.height + left_only.height ==
left.height` is false. The promise is that every row of a side is either on `joined` at least once or
on its own unpaired port exactly once, never both and never neither (under `how: inner`).

**Row order is fixed.** `joined` comes in left order, with a left row's copies in right order; each
unpaired port keeps its own side's order. This costs polars' `maintain_order`, and the parallelism it
gives up. It is paid so a flow that writes a file gets a diff that does not churn between runs. It is
not a promise to rely on for correctness: a step that needs an order still needs a sort.

**The unpaired ports are anti joins.** They are not a left join filtered on a null right-hand column,
because a paired row can hold a null in an ordinary column and would be miscounted as unpaired. Only
the other side's key columns are read.

**Clashing names are refused from the schema.** When the suffixed name of a right-hand column is
also taken, the step is refused before any row moves, naming `suffix` as the fix. Left to polars, it
fails later with a duplicate-column error that names neither the setting nor the fix.

**Key types are checked by asking polars.** Two empty one-column frames are joined to see whether
the types compare, so the check accepts exactly what a join accepts (Int32 with Int64 yes, Int64 with
Float64 no). A key column typed Null, as an empty branch gives, takes the other side's type so
`joined` keeps its usual columns; none of its rows pair.

**Exact keys are compared by value, by the tool.** polars joins only keys of one type, so it refuses
`Decimal(38,2)` against `Decimal(38,4)` and against a whole number. SQL's `=` compares both by value,
so the tool gives each side a copy of the key at the larger places, joins on the copies and drops
them; every original column keeps its own type. A value with too many digits before the point to be
held at the larger places becomes null in its copy and pairs nothing, which is the right answer: no
value on the other side can equal it. A float key against an exact key is refused (the owner's ruling
that an exact column meeting a float stops the step), naming the float column.

**`how: cross` is a setting, not a tool.** Pairing every row with every row is still a join, and
the owner preferred a setting on the tool people already know to a new one. Before it, a flow
added a constant column to both sides and joined on it, which the manual now forbids: the constant
hides that no key was meant, and a side that grows multiplies every figure without a word. Three
guards replace that silence. A key is refused with `cross`, so the step says what it does.
`max_right_rows` is required, after Alteryx's Append Fields, which errors past a set number of
source records: a one-row table that comes back with two rows stops the run. An empty side stops
the run unless `allow_empty: true`, because SQL's CROSS JOIN gives no rows then, and every row of the
other side would leave the run quietly. When it is allowed, the other side's rows go to its
unpaired port, which keeps the rule that every row is on `joined` or on its own unpaired port.

## group_by

**`by` left out gives one row over every row.** This is SQL's aggregate with no GROUP BY: always one
row, even from no rows, where the counts are 0, `join_text` is empty text and the rest are null, as
for any group with no values. Before it, a flow added a constant column to group on, which the
manual forbids. `by: []` is refused rather than read the same way: an empty list most often comes
from a list of columns that came through empty, and reading it as "every row" would quietly merge
every group into one.

**Aggregates are settings, not expression functions.** The expression language works one row at a
time and does not list `sum`. Allowing `sum([amount])` in one setting only would make a second
dialect a reader has to learn from where a string sits. So group_by has its own short list,
`AGGREGATE_FUNCTIONS`, and the `function` setting's allowed values are built from it, so the two
cannot drift. cross_tab imports the same list, so adding an aggregate adds it to both.

**`mean`, `median`, `std` and `quantile` skip nulls**, as SQL's `AVG`, `PERCENTILE_CONT` and
`STDDEV` do, so a mean divides by the values that are there, not by the rows. `std` is the sample
deviation (`STDDEV`, Excel's `STDEV.S`), so one value has none. `quantile` interpolates
(`PERCENTILE_CONT`, Excel's `PERCENTILE.INC`) and needs `fraction`, placed beside it as `separator`
sits beside `join_text`. On an exact `Decimal` the engine answers in binary floating point (the
median of 0.20 and 0.70 comes back as 0.44999999999999996), so the library works out `mean` and
`median` itself, by the division rule (owner's ruling 2): the exact total divided by the count, or
the two middle values divided by 2, at 16 places or the column's own if more, the last rounded half
away from zero. Both use the exact-total parts below, with whole-number division and the remainder
compared with half the divisor, so no tie is rounded to even. `std` takes a square root and
`quantile` interpolates by a fraction written as a float, so neither answer can be exact: both refuse
a `Decimal` column, and the cast to `Float64` is written in the pipeline. No second quantile rule
(such as picking a value without interpolating) is offered; `median` is the exact middle. `any_true` and `all_true` are `BOOL_OR` and `BOOL_AND`:
the engine answers false and true for a group of nulls, so that case is guarded to give null.
These eight are worked out by one function, `shared_aggregate`, that cross_tab calls too.

**An exact column is widened to 38 digits before it is aggregated.** Every exact column the library
makes has 38 digits, but a source can hold fewer, and on polars 1.38 a sum keeps them: the total of
a `Decimal(18, 2)` column comes back typed with 18 digits even when it needs more, and its value is
then wrong. Widening the total afterwards is too late, so `widened` casts the column first, keeping
its places. It is the same in group_by and cross_tab.

### Exact totals

**An exact total is worked out by the library, in two parts.** Past 38 digits the engine's sum of an
exact column is silently wrong inside a group, and on polars 1.38 a plain sum gives a wrong value that
crashes the process when it is read (a Rust panic, which no `except Exception` catches). Catching an
error after the sum cannot work, so the check comes first, and it is exact: each value is read as a
whole number of its smallest place (12.34 is 1234), split at 10**19 into a high and a low part, and
each part is added up as a 128-bit whole number, where neither total can overflow
(`exact_sum_parts`). `exact_totals` carries the low total's excess into the high one and puts the
total back together through its digits, or marks it as needing more than 38 digits. A float check
was rejected because near the limit it refuses totals that fit. Such a group stops the step, naming
the group and the column (owner's ruling: never a wrong number). The engine's sum is not used for
exact columns at all, so a running total that passes the limit before coming back is still right.

**Groups keep first-appearance order.** A key of several columns has no obvious sort order, and the
order the input already has is the one a reader knows. polars promises no group order unless asked,
so `maintain_order=True` is set.

**A null key is a group.** This follows SQL's `GROUP BY` and agrees with remove_duplicates. Dropping
those rows would delete their amounts from every later total with nothing left to say they were
there. join decides the other way because it follows `=`.

**A sum of nothing is null.** polars sums an all-null group to 0. Passed on, that is a figure nobody
measured, and nothing later can tell it from a real zero. Nulls are still skipped in a group with
any value, so all-null is the only case that gives null.

**`first`, `last` and `join_text` read arrival order.** `first` exists for a column that is the same on every
row of a group (a document number on its lines), where any row's value is all of them. When the
column does vary, `first` answers with whichever row came first, a fact about order, not data. A
flow that needs a repeatable answer sorts first, and can add `count_distinct` beside it to check the
column really is constant. Owner's ruling (2026-11-18): `first` keeps the first row's value even when
it is null; `first_non_null` was added for the other reading. `last` and `last_non_null` mirror them.

**`count_distinct` skips nulls**, as SQL's `COUNT(DISTINCT v)` does (owner's ruling 2026-11-18). To
count a blank as a value, count `coalesce([v], '(blank)')`.

**`count` and `count_non_null` are two names, not one name and a flag.** `count` counts rows and takes
no `value`; `count_non_null` needs one. pandas spells the non-null count `count`, so someone porting
a step would otherwise get the other number without being told.

**`join_text` is SQL's `string_agg`.** Values are joined in arrival order with `separator` (default
`", "`). Nulls are skipped, so `a, null, b` gives `"a, b"`, not `"a, , b"`, which would read as a blank
value instead of a missing one. A group with nothing to join gives the empty string, the opposite of
`sum`: joining no strings gives an empty string in every language, while adding no numbers gives a
total nobody measured. A `separator` beside another aggregate is refused, not ignored, so `min`
written for `join_text` does not quietly give single values. Only text is joined: a number joined
into a string becomes a string of digits that can no longer be sorted or added.

**A value that reads no column is refused.** polars works out a fixed value once per group, so
`sum` of 1 gives 1 for every group, not a row count.

**Narrow integer sums do not wrap.** polars sums Int32 and UInt32 into the same type and wraps round
past the limit without a word. Those sums are worked out as Int64, checked against the type's limits,
and cast back, so the column keeps its type and a total that does not fit stops the run. Smaller
integer types already sum into Int64.

**Every aggregate has its own branch, and an unknown name raises.** A dispatcher that ended by
returning one aggregate once computed cross_tab's `first` as `max`, a plausible number under the
wrong name.

## write_excel

**One step writes many tabs, and its input ports come from `sheets`.** Each sheet entry names a port,
so the step reads exactly the ports its configuration lists (owner's approval, 2026-09-11: "I like
that it declares its own number of inputs"). The alternatives lost: a fixed set of ports
(`sheet_1` to `sheet_20`) caps the count and reads badly; one stacked input with a column naming the
tab needs every tab to share columns, and a real pack's tabs ran from 1 column to 49. The tool
implements `input_ports_for` and leaves `input_ports` empty; a tool does one or the other.

**One load and one save.** Measured on a real pack of 12 tabs (0.56 MB):

| approach | time | keeps the template |
|---|---|---|
| polars into one open xlsxwriter workbook | 1.46 s | no, cannot start from a template |
| openpyxl, one load and one save | 2.68 s | yes |
| openpyxl, one separate write per tab | 34.44 s | yes |

openpyxl with one load and one save is the only fast option that keeps a template. That is also why
the one refusal that needs the workbook open (a template tab named without `overwrite`) is made in
`execute`, before the save: asking earlier would load a file of several megabytes twice.

**No output port.** Handing the frames back out would invent a fan-out, and a receipt frame would be
shape without information. A flow ends here.

**The template is a curated workbook.** A delivered pack is usually built by hand: charts, formats,
notes. That workbook is the template, and only the tabs whose figures change each run are written.
The template is read and never written; a `path` equal to the template is refused, because a
template overwritten by its first run leaves the next run nothing to start from. Sameness is checked
twice: resolved paths first (catches `..`, relative paths, symlinks, and works when `path` does not
exist yet), then `samefile` when both exist (catches hard links). A link made between the check and
the save is not seen, and a mount that gives every file the same identity can cause a false refusal.

**Rewritten, not copied.** openpyxl reads the template into memory and writes a new file. Measured
coming through: tabs, formats, formulas, charts, pivot tables and the cached values behind a pivot's
filter dropdowns. Lost: each formula's stored result (the file recalculates when a spreadsheet opens
it, but a program reading it before then sees blanks), and a pivot cache's extension block, which
holds newer pivot features such as a slicer link. A test records that loss.

**The file at `path` is never read.** A tab the flow stopped writing once lingered in the pack because
the writer wrote into the file already there. Each run now builds from the template or from nothing,
so the result is the same whatever an earlier run left. `overwrite` is the single permission to
replace what is there: the file at `path` (refused at load) and a template tab a sheet entry names
(refused when the template is opened). A replaced tab is remade in its old position, because a tab
that moves to the end gets reported as missing.

**An empty port stops the run unless `allow_empty`.** An empty tab caused by an upstream failure
looks like a quiet month. Owner's ruling (2026-09-11): when allowed, a port with no rows writes a tab
with its headings, never no tab. A missing tab reads as a broken report; an empty one reads as
"nothing this month". No placeholder phrase such as "(no rows)" is written, because a reader's
formula expects a heading there.

**Formats are stated, never guessed.** A date column gets a date format, because without one a cell
shows a count of days since 1899. Nothing else is formatted unless a rule says so. Deciding that a
decimal column is money is wrong the first time someone puts a reference number in one; deciding from
the heading is wrong the first time it is renamed.

**A rule names a type or one column.** A type rule reaches columns the configuration could not name,
such as the one-per-month columns of a cross_tab; naming them one by one means editing the flow every
month, and the forgotten month is the one unformatted column. A column rule beats a type rule
whatever the order, so the general rule can be written first and the exception under it. A repeated
type or column is refused: picking the first or the last is a guess. An Int64 rule also reaches Int32,
because a formula makes a whole-number literal 32-bit.

**Format codes are passed through unchecked.** The library cannot know what a future spreadsheet
accepts; a code wrongly rejected would block a pack for nothing, and a wrong code shows visibly in the
file instead of changing a figure. A rule about Time is accepted and does nothing, since a Time column
is refused anyway; refusing the rule would tie two lists together for no gain.

**Formats go on data cells, not whole columns.** A column-wide format would run to the bottom of the
tab and format a figure typed in below the data. Headings never get a number format. An empty cell
is formatted like its column, so typing into a gap does not reveal a chequerboard.

**What a cell cannot hold is refused, not converted.** Rules shared by every workbook writer live in
`_spreadsheet.py`. A whole number past 2**53 - 1 (the largest a double holds exactly, with its
neighbour still distinct) is refused, not rounded; cast it upstream where the next reader can see it.
Time, Duration, Decimal, lists, arrays, binary, nested records and zone-aware timestamps are refused:
each has a plausible-looking wrong answer in a cell. Text over 32,767 characters would be cut short;
more than 1,048,575 data rows would be truncated, the worst outcome for a delivered total.
Not-a-number and infinity would show as a blank, as if no figure were there. Every frame is checked
before the workbook opens, so a refusal about the last tab leaves no half-written pack.

**Text starting with `=` stays text.** openpyxl stores it as a formula, so `=HYPERLINK(...)` in free
text would run on the reader's machine. The cell is forced back to text with a quote prefix.

**Layout never touches a figure.** `widths`, `fit_widths`, `wrap`, `table` and `header` run after the
cells are written and only set fonts, widths, alignment and tables; a test fails if any of them
changes a value or a number format. `fit_widths` measures a value as shown (1234567.0 under
`#,##0.00` is `1,234,567.00`), because a column fitted to the stored digits shows `####`. A fitted
column is capped at 60 characters so a paragraph does not make a column hundreds wide; a stated width
goes past it. Headings are measured at their font size, plus room for a table's filter button.

**Tables.** A table's name is the one given, or the tab name with unusable characters turned into
underscores. Two tables of one name are refused ignoring case, as a spreadsheet compares them, and so
is a name the template already uses on a tab this step leaves alone. A port with no rows gets a
table over its headings and one empty row, the smallest a spreadsheet accepts.

**The same rows give the same bytes.** openpyxl stamps the moment of saving into the workbook's
properties and onto every part of the zip file an `.xlsx` is. So a rerun on the same data wrote a
different file, and nobody could tell a changed figure from a changed timestamp. The workbook is
saved into memory, then each part is written again at one fixed time (1980-01-01, the earliest a
zip records), without the "modified" stamp. A new workbook records no creation time; a workbook
from a template keeps the template's own, which does not change between runs.

**Styles are picked by a true/false column, never by a value.** A total row is bold because the flow
says so in a column (`is_total`), not because a cell reads "Total": a renamed label would quietly
lose its style. The column only picks rows and is not written. A null is not true, as in `filter`.
A cell style beats a row style, a column rule beats a type rule, and a rule with `when` beats one
without: stated precedences, not guesses. Two rules on the same cells that set one property two
ways are a guess only on a row where both are true. Refusing every such pair from the configuration
blocked a real output, a verdict green where `is_pass` and red where `is_fail`, which are never both
true. So the pair is refused from the configuration only when one column picks both rules, and
otherwise the rows are checked before the workbook is written, and a row where both are true stops
the run, named.

**`omit_when_empty` is a choice, off by default.** The owner's ruling of 2026-09-11 stands: an empty
port writes a tab of headings, never no tab, because a missing tab reads as a broken report. Some
deliverables want the tab gone instead (a partner with no payments this month), so the owner agreed
a per-tab setting (2026-12-01). A template tab of that name is removed, not kept with last month's
figures. A workbook cannot have no tabs, so the only tab of a workbook with no template refuses it.

**A pack is planned before it is written.** One sheet entry can be many tabs (`sheet_name_from`)
and one step many workbooks (`file_name_from`, now over several sheet entries). Every workbook and
tab is worked out first, with every name checked, and only then is anything opened or written, so a
bad name in the last workbook leaves no first workbook behind. Tab names are compared ignoring
capitals, as a workbook compares them. A value missing from one port gives that workbook's tab no
rows, which `allow_empty` or `omit_when_empty` must allow: a workbook missing a tab another workbook
has is the kind of difference a reader does not see.

**Title rows and notes tabs carry text, not figures.** A title row's style is one of five names (h1,
h2, body, note, warn) rather than a free style, so every pack's titles look alike. A notes tab takes
its paragraphs from a port, so a cover page can say what the run did, and refuses every table
setting, since it has no table. Text starting with `=` stays text in both.

**Blocks carry their own table settings.** The first sketch let a block inherit the tab's formats
and styles. Then a rule naming a column one table has and another lacks is either refused for the
table that lacks it, which blocks a sensible configuration, or skipped there, which is the quiet
kind of failure this library refuses. So a block states its own formats, header and styles, checked
against its own port; only the font is the tab's. Where tables share a sheet column, the wider width
wins, so neither shows '####'. A sheet entry's own port stays its first table, so every tab still has
one port that answers for it, and its emptiness rules are the ones that leave a tab out.

**Overlaps are refused, not drawn over.** A block placed at a cell can land on rows a growing table
reaches next month. Every title row, fixed cell, band and table is a box on the tab, and two boxes
sharing a cell stop the run before anything is written. Row counts decide some of these, so it is
checked when the rows arrive.

**Formulas are written by the library and checked against the flow.** A reader wants to click a
figure and see how it was reached, so a workbook carries formulas, not only values. But a formula
is worked out again by the spreadsheet, and if it disagrees with the flow the workbook shows a
different figure from the run. So the owner ruled (2026-12-01): formulas are written in the
expression language, which the library turns into the spreadsheet's formula and works out itself on
the rows written; a formula giving another figure stops the run. Free-text spreadsheet formulas
were turned down: checking them needs a spreadsheet engine, and a typed formula can call any
function, including ones that reach the internet. Only what a spreadsheet works out the same way is
allowed: numbers, columns, + - * /, round (the language's round already follows the spreadsheet's,
to 15 significant digits), abs, least and greatest. An empty cell is refused because a spreadsheet
counts it as 0. 'sum_from' matches text ignoring capitals, as SUMIFS does, and refuses keys a
spreadsheet would read as a pattern. The flow's figure is saved in each formula cell, written into the
file's XML after openpyxl saves it, because openpyxl keeps a formula or a value, never both.

**Journals and summaries need formulas whose shape comes from rows.** The first formula kinds covered
a total and a same-row sum. A journal can have many lines, each a different sum of lookups across
several tabs with criteria that change line by line, and a summary may turn measures into rows and
periods into columns. The owner asked that such workbooks render (2026-12-01). So 'terms'
reads a port of terms, one row per term, 'across' matches a cell's column heading, 'refs' names a
cell of another table (a rate, a total), and 'row_total' sums across a row. The rows give values
only: which table, which column and which criteria; the shape of each formula (a signed sum of
SUMIFS, some times a rate) is fixed by the library, so no formula text comes from data. Every kind
keeps the check against the flow's figure. A line's text is flattened, -(t1)-(t2-(t3)) written
-t1-t2+t3: the same value, and the readers check the value and the SUMIFS inside, not the brackets.

**Text functions are allowed where a spreadsheet counts the same way** (owner, 2026-12-01). len, left,
right and concat are written LEN, LEFT, RIGHT and &. Three cases differ, and each is refused rather
than written: a negative count (the language reads it as SQL does, all but that many; LEFT refuses
it), a character past U+FFFF under a counting function (a spreadsheet counts UTF-16 units, so an emoji
is two), and text such as _x0041_, which the file format reads back as one character. Text sits only
inside these four functions: a bare text cell in a formula shows 0 when it is empty.

**A weighted average over weights that add up to 0 may be blank** (owner, 2026-12-01). A share of
revenue in a quarter with no revenue has no figure. 'zero_weight: blank' writes =IF(<weights>=0,"",...)
on just those cells, so the others read as before, and asks the flow for an empty figure there: a
figure would be a number the workbook does not show.

**A total row under a table is a block and 'sum_of'** (owner, 2026-12-01). The flow works out the
total, so it stays a figure a run can explain; the block puts it one blank row under the table; and
'sum_of' makes its cell =SUM over the table's column, checked against that figure. No new layout
setting was needed.

**A width is what the reader sees.** A spreadsheet stores a column's width with a few pixels of
padding, so a column stored as 14 shows 13.29 characters. openpyxl writes the number it is given;
xlsxwriter and pandas add the padding. Compared with a workbook pandas wrote, every column came out
about five pixels narrower. A stated or fitted width now counts the characters shown, and the padding
is added when it is stored: 14 is stored as 14.71, as those libraries store it.

**Tab names are refused, not repaired.** People write dates with slashes and headings with colons
into tab names. Renaming quietly delivers a tab nobody can find under the name the flow uses.

### Filling a template tab

Partners send fixed templates whose tabs hold their own cells, formulas, pictures, conditional
formats, dropdowns and pivots around the rows a flow writes. Replacing such a tab whole loses all of
that, so the owner approved filling it in place (2026-12-01): `template_tab: fill`, with `clear`
naming the ranges whose values go first. He did not approve patching single cells of an existing
file; the template is still only read, and each run builds the workbook from it again.

The workbook is read and written again by openpyxl, not copied byte for byte. Measured on version
3.1.5, a tab keeps its cells, styles, merged ranges, pictures (with Pillow, which reportlab already
brings), charts, comments, conditional formats, data validations, filters, hyperlinks, protection,
tables, page setup and defined names. It loses text boxes and shapes, form controls, anything in the
tab's extension block (sparklines, newer data bars, dropdowns reading another tab), header and footer
pictures, a background picture, switched-off error warnings, a saved sort, the metadata that makes a
formula spill, and the printer driver's own settings. On a tab to fill each of these but the last is
refused by name, since a fill promises to keep the tab; the printer settings are not something a
reader sees, and the page setup itself is kept. A replaced or kept tab is not checked, as before.
A saved sort is lost only when it is written on the tab itself; one saved inside the tab's filter
dropdowns is read and written again with the filter, so it is kept and not refused.

Reading a large template is most of the time a fill takes. The checks before a run writes anything
read it once; writing it reads it once more, and the checks made again just before writing use that
copy rather than a third. The tab's cells are searched as text for a spilling formula or a picture
in a cell, and only the rest of the tab is read as XML: reading every cell as XML was the slowest
part of the checks.

A written cell keeps the template's style, because that is the point of a fixed template. The one
exception is a date written into a General cell: left alone it would show a count of days.

A ref to a template cell is checked against the figure the template saved there. A cell holding a
formula is refused, because its saved figure may come from last run's rows; once
`template_values_only` writes it as that figure, the formula and the check agree, so it is allowed.

**A large tab is streamed, and gives the same cells.** The normal writer holds every cell of the
workbook in memory before saving, several hundred bytes each, so a tab of a million rows needs
gigabytes. 'streaming: true' (owner ruling, 2026-12-01) writes through openpyxl's write-only mode, a
slice of rows at a time. To keep one set of styling rules, the streamed writer does not restate
them: a data row's look depends only on its 'when' columns, so the normal writer's own code styles
one scratch row per different set of 'when' values, on a scratch tab of the same workbook, and each
row takes the look of its set. Headings and title rows are copied from the scratch tab; widths,
filter and table ranges are worked out from the real rows. A test writes the same rows both ways and
compares every cell. What needs the whole tab, other rows or other tabs (a template, blocks, fixed
cells, header bands, notes and fields tabs, every formula but 'value', refs) is refused rather than
approximated. The saved file is rewritten part by part, so its bytes are as stable as the normal
writer's. 'overflow' carries rows past the most a tab holds on to numbered tabs, each laid out like
the first, rather than refusing the run or cutting rows.

### A template's pivot rows are never read

A pivot cache keeps a copy of every row it last read, in its own part of the file. In a large
template those parts can be bigger than the rest of the workbook together. openpyxl turns each saved
row into Python objects, and does so again for every tab. On one real template of six tabs and four
caches, opening it was 93% of a run of half an hour, nearly all of it reading those rows. The step
never uses them: a pivot on a rewritten tab is worked out again when the file opens, and any other
pivot keeps the rows it had.

So openpyxl reads a copy of the template in memory in which each cache's rows part holds no rows. The
links and content types stay as they were, so openpyxl reads every cache as before. Each cache is then
given an object standing for its rows, found by the same link openpyxl followed. When the workbook is
saved, that object copies the rows part from the template byte for byte, under the name the saved
cache links to. openpyxl numbers the caches afresh when it saves, so that name can differ from the
template's. A test writes every pivot case both ways, the rows read and not, and compares every part.
On a synthetic template of the same shape (six tabs, four caches of 100,000 rows each) a fill went
from 183 seconds to 17.

Two faults of openpyxl's own were found on the way, and both are corrected when a template is opened.
It links a cache to its rows before it numbers them, so in a workbook of several caches every cache
was linked to the first one's rows. And it reads the caches again for each tab, so two tabs' pivots
on one cache held two equal copies; it then linked the second pivot to whichever cache it saved
first. The rows object names itself after its own cache, and every pivot on one cache now holds that
one cache.

A template is also read fewer times. The checks before anything is written open it once, and read the
values a spreadsheet saved in it once, for every workbook they check. Writing opens it once for each
workbook, and reads the saved values once for all of them. With one workbook per value, the template
opened to check tab names before any file is removed is the one the first workbook is written into.

### Repairing pivot caches saved by openpyxl

The first of those faults is in every workbook of several caches that openpyxl saved: this library
before 0.20.3, and any script that opens a workbook in openpyxl and saves it. One consumer found it
in 120 of 135 workbooks. `dantron-etl repair-pivots` mends them. It is a command, not a tool: it
mends files a pipeline has already written, and it reshapes no data.

The fault is in the links alone. Each cache's own rows are still in the file, numbered like the
cache, so the repair changes only the Target of each wrong link, character for character, and adds
a content type only if one is missing. It never goes through openpyxl, since openpyxl's own save is
what broke the file. Every other entry of the zip is copied unchanged, in its place, with its
compression.

It never guesses which rows are a cache's own. The part numbered like the cache must hold as many
rows as the cache's recordCount, each with one value per field the cache holds (a field with
databaseField="0", a date grouping or a calculated field, holds none). When it does not, the one
part that fits is used. When none fits, or two could, the file is refused and left alone. So is a
cache that links, alone, to rows that fit while the part numbered like it fits too: either could be
right. Refreshing in Excel mends any of those.

The repaired copy is written beside its target, checked (the same entries in the same order, every
one but the edited ones with the same checksum and size, and every cache now on rows of its own),
and only then renamed into place.

### Parts of rows that are copies of one another

0.20.4 matched a cache to a part of rows by its shape: as many rows as the cache says, one value
per field. In the files where openpyxl wrote the first cache's rows into every part, each part is a
byte-for-byte copy of the first. A later cache with the same number of rows and fields as the first
fitted its copy, was relinked to it, and its pivot showed the first cache's figures. Nothing in a
copy says which cache it belongs to, so its shape cannot be trusted.

So when two or more parts of rows hold the same bytes, only the lowest-numbered of them may be
matched, and only to the cache numbered like it, if it fits. Any other cache that only a copy fits
has no rows that can be told to be its own. Without `--rebuild-on-open` the file is refused, naming
the copies, and listed as "cannot be repaired without --rebuild-on-open" when every such cache reads
a tab of the workbook. With the flag, those caches are rebuilt from their tabs.

Two caches can truly hold the same rows: the same range, the same fields. They are refused or
rebuilt the same way. That is safe: rebuilding from the tab gives the same rows. The parts that
might be copies are picked out by the zip's checksum and size, and only those are read and compared
in full. A file whose parts of rows all differ is repaired exactly as 0.20.4 repaired it.

### Rebuilding a cache whose rows are gone

Some files are past relinking. openpyxl's save wrote the first cache's rows into every part of rows,
so the other caches' rows are not in the file at all. One consumer found 37 such files among 3,319:
four caches with four identical parts, or two caches where no part fits the second. Refusing them
is right, since there is nothing to link to. `--rebuild-on-open` mends them a different way: such a
cache is told to keep no rows and to be worked out again from its tab when the file is opened. It
is opt-in because, until a spreadsheet opens the file and refreshes it, the pivot's cells keep their
last values. A program that reads the file without a spreadsheet sees those, and they may be wrong.

The change is the one a spreadsheet makes when "save source data with file" is turned off. On the
definition's opening tag, saveData="0" and refreshOnLoad="1" are set and r:id, its link to rows, is
taken out. The rows link is removed from the definition's links part, and that part is left out
when nothing else is in it. A part of rows is left out, with its content type, only when no link in
the file reaches it any more: shape A's copies go, while shape B's first part stays, because the
first cache still reads it. A part of rows with links of its own is kept as it is. cacheFields,
their sharedItems and fieldGroup, and the pivot tables keep their bytes: the pivot's layout and its
grouping are still described, and a refresh fills them again.

recordCount is kept. The standard (ECMA-376 Part 1, 18.10.1.67) makes it optional and says only
that it is the number of records in the cache; it ties it neither to saveData nor to the rows part.
Excel's own description of the same field, in its binary format (MS-XLSB 2.4.168, cRecords), says
that when the records are not saved the value is undefined and must be ignored. Microsoft's notes
on the standard (MS-OI29500 2.1.782) require r:id only when saveData is 1. openpyxl writes a cache
that keeps no rows the same way: saveData="0", refreshOnLoad="1", recordCount kept, no r:id, no
links part, no content type for rows. A test makes such a cache in openpyxl and compares. Keeping
recordCount means one fewer edit, and a refresh writes it again.

Only a cache whose source is in the same workbook can be rebuilt: cacheSource type="worksheet"
with a worksheetSource naming a tab of the workbook, or a name defined in it. A connection, a
consolidation, a range in another workbook (a worksheetSource with an r:id), a tab or name that is
not there, or a name that refers to another workbook refuses the whole file, naming the cache and
its source. A refresh of such a cache would fail or read something this file cannot vouch for.

The flag never loosens the other refusals. A file where a cache's rows could be in two places, or
where two caches would share one part, is still refused untouched: one of those caches does have
rows in the file, and rebuilding it would throw away rows that a refresh might not give back the
same. The check before the rename adds, for each rebuilt cache: saveData="0", refreshOnLoad="1", no
r:id, no link to rows, and a source tab or name that is still in the copy; and no link in the copy
reaches a part it left out.

### One long tab streamed beside tabs built in memory

A real pack is rarely one plain tab. It is a cover of notes, a tab of blocks, and one tab of a quarter
of a million lines. Streaming the whole workbook refuses the first two, so before 0.20.1 such a pack
was built wholly in memory: an hour and several gigabytes a quarter. 'streaming: true' on one sheet
entry streams that tab alone.

openpyxl keeps a workbook either in memory or write-only, never both. Its write-only sheet, though,
is a sheet object of its own, which writes its rows to a temporary file as they come. So the step
builds the workbook in memory as usual, and puts a write-only sheet where the streamed tab goes, in
the place of an empty tab made the usual way (so a template tab of that name is replaced in its place,
and refused without 'overwrite'). The streamed tab's looks are worked out on a scratch tab of the
same workbook, so every style it uses is one of that workbook's own styles: there is nothing to merge.

Splicing a separately written sheet into the saved zip, the other way considered, would have meant
merging two style tables and renumbering every cell's style, and rewriting the relationships and
content types by hand. Letting openpyxl save both kinds of sheet keeps all of that in one place. Its
writer asks the workbook, not the sheet, whether a sheet is write-only, so the step saves with a
writer that asks the sheet. The saved file is then rewritten part by part, as a streamed workbook's
is: the streamed tab's part is copied a piece at a time with its formula figures filled in, and each
tab built in memory gets its figures as the normal writer gives them.

A formula on another tab may read the streamed table: its range is known from the rows, which the
flow holds anyway. A table whose tab has 'overflow' is refused to such a formula, since its rows may
run on to tabs no single range covers. Most kinds name the table by its port, which the settings show,
so they are refused at load. 'terms' names the tab in a value of its own port, so a terms row naming
that tab is refused once the rows are known, still before any file is written. 0.20.1 compared the
name of the terms' column with the tab's, never refused, and wrote a SUM over the first tab only.
'overflow' is refused with a template, whose tabs could take a
new tab's name. A test writes every streaming case both ways and compares every cell.

### One tab from different ports in different workbooks

One step may write workbooks of two kinds, where a tab of the same name holds different columns:
'Lines' from one port in kind-A files and from another in kind-B files. Two sheet entries naming one
tab were refused, since in one workbook one frame would be lost. With 'omit_when_empty: true' on both,
an entry with no rows in a workbook leaves the tab out there, so the tab is the other entry's. That is
the one case allowed. A workbook where both have rows is refused, naming both ports, before anything
is written; one where neither has rows gets no tab of that name.

The tab takes the first entry's place among the tabs, whichever entry fills it, so the tab order of
every workbook can be read from the file. The entries must agree on 'first'. A tab named from the
rows ('sheet_name_from', 'sheet_name_from_port') or filled into a template is not shared: its name or
its cells are not the entry's alone to decide.

## filter

**Two output ports, nothing dropped.** A filter that kept only matching rows would turn the rest into
something a reader rebuilds later with an anti join, if they remember. Every row goes to exactly one
of `true` or `false`, so `true.height + false.height == rows.height` always.

**A null condition goes to `false` by default.** A comparison with a null is null, as in SQL, and
SQL's WHERE drops it. `nulls: include` sends it to `true`. There is no third port for null rows: the
split is one step away (`[column] is null` on `false`), and a third output would put an almost
always empty edge on every flow.

**The setting values are `exclude` and `include`, not `false` and `true`.** YAML turns an unquoted
`true` into a boolean, so `nulls: true` would be refused with a type error unrelated to what was meant.

**A condition must give true or false, checked on its type.** `[amount]` on a number column is a
valid expression but not a condition; polars would fail with a type error from a library the author
never heard of. A bare true/false column is a valid condition, because filtering on a status flag is
a real use.

## limit_rows

**Two output ports.** A tool that quietly discards rows is how a report shows the top 500 of
something while reading as if it showed everything. The rest leave by `dropped`, with the input's
columns exactly. Put back together, the two ports are the input, in order.

**It never sorts.** "Top N" elsewhere usually means a sort then a limit, built into one tool. Here
the sort is its own step in front, where its options are written down.

**`count: 0` is allowed.** Keeping none is a real setting, and a count that comes from a parameter
should behave like a limit when it reaches zero, not stop the run. Nothing is lost: every row goes
to `dropped`. A negative count is refused, quoting the number (to expose an off-by-one upstream) and
naming 0 as the way to keep none.

**`count` is a whole number with no default.** A plain number would accept 2.5 and leave the tool to
round it, a policy nobody wrote down. A default of, say, 1,000 would truncate a frame silently, the
very failure the second port exists to prevent.

## select_columns

**Its own step.** Carrying every column a flow ever read makes every later step harder to read.
Narrowing to what is needed, or dropping what has served its purpose, is common enough to be a step
of its own. Both directions share one setting list and an `action`.

**Order follows the list under `keep`.** The list doubles as a reordering. Under `drop` there is no
list of survivors to follow, so they keep the frame's order.

**An entry that matches nothing is refused, wildcard included.** A wildcard that silently added zero
columns would be a whitelist failing open: the schema moved under a configuration written for an
older one, and the author needs to hear which entry stopped matching.

**Only `*` is a wildcard; matching is case sensitive.** A header copied from a spreadsheet, such as
`Total [CAD]`, must select itself and nothing else, so brackets and `?` are literal. An entry equal to
a column's name selects that column even if it contains `*`.

## rename_columns

**Why it exists.** Without it, a rename is a formula that copies the column under a new name plus a
select that drops the old one. The copy is appended, so the column moves to the end of the frame,
and anything reading columns by position gets a different frame without being told. Keeping the
renamed column where it was is the reason for the tool.

**Renames are applied together.** The list is one mapping over the input's columns, not a sequence,
so `code -> region` beside `region -> code` swaps the names, and `code -> region` beside
`region -> territory` needs no temporary name. Applied one at a time, the pairs would either fail
with a duplicate-column error from polars or end with two columns under one name.

**A collision is refused, but a name freed in the same step is not a collision.** Writing over a
column that stays loses it silently, so it is refused by name. The check must still allow the swap.

**A rename that changes nothing is refused.** A rename to the same name, a blank name, a name of
only spaces: each reads as an instruction and is not one. The usual cause is a configuration edited
halfway, and saying so beats agreeing quietly. Every refusal comes from the configuration and the
column names, never from a row, so an empty frame is refused the same way.

## sort

**Each key has its own direction and null placement.** One list can say "zone ascending with nulls
first, then amount descending with nulls last". A tool that applied one direction to every key would
look right on the single-key configuration everyone writes first and be wrong on the second key of
the next one.

**The sort is stable, and enforced.** Rows that tie on every key keep their arrival order. Other
tools build on that: record_id numbers rows after a sort, and an unstable sort would make the numbers
depend on how polars laid out the rows, so two runs could differ. polars' own `maintain_order` does
not hold in every case: when every key is null on every row and a key sorts descending, polars 1.38
reorders the rows (with one key, in reverse). So each row's arrival position is added as the last
key, ascending. The flag is kept too; it costs nothing and says what is meant.

**A setting written with no value is refused.** `direction:` with nothing after it arrives as null.
Treated as "not set", it would sort by a policy the author never chose.

**Defaults are applied by the tool.** The config template fills defaults only at the top level, so a
default declared inside a sort key would look as if it applied and never would.

**A repeated key is refused.** The second one can never decide anything: the first already ordered
every row it would look at.

## union

**Why it exists.** filter, remove_duplicates and join split a frame into ports; none puts two frames
back together. Without union, a flow that treats rows apart cannot carry them on as one, and a flow
reading the same thing from two sources runs every later step twice. The name stays `union` (owner,
stage 4) because it is Alteryx's word for stacking; the help says plainly that it keeps duplicates and
matches columns by name.

**A missing column is refused, not filled.** Filling it with nulls is the quiet version of a join that
lost half its rows: the frame has the expected shape and a column of nothing where the data was. A
flow that wants the column adds it with a formula, where it is written down.

**Column order may differ.** The same columns in a different order are the same data. Refusing them
would force a select_columns step whose only job is to please this tool.

**Types must agree, except an all-null column.** Text stacked onto a number turns money into text, and
whichever side was rewritten, it happened silently; the refusal names both types. A column of nothing
has no type to disagree with: null belongs to every type, and an empty branch is an ordinary frame.

**Exact columns of different places widen.** 1.5 at 1 place and 1.50 at 2 are the same value, and
adding zeros loses nothing, so they stack at the larger places. The tool widens them itself: the
engine's own stacking keeps the first side's places and rounds the second (1.2345 under 2 places
becomes 1.23). A value with so many digits before the point that the larger places cannot hold it is
refused by name. An exact column over a whole number stays refused, as Int32 over Int64 is: union
refuses every other type difference.

**Rows keep their order and nothing is de-duplicated.** All of `top`, then all of `bottom`. Stacking
is not judging; remove_duplicates reports what it removes.

## remove_duplicates

**Two output ports.** A step that only kept survivors would make the removed rows stop being data,
a count someone rebuilds later if they remember. So every row goes to `unique` or `duplicate`, and
`unique.height + duplicate.height == rows.height` always, the same rule filter follows.

**Sameness follows DISTINCT, not `=`.** Rows whose key is null are one group, matching polars and what
a later group_by would do. Reporting each null-keyed row as unique would leave exactly the rows this
tool exists to clean. join decides the other way because it follows `=`. A null is still not the empty
string: a text key made by filling nulls first would merge real blanks into the null group.

**No `by` means the whole row.** An empty list means the same. There is no `["all"]` placeholder; one
carried over from an older tool is refused as a missing column, by name.

**`keep` is `first` or `last`,** never a word YAML would turn into a boolean.

**Order is kept within each port.** polars' `unique` does not promise order, so the tool uses a per-row
mask (`is_first_distinct` / `is_last_distinct`) filtered in place, which keeps order and gives both
ports from one pass.

## record_id

**The numbering follows arrival order.** The tool sorts nothing and decides nothing, which is why it
is worth something only after a sort step: then the numbers follow an order someone wrote down. The
numbers are built from the frame's height alone, never from the data.

**The column is declared Int64.** A frame with no rows has nothing to infer a type from, and a column
typed Null would break the next join on the day an upstream filter matched nothing.

**A name already in use is refused.** The author of the step may not know every column of the frame;
a collision taken quietly destroys a column and reports success. There is no overwrite option.

**Overflow is refused twice.** A start outside Int64 is wrong whatever the frame, so it is refused
from the configuration. A start that fits but would pass the ceiling part way down depends on the row
count, so it is refused when the frame arrives; left alone it would wrap to large negative numbers.

## list_to_rows

**Why a tool.** Every other tool works on rows it is given, so a list typed for one run had to borrow
another table's rows: split the same text on each of them, then drop the copies and the borrowed
columns. A reader then saw 24 rows for one typed name. Starting a table is a change to the frame's
shape that no function and no pair of tools can make, which is what makes it a tool.

**Nothing typed is zero rows, not a refusal.** "No names this run" is a normal setting. The columns
are declared even with no rows, so a later join finds nothing rather than failing on a missing
column. The whole text being empty or spaces counts as nothing typed whatever `drop_blank` says,
because splitting `''` would otherwise give one empty item.

**Neither `text` nor `values` is refused.** A rule left blank in a settings file arrives as null, the
same as a field never written. The tool cannot tell the two apart, and treating a forgotten field as
"nothing typed" would give zero rows and a clean run: the quiet failure this library refuses. So both
are refused, and the message says to write `''` or `[]`.

**Items in `values` must be text.** A date or number turned into text here would be spelled one way
by YAML and another by the author. Refusing it keeps the conversion in a `cast_columns` step someone
can read.

**`separator` has no default in the template.** It is refused alongside `values`, which can only be
told from a separator the author wrote if nothing fills it in. Left out, it means `;`.

## formula

**A list of `{name, value, replace}` entries, not one `[out] = expr` string.** A single string would
pack the output name, the expression and the number of columns into one opaque value. A real step
often writes several columns, so the setting is an ordered list.

**Every expression reads the input as it arrived.** This matches polars' `with_columns`, which works
out every expression against the frame before any of them ran. A second value that needs the first
goes in a second formula step, which shows the dependency in the flow instead of hiding it in the
order of a list. One `with_columns` call also keeps a replaced column in its place: polars keeps a
name already in the frame where it was and appends only new names. A client flow depends on this
behaviour (finding E-11), so it is kept and documented.

**Division by zero stops the run** (owner's ruling 2026-11-18, finding C-02). Left to polars it gives
infinity, or not-a-number for 0/0, which a later filter reads as larger than every number. The step
names the field, the expression, the divisor and some of the rows. A null divisor is not zero: the
division gives null. A flow that expects zeros guards with case_when first.

## case_when

**Order decides.** A single condition is formula's job. case_when exists for several cases that can
overlap, such as "superseded" checked before "amount is missing" though a superseded row may also lack
an amount. Cases are read in the order written and the first one a row meets wins. Nothing rewrites
that into an order-free form: an overlapping list has exactly one correct reading, the author's.

**A null condition falls through.** A comparison with a missing value is null, not false, as in SQL.
Such a row is not a match for that case and moves on, ending at `otherwise` or null.

**Every value must be the same kind.** polars would turn a number or a true/false into text the moment
it sits beside text, silently, giving a column of plausible strings. So text, number, date and
true/false must agree, checked before any row runs and naming the branch. Null fits every kind. Whole
and decimal numbers count as one kind because polars mixes them correctly.

**`replace` follows formula.** Without it, a name already on the frame is refused: overwriting a
column a later step reads is a wrong answer with no failure. With it and no such column, it is refused
too: the flag claims a column to repair, and a misspelling would write a new one. A replaced column
stays in place, and the cases read its old values, which is what blank-to-null and status-collapsing
steps need. Every row is rewritten, so a row no case reached gets `otherwise` or null.

**Division by zero is checked where it is used** (owner's ruling C-02, applied as SQL's CASE). A case's
condition is checked on rows no earlier case took, its value on the rows it takes, `otherwise` on rows
no case took. So a case that catches the zero rows first guards a later division.

## assert_rows

**One output port.** A second port for the failing rows could never be read: when the check fails the
run stops, and when it passes the port is empty. So the failing rows go in the message. A flow that
wants them as data uses filter.

**A failed check is a `DataError`.** The reader's next move is to look at the data, not the flow file
or the run.

**An empty frame fails by default.** Every row of an empty frame meets every condition, which is the
silence a filter that matched nothing leaves behind, the most common failure these checks exist to
catch. `allow_empty` says in writing that a branch may be empty.

**A null result always fails.** filter has a `nulls` setting because both choices are valid when
selecting rows. For a rule that must hold, "could not tell" is never a pass, and a setting to allow it
would exist only to silence the check.

## cast_columns

**A type is stated by someone who knows.** A CSV has no types; an old database column holds digits as
text; two branches about to be stacked disagree because one only saw whole numbers. The fix is the
same each time: say what the column is.

**A step, not a setting on other tools.** It could have been a field on union, read_table and
read_excel, written four times and drifting apart. As a step it serves all of them, and a type change
becomes a box on the canvas with a `why` beside it.

**A value that will not convert stops the run by default.** Making it null by default gives a frame
that looks right and is not: the column has the right type, the row is there, and the value is gone.
The refusal is a `DataError` (the values stopped it, not the configuration) naming the column, the
type and the rows. Owner's ruling (2026-11-18, finding E-01): a decimal becomes a whole number only
when it already is one, because polars would cut 1.99 to 1 silently.

**A `Decimal` is converted by the library, not the engine.** The engine rounds half to even wherever
it narrows, so `cast_columns` converts through the helpers in `column_types`, which convert a value
exactly or mark it (core.md#exact-conversions). A value that does not fit is one that will not
convert: the same refusal, or under `set_null` the same count and mark. Going back to `Float64` it
reads the digits, because the engine's own conversion can miss the nearest double by one step.

**`set_null` reports and marks.** It suits a large messy source, where three bad values in 46,000
should not stop a nightly build. It counts the failures out of the total and their share, which makes
the step a warning, so the fact travels into the log and onto the canvas. The count is taken before
the values are replaced, because afterwards a failed value and an original null look the same. Each
emptied row also gets a status mark naming the column and quoting the value: a count alone cannot tell
a lost figure from a name that was never a figure. A blank gets no mark. The value is spelled
`set_null` because an unquoted `null` in YAML is no value at all.

**A cast to the type already there is refused.** It does nothing, and the usual cause is a
configuration edited halfway.

**Text is not cast to true/false.** Sources spell it many ways (true, T, Y, 1); case_when decides that
in the open.

**A zone-aware timestamp needs `in_zone` to become a Date** (owner's ruling 2026-11-18, finding E-02).
The day depends on the zone, so there is no default; the migration wrote `UTC` into the client steps
that needed it.

## date_diff

**The count is usually a divisor.** An amount billed for a period is divided by the number of units
in it. A count one too many understates every unit and one too few overstates it, and neither shows:
the result still looks like a figure. So nothing about the count is left to a default.

**`counting` is required** (stage 4 rename, finding A-05/A-23). `inclusive` counts the unit each end
falls in and is never zero; `elapsed` counts completed units only and is one less in size in both
directions, like SQL's DATEDIFF and Excel's subtraction. A default would choose every divisor silently.

**A month counts when the end's day reaches the start's.** 31 January to 28 February is one month;
1 January to 31 December, inclusive, is twelve.

**A backwards range counts negative.** Which end was mistyped is a judgement for a repair step, not for
this tool. A missing date gives null, never zero, for every unit and counting.

**A zone-aware timestamp needs `in_zone`** (owner's ruling E-02). The day depends on the zone.

**One counting function.** date_diff and the expression functions `months_between` and `days_between`
call the same `count_between`, so a tool and a formula cannot disagree.

## assemble_date

**Why it exists.** A date often arrives as parts an earlier step pulled apart: a year, a month, and
often no day, because a period that names a month never stated one. Everything that compares, sorts or
counts dates downstream needs a real date built from the parts the source named.

**The day defaults to 1**, the only day every month has, so the default never depends on the month's
length. The month's end is written down instead: `day: '31'` with `on_invalid: clamp` resolves per row
to that month's last day.

**`on_invalid` covers only a day the month is too short for.** A month outside 1-12, a year no date can
hold, and text that is not digits are refused under every setting, because none of them is a short
month. A null part gives a null date under every setting, `error` included: missing data and
impossible data deserve different answers, and failing a run over rows nobody filled in helps no one.

**Months are numbers.** A source's spellings of month names are a policy for a rule list a reviewer can
see, not something to guess.

**Digits are checked, not cast.** polars' lenient cast reads `'+5'` as 5.

**One build function.** assemble_date and the expression function `make_date` share `date_or_null`.
assemble_date stays a tool beside `make_date` (finding E-19).

## expand_date_range

**Both ends are included, per period.** January to December is twelve rows. The period holding the
start counts however far into it the start falls, and so does the period holding the end, because an
end written as a month's last day is by far the commonest spelling, and dropping that month would lose
a whole period's money from every row. The same day at both ends is one row.

**A backwards range goes to `unexpanded`, judged on the dates.** An end before its start is real data
(a mistyped year, a swapped day and month), and the fix belongs in a repair step where it can be
reviewed. Two ends in the same month the wrong way round are backwards too: month arithmetic alone
would give them one plausible period, the exact shape a swapped day and month makes. This agrees with
date_diff's negative count on the same row.

**A row that cannot be expanded never vanishes and never gets a null period.** The obvious
implementation explodes an empty list into one row with a null period. That is worse than dropping
it: it looks like a schedule row, carries the row's whole figure, and sits in a report as a period that
does not exist. `unexpanded` has exactly the input's columns, with no reason column, so it stays
union-compatible; the reason is one condition away downstream.

**Only `month`.** Every other unit brings its own question (what is a partial week or year worth?) that
nothing has asked yet, and an allowed value with no tests behind it is worse than a short list.

**A zone-aware timestamp needs `in_zone`** (owner's ruling E-02). Timestamps become calendar dates
first, as in date_diff.

## normalize_text

**It exists to make a join key.** The join is only as good as the key, so the key must come out the
same whichever side of a join, and whenever, the step runs.

**`operations` chooses; `OPERATION_ORDER` orders.** The clean-ups enable each other: folding accents
lets `SARL` be recognised as the suffix `sarl`, and removing punctuation lets `Ltd.` be recognised as
`ltd`. A caller-chosen order could run an enabling step after the one it enables, and the step would
stop being idempotent: running it twice would give a different key from running it once.
Whitespace collapsing runs last because removing a suffix leaves the space before it. Listing an
operation twice is refused: it shows the list was read as a sequence.

**Suffix words are configuration.** A jurisdiction's company suffixes are not this library's to know.
Stripping repeats until a pass changes nothing, which also keeps it idempotent; a cap of 64 passes is a
safety margin only.

**Accents use NFKD.** It splits an accented letter into letter plus mark, and the mark is removed. As a
compatibility decomposition it also turns full-width and ligature spellings into plain letters, with
nothing transliterated.

**Punctuation is deleted, not spaced.** `A.B.C.` meets `ABC`, and a curly apostrophe meets a straight
one. Whitespace means any Unicode space, because a name pasted from a spreadsheet often carries a
non-breaking space.

**A key that cleans to nothing is null.** A column of empty strings would join every unusable name to
every other one.

## regex_extract_groups

**Why a tool, when `regex_extract()` exists.** One group is `regex_extract()` in an expression. A
pattern with several named groups gives several columns from one pass and one decision per row: a row
that does not match is null in every group, never in some. A half-matched pattern does not leave half
its groups filled. A group the pattern makes optional can still be null on a match.

**Column names come from the pattern.** Two places to write the same names are two places for them to
disagree. The names are read from polars, which runs the pattern, not from Python's `re`, because the
two disagree on some patterns (look-behind is the case that decides it).

**Groups are text.** Guessing a type would make a column's type depend on which rows arrived.

**`position_column`** exists for flows that try several patterns and keep whichever matched first in
the text: "first stated" is usually what a reader means, since a line names the term it bills before
any other. The offset counts bytes (polars' `str.find`), so on non-ASCII text it is larger than a
character count. Comparing two offsets is always right; slicing text with one is not.

**`all_matches` uses Python per distinct text.** polars can list every match but not every match's
groups. Cutting each match out and reading it alone gives wrong groups when the pattern looks at the
text beside the match, as `\b` and `\B` do. So each distinct text is searched once with
`re.finditer`, a known exception to whole-column work. polars' list of whole matches checks Python's,
and a text where they differ is refused; a pattern that can match empty text is the usual cause.
`match_number_column` is required, because without it two rows from one text cannot be told apart.
`position_column` is refused, because one offset cannot describe several matches.

## match_one_to_one

**Why a tool.** Whether a candidate is still open depends on which candidates were accepted before
it. A join and a filter cannot say that.

**The walk order is total.** `priority` columns first, each in its own direction like sort, missing
values last; then the left key and the right key, ascending. No two candidates are ever in an undecided
order, so the result does not depend on arrival order. Both ports come out in walk order.

**Two ports, like filter.** Every input row leaves on exactly one of `accepted` or `rejected`, with all
its columns.

**A missing key pairs with nothing,** as join follows SQL's `=`. Such a row is rejected and takes no
key.

**`ties: refuse`.** The walk stops at each candidate whose keys are both free and looks for a rival:
another candidate sharing a key, equal on every priority column, and still available (neither key
taken or refused). Two nulls count as equal here, and the key tie-break never counts as a difference. A
key with a rival is refused: it stays unmatched and every candidate naming it is rejected. A refusal
never takes the key on the other side.

**The walk runs on whole columns, in rounds.** Each round decides at once every open candidate whose
outcome no earlier open candidate can change. Under `first`, that is a candidate that comes first for
both its keys. Under `refuse` it must also come before every open candidate that could change whether
its rivals are still available (everything one key away, and one key further). Two candidates decided
in the same round are never that close, so deciding them together gives the same answer as walking one
at a time. The best open candidate always qualifies, so each round decides at least one, and the number
of rounds grows with the longest chain of second choices, not with the row count.

**A polars trap.** Taking one window over another inside a single expression gave wrong answers, so the
first window ("near") is written to a column before the second ("reach") reads it. A regression test
pins that case.

## make_groups

**Why a tool.** Two records are in one group when any chain of pairs joins them. A fixed number of
joins cannot follow that: two joins follow a chain two links deep and lose the third. (Renamed from
`connected_components` in stage 4.)

**Named after the smallest record.** That name does not depend on the order of the pairs or on which
side of a pair a record sits, so the same pairs always give the same frame. Records compare by value
in their own type: 9 before 10, but text 'R-100' before 'R-20'.

**A null endpoint links nothing,** as join follows SQL's `=`. The other end of the row is still a
record. A pair of a record with itself is how a record with no links is listed.

**Types must match.** The number 2 and the text '2' are not the same record, so the tool refuses rather
than guess.
Two exact columns of different places are the exception, as in `union`: 1.50 and 1.5000 are one
record, widened to the larger places. A value too wide to widen is refused by name, never rounded.

**How it runs on whole columns.** Each distinct record gets a number: its position when sorted, so a
smaller number is a smaller record. In each round, every group touching a smaller group points at the
smallest such neighbour; then every record follows its pointers to the end by repeated doubling; then
the links are rewritten between the groups that remain. It always ends: a record only points at a
smaller number, so pointers never loop, and each round the larger end of every remaining link stops
being a group. On a single chain at least half the groups go each round, so 200,000 records in a chain
take at most 18 rounds.

## multi_row_formula

**Why a tool.** A fill-down or a running balance reads what the step wrote one row up, and formula
reads only the input. It is Alteryx's Multi-Row Formula, and SQL's LAG and LEAD over a window
partitioned by `group_by` in arrival order.

**Row references are syntax, read by this tool alone.** `[Row-1:amount]` is lifted by the scan like
any column name. This tool asks the scan which of those names are row references and adds one column
per reference before the expression is compiled, so the compiler, its type checks and its division
checks are formula's own. Every other tool reads the same brackets as a column of that whole name
and refuses it, as it did before. The runner's column check asks the tool which input columns its
expression reads (`column_references`), because an earlier row of a new output column is not on the
input.

**Without self-reference, all rows at once.** Each reference is the column shifted within its group.

**With self-reference, a window at a time until nothing changes.** Rows are taken in order of their
place in their group: every group's first row, then every group's second, and so on. Within a window
of places, the formula is worked out for every row at once, reading the values the last pass wrote,
and repeated until a pass changes nothing. Each row reads only rows above it, so there is one set of
values that a pass leaves unchanged, and it is the set a row-by-row walk gives. A pass also fixes at
least one more place for good, so it always ends. A fill-down settles in as many passes as the
longest run of blanks; 50,000 rows with a value every hundredth row take under a second. A running
balance in one long group needs a pass per row and is slow (about 45 seconds for 50,000 rows in one
group); across many groups it is quick (under a second for the same rows in 500 groups). The help
points a running balance at `running_total`, which is fast in every case.

**Refusals read the same as formula's.** A division by zero, an answer past 38 digits or a value
that does not convert is acted on only once every row has settled, so a divisor that is zero only
on a pass before the rows above it were final does not stop the step. The refusal then names every
row whose own calculation has no answer, in arrival order, with the input's own columns and not
the tool's `Row-1:...` columns, as formula would name them.

## cross_tab

**For series.** One row per key and period becomes one row per key with a column per period, which is
how a person reads a figure over time.

**Columns are sorted, as text.** A reader scans them across a page, so the order comes from the values,
not from arrival. The key column must already be text: turning a number or date into a heading is a
formatting choice with several right answers, and choosing one here would freeze it into every cross
tab. The formatting step runs in front.

**An empty cell is null, never zero.** "No rows for this key in this period" and "nothing was measured"
are the same fact; a zero is a figure someone measured, and once a made-up zero is in the frame nothing
later can tell it from a real one. polars counts no rows as 0 and sums no rows to 0, so each cell is
guarded. `sum` asks the stricter question "did a value land here", because a cell of only nulls also
sums to 0; group_by rules the same way. The cost: the column names come from data, so no later step can
name them to repair them. The honest fix would be one generic fill step, written once; until someone
asks, the gap stays open rather than being papered over here.

**A null or blank key stops the run.** Dropping those rows would delete their figures from the grid
silently. Giving them a column is worse: any name chosen ("unknown") is a name the data could also
carry, and would merge with it silently. Null and blank are one rule because different extracts write
the same missing period both ways. The fix belongs upstream, where an author decides to drop or label.

**A key value equal to a 'by' column's name is refused.** The name comes from the rows, so it can only
be checked once they are seen. Left alone one column would replace the other.

**The aggregates are group_by's set, imported.** Two lists drift, and a reader who learned one would
write a configuration the other refuses. Each aggregate has its own branch and an unknown one raises:
ending on `max` is how `first` once filled cells with maxima.

**`join_text`** works as in group_by and uses its default separator; one aggregate fills every cell, so
a separator setting would be one more field on a tool whose few fields are the point. `quantile` is
the exception that earns one: without `fraction` it has no answer at all, so `fraction` is a fifth
field, read by `quantile` only and refused beside anything else. A cell with rows
but no values is empty text; a cell with no rows stays null, a distinction group_by never has to make.

**`values_from` is always required**, even for `count`, because one aggregate fills every cell.

## unpivot

**Why it exists.** cross_tab turns long into wide, and there was no way back. A frame with one column
per period cannot be filtered, joined or grouped by period, because the period is a heading, not a
value. One step that turns the headings into a column puts them where every other tool can read them.

**No setting lists the columns to turn.** Every column is in `by` or turned; there is no third kind, so
such a list would say nothing new and could contradict `by`. Its obvious name would also be `on`, which
YAML reads as the boolean true (a trap that has cost this project twice). A setting that does not exist
cannot be named `on`.

**`by` is required and not empty.** Without an identifier, nothing says which row a value came from or
lets it be joined back. A flow that wants that adds record_id first. A `by` naming every column is
refused: nothing would be turned, and a wide frame would go on to steps written for a long one.

**`names_to` and `values_to` have no default.** They are the point of the step; a default would put a
name nobody chose into every later step and report.

**The turned columns must share a type, except an all-null column.** This is union's rule, because an
unpivot stacks columns the way union stacks frames. Text under a number turns money into text silently,
so it is refused, naming both columns and types.

**`values_type` turns a mixed block on purpose.** The case: a block that gains a column each period,
with unrelated text beside it. The text moves as the block grows, so it cannot be named in `by`, and
telling it from a period means reading its heading, which needs the unpivot to have happened. Stating
the type keeps figures as figures; turned as text, a figure a hair under half a cent can come back a
hair over and round the other way. Reading a column as the type it already has is accepted here and
gives no note, unlike cast_columns: there the columns were named one by one, so one already right is a
leftover line; here the set is everything not named, and "some already right" is normal. A decimal with
a fraction does not convert to a whole number (owner's ruling E-01).

**Exact columns of different places stack at the larger places.** Adding zeros loses nothing, so 1.50
beside 0.0725 is not a rewrite, and every exact column comes out at 38 digits. The widening goes
through `to_exact`, because the engine rounds wherever it narrows and a value with 36 digits before
the point has no room for two more places; that one is refused by name. An exact column beside a
float is refused, as everywhere an exact column meets a float (owner's ruling 3). Exact beside a
whole number stays refused, as every other pair of types is. `values_type: Decimal` converts by
cast_columns' rule.

**`on_invalid` follows cast_columns.** `error` (when absent) stops the run; `set_null` empties, counts
before replacing, notes only columns that lost a value (most are clean), and marks each emptied row.
The marks follow the output rows, so they are built one block per turned column and stacked like the
values. `on_invalid` has no declared default, because the rule refusing it without `values_type` reads
whether it was written. Known gap, shared with cast_columns: a type pair polars refuses for a whole
column (Date to Float64) raises an ExecutionError, not a DataError.

**Rows come out column by column.** All rows of the first turned column, then the second, in the frame's
column order. Not interleaved (what a naive reshape gives) and not sorted (by something nobody wrote).
The 'by' columns come in the order configured, because the configuration is the author's statement of
the output's shape.

**A null cell is a row by default.** The row existed and the cell was empty; both are data. Dropping it
would make a later count short without looking short. `exclude_nulls: true` follows SQL's UNPIVOT
default (EXCLUDE NULLS). Only null is left out; empty text, spaces, zero and not-a-number are values. A
cell is judged as it arrived, so text that failed to convert stays, marked. The option exists to save
memory on sparse sheets, so null cells are dropped per column before rows are built; filtering after
would give the same rows and save nothing. A test measures peak memory.

**Every refusal is read from the schema,** so an empty frame is refused the same way. A refusal that
needs a row would report success the day a filter upstream matched nothing.

## read_csv

**A sibling of read_excel, not a format switch on it.** A cell is typed and a text file is not, so
this tool's first job is working out types, and its hazards (a ragged line, an undeclared encoding, a
blank that is not empty text) are not a workbook's.

**Types are worked out from the whole file.** There is no `infer_schema_length`: a sample would make a
column's type depend on where this month's odd value sits. `column_types` corrects only the columns
inference gets wrong. Dates stay text unless declared, because a file cannot say which order its digits
are in.

<a id="declared-datetime"></a>
**A declared Datetime or Time with no format reads the forms people write.** A Datetime is a date
alone (its midnight), or the date, a `T` or a space, and `14:05`, `14:05:09` or `14:05:09.5`. A Time
takes the same time forms. Every part has two digits, and a fraction is cut to six. A time zone
(`Z`, `+02:00`) is refused rather than dropped. read_csv, read_json, get_api and cast_columns read
text through one function, and a test runs the same list through both paths, so they cannot drift
apart. Until 0.21, the readers took only the form with a fraction, and cast_columns took a zone and
dropped it.

**A bad value or a ragged line stops the run.** Padding a short line, or turning a bad value into null,
both give a frame that looks right and is not. The refusal names the line or the value.

**A number that would change a value is refused.** A leading zero (02134, a postcode) is lost by a
number, and a whole number past 64 bits can only be read as a float, which rounds it. The author
decides in `column_types`.

**`Decimal` is declared, never worked out.** A file's `12.50` is as much a measurement as a price, and
only the author knows which needs to stay exact, so inference stays Int64, Float64, true/false or
text. A declared column is read through `exact_from_text`, which takes plain digits only and never
rounds: `1.005` at 2 places is a value that will not convert. Blanks are already null by then.

**A blank field is null, and a blank line is a row.** write_csv writes a row of nulls as an empty line,
so dropping it here would lose that row on a round trip.

**The encoding is a fact about the file,** from a closed list so a typo is refused at load. A byte
order mark is dropped; invalid bytes are refused, never read lossily.

**Parsing.** A file with no quote character is split directly; otherwise Python's csv reader handles
quoted fields that contain the delimiter or a line break.

<a id="paths-matching"></a>
**`paths_matching` reads every file a pattern matches** (read_excel takes the same setting). A weekly
folder of bank files, one per week, is otherwise one read step per file and a `union` that has to be
edited each week. The rules the client agreed:

- *No match is refused.* A pattern that matches nothing would otherwise give no rows and look like a
  quiet week.
- *Every file has the same columns.* A file that differs is refused, naming it, rather than stacked
  with nulls the way `sheets_matching` stacks sheets. Sheets of one workbook are made together;
  files arriving week by week are not, and a column renamed upstream must stop the run. Order does
  not matter: columns are lined up by name.
- *Name order, character by character.* `glob` returns files in whatever order the disk keeps them,
  which differs between computers. `b10` comes before `b2`.
- *A spreadsheet's lock file is refused.* `~$name.xlsx` sits beside a workbook while someone has it
  open, and `*.xlsx` picks it up. Skipping it quietly would read a workbook that may be mid-edit.
- *Each file's name, rows and SHA-256 are recorded.* A pattern read's figures depend on which files
  were there, and on their versions, which the settings no longer say. The hash is of the bytes the
  CSV reader parsed; a workbook is hashed from its bytes just before the engine opens it. They travel
  as `Ports.files_read`, onto the step's event, the page and `run.json`.
- *The file column names each file from the pattern's fixed folder* (`june/bank.csv` for
  `in/*/bank.csv`), so two files of the same name in different folders stay apart, and the value is
  the same on every computer.
- *Whole numbers and decimals stack as decimals,* as sheets do, except that a whole number past 2^53,
  which a decimal cannot hold exactly, is refused.

The chain check treats a pattern as every file it could match: a pipeline reading `stage/bank_*.csv`
must run after one writing `stage/bank_w1.csv`.

## get_api

**One input tool for a web API.** It is Alteryx's Download tool for the common case: ask a service
for records and get a table. Sending data that changes another system is a separate tool, because
a step that changes another system is an output, not an input. No tool runs a shell
command.

**Standard library only.** `urllib` and `json` cover a GET over https with headers, so no HTTP
package is forced on every consumer. The shared pieces (address checks, credentials, the request,
retries, refusal wording) are in `tools/_http.py`, for the tools that will send data later.

**https, or http to this computer only.** A token sent over plain http can be read on the way. Local
http is allowed because nothing leaves the machine, and the tests and worked examples need it. An
address with a user name or password in it is refused: that is a credential written in the file.

**Credentials come from environment variables, under one `auth` setting with a `kind`.** `none`,
`bearer`, `basic` and `oauth2_client_credentials` all fit the same shape, so a new kind adds
settings without renaming any. A setting holding ':' is refused as "only environment variables are
supported yet", which keeps `keychain:...` or a cloud secret store free to mean something later.
Every refusal is cleaned of every secret value the step read, so a server that echoes a header back
still cannot put a token in a message.

**A redirect, or a next-page link, to another host is refused.** urllib carries every header across a
redirect, the token included. Following one only to the same scheme, host and port keeps a credential
with the address the file names.

**Paging never cuts short.** `max_pages` bounds the requests; reaching it stops the run, because a
table missing its last pages looks complete. Counting styles (`page_param`, `offset_param`) stop at
the first empty page, not at a short one, because many services cap a page below the limit asked for.

**Decimals are read exactly.** JSON numbers are parsed as Python `Decimal`, so a column declared
`Decimal` is built from the digits as written, through the same conversion read_csv uses; a value
with more places than declared is refused, as in read_csv. Undeclared, numbers are Float64, as
read_csv infers them.

**A list stays as its JSON text.** No writer can put a list in a cell or a line, and no tool turns a
list into rows, so a list column would be a dead end. Text keeps every value and can still be
searched.

**Zero records is refused unless `allow_empty`.** An empty answer usually means a wrong address or
filter. When it is right, `column_types` must list every column, so the empty table has the same
columns as a full one.

**A POST that asks a question is still reading.** Many reporting services answer a saved query only
by POST (`/api/card/<n>/query/json`). Sending JSON to ask is not changing the other system, so it
stays in this input tool. A POST is never followed through a redirect, because urllib would send it
again as a GET without its body and quietly ask a different question.

**A CSV answer is read by read_csv's own code.** The parser moved to `tools/_csv_text.py`, so a
figure read from a web answer and from a file follow one set of rules. Only read_csv's defaults are
used (comma, UTF-8, a header line); a service that answers otherwise is rare enough to wait for.

**A plan table, not a placeholder syntax.** `requests_from` names a port, and each setting names
the column it takes (`url_path_column`, `params: [{name, column}]`, `body_column`,
`land_name_column`). A `{column}` placeholder inside a body would clash with JSON's own braces.
Every column must be text, so a date's spelling is decided in a visible step, not here.

**Landing and replay are for month-ends that must never ask twice.** `land_to` writes each answer
as it came, then `landing.json`, then `manifest.json` last, and only after every answer has become
rows, so a failed run leaves no manifest and cannot be replayed by mistake. The manifest is keyed by
file name so `read_json` with `key_column` reads it as a table; the replay settings live in their
own small file for the same reason. A replay is refused when the method, format, records_at or the
requests (names, bodies) differ, because the answers would then be to another question. Query
values are never recorded, because they can hold a key, so a replay cannot check them; the request
names usually carry the window and are checked instead.

**Rows as lists take their names from the same answer.** A query service that answers
`{"cols": [...], "rows": [[...]]}` is read with `column_names_at` and `column_name_key`, two plain
paths, not a new path syntax. Each list is turned into an object by the names, so its values follow
every rule an object's values do. The names are checked like any column names, and every page and
request must give the same set: a name gained or lost part way would leave a column filled on some
pages only. The same names in another order are read by name, as CSV pages are. read_json shares the
code, so a landed answer reads the same way later.

**`total_at` checks the source's own count.** Many services state how many records a query has
(`@odata.count`). The first answer of each request is the one that counts, because later pages may
repeat it, drop it or recount. A request whose rows differ, fewer or more, stops the run before
anything is landed or returned, since either way a figure would be wrong. Only a JSON whole number is
read as a total; text such as "41250" is refused, because a total written as text may be formatted or
rounded. The total is kept in each manifest entry and checked again on replay, and `total_at`, like
the column settings, is written in `landing.json` only when set, so older landings replay unchanged.

**A preview lands in its own run, never in `land_to`** (since 0.28.1; owner's ruling). A preview runs
every reader, so it runs get_api. It used to land in `land_to` too, and with `overwrite: true` it
replaced the answers a month-end was built on. Now the viewer's preview names a folder inside the run
it saves, and get_api lands there. See [the viewer's notes](viewer.md#a-preview-lands-in-its-own-run).

## post_api and put_api

**Named by their verb, like get_api** (owner's ruling). Two tools, not one with a `method` setting:
a POST adds and a PUT replaces, and they differ in what is safe to send twice. The shared work is in
`tools/_send_api.py`; each tool file only names its method and its help. They are output tools, so
a preview holds them back, and a real run's confirmation lists each as a 'web' write with its
address.

**A failed request stops the run by default** (owner's ruling). Requests already accepted cannot be
taken back, so the refusal starts with how many were accepted and how many rows were not sent, and
only then names the row, the status and the answer. `on_error: record` carries on and puts every
failure on `responses`, with a note; an `assert_rows` on `responses` is how a flow checks it.

**Everything checkable is checked before the first request.** Columns, types, placeholders, every
body, the row count against `max_requests`, and the environment variables. A refusal half-way
through a send is not a refusal; it is a partial send with a helpful message.

**A POST is sent again only after 429 or 503.** Those two say the server did not take the request.
After a 500, 502 or 504 the server may have acted, and a second POST could add a second record. A
PUT leaves the same result however often it arrives, so it is sent again after those too. No answer
at all (a timeout, a lost connection) is never sent again by either: it may have arrived.

**No redirect is followed.** urllib turns a redirected POST into a GET without its body and reports
success, and carries every header, the token included, to wherever it points. A redirect is a
failed request naming where it pointed.

**Values go as their exact text.** polars writes each value's JSON text a column at a time: a
Decimal from its digits, never through a float, so 100.10 arrives as 100.10. A type JSON has no
plain form for (list, struct, binary, duration) is refused rather than guessed at; nested bodies can
come later as their own setting.

**A placeholder fills the path or the query, never the host.** The host is what credentials are sent
to, so the file must name it. Each value is encoded with nothing left safe, so 'A/B' stays one path
segment. A null or blank value is refused: `invoices/` with nothing after it is another address.

**`responses` names an address from `url_from` by the variable**, as `${INVOICES_API_URL}/invoices`.
A run against a test service and a live one then read alike, and the worked examples, which call a
server on a port chosen at random, can state their output exactly. A refusal names the real address.

**An answer is cut after its secrets are hidden.** Hiding a token after cutting the text could leave
the token's first characters at the cut.

## read_json

**One reader for a JSON file, sharing get_api's code.** A file and a web answer hold the same JSON,
so they become rows the same way: the shared pieces are in `tools/_json_records.py`. Fetching
differs (a file, a pattern, an S3 address), so the fetching is read_csv's.

**An object of objects needs a column for its keys.** A manifest keyed by file name has its rows as
an object's values. Read without `key_column`, the keys would be lost, and they are usually the
point, so it is refused. With a list, `key_column` is refused, because it would name nothing.

**Any other object is one record.** A status card such as `{"landed_at": "...", "rows": 3}` is one
row. The line is drawn on the values alone: all objects means a record per key, so `key_column` is
needed; anything else is one record, with nested objects as dotted columns. One more guard applies,
at `records_at` and to the whole file alike: an object holding a list, at any depth, that is empty
or holds objects is refused, naming each such list's path. That list is most likely the records:
`{"status": "ok", "result": {"items": [...]}}` read as one row would turn many records into one, and
`{"count": 0, "items": []}` would turn none into one. 0.20.1 checked only the top of the whole file,
so both were read as one row; 0.20.2 refuses them. A list of plain values, such as `["a", "b"]`, is a
field, kept as text. get_api uses the same rule, since a one-object answer is common there too; it
has no `key_column`, so an object of objects is refused there.

**A key named twice in one object is refused.** Python's JSON reader keeps the last value quietly.
In an object of objects that drops a row. get_api keeps its earlier behaviour here.

**UTF-8 only.** JSON is UTF-8 by its standard, so there is no `encoding` setting.

## json_to_rows

**Why a tool.** read_json and get_api keep a record's nested list as its JSON text, because one cell
cannot hold many records. An API answer often holds an order's lines or a payment's allocations that
way. Turning that text into rows changes the table's shape, one row into many, which no expression
function can do. No pair of existing tools does it safely: `regex_extract_groups` splits on commas
and braces, and a nested object or a quoted comma splits it in the wrong place.

**One reader of records.** Each item is read as read_json reads a record, by the same code in
`tools/_json_records.py`: dotted column names, lists kept as text, types worked out from every value,
an exact `Decimal` from the digits as written, `fields` and `missing_columns` with the same rules.
With `fields`, a field holding a list of objects is kept as text, in json_to_rows and in read_json and
get_api alike (it was refused there before 0.27.0), because a json_to_rows step is how it is read.

**Parents with no items are not dropped.** SQL's lateral join over a JSON array drops a parent whose
list is empty or null. Here that parent goes, whole, to `no_items`, so a total over the parents can
still be checked, and there is no `allow_empty`: an empty `rows` is visible as every parent on
`no_items`.

**Per row, on purpose.** The text is read with Python's JSON reader, one row at a time, like
`format_number` and `uuid5`. polars' own JSON reading needs one schema for every row and reads
decimals through a float, which would break both the type rules and the exact amounts. The columns
are then built once from lists, so 100,000 parents of three items each take about two seconds.

**`records_at` and `key_column` follow read_json.** Some answers put the list one level down, or
write it as an object keyed `"0"`, `"1"`. `records_at` finds it by read_json's path rules, and a row
with no list there (the path missing, or null, `[]` or `{}`) goes to `no_items`, as SQL's
`jsonb_typeof` guard leaves such a row out; a plain value there is refused, as it means the path is
wrong. `key_column` reads an object of objects as read_json does, keeping each key as text. A
non-empty list under `key_column` is refused rather than given made-up keys.

**`keep` naming the column being read is refused.** Its text would repeat on every item row, and no
one needs it there; the parent row with its text is still on the input.

## read_excel

**A sheet is named, never an index.** "The first tab" is a guess dressed as a default: a delivered pack
often has a cover sheet in front of the figures, for exactly the readers who never configure a flow. A
name that is not there is refused with the names that are, in the words used for a missing column. A
near miss (other case, trailing space) is not a match. This mirrors read_table, which accepts a table
name and never a query.

**What comes back is what the sheet holds.** Whole numbers stored as floats come back whole. fastexcel
decides a column's type from its first 100 rows, so text in those rows makes the column text. Text
further down a column of figures, or a word fastexcel treats as missing (`n/a`, `#N/A`), would read as
null; the read stops instead and points to `as_text`. The check reads the sheet a second time as text
and compares cell by cell.

**The header is the schema.** A repeated, blank, date or true/false heading is refused, not repaired,
and two headings that read the same (2026 and "2026") count as repeated. Repaired, fastexcel's own
names (`key_1`, `__UNNAMED__1`) would leak into column names the moment a later step names one.

**No cell range.** `skip_rows` reaches a header below a title block; narrowing columns or rows is
select_columns or filter after this step.

**`header_row_containing` finds the header by what it holds.** A client's export puts a title block
above the header whose height changes from file to file, so a fixed `skip_rows` reads the wrong row.
The header is the first row holding every heading listed, in any column, because the client's
column order is not promised either. The match is exact, like a sheet name, and a near miss in
capitals or spaces is named in the refusal rather than taken. The sheet is read once as text from
its very first row (`skip_rows=0` stated): left out, fastexcel starts at the first row holding
anything, and the row found would no longer be the row `skip_rows` then reads. Everything below the
header is read; there is no stop rule, because a total row is a filter's job and a stop rule would
be a second guess about the layout.

**`.xls` is read by the same rules, and that is measured.** An .xls file stores dates as days from 1900
or 1904 (its header says which), text in a table of its own, and errors and merged cells in records of
their own. fastexcel reads both formats through calamine, and the test builds an .xlsx from the same
cells as two committed .xls fixtures (one per date system, made with xlwt; the script beside them says
how) and requires the same frame or the same refusal for every sheet, typed and `as_text`. They agree on
every case measured. Two cases agree but are worth knowing: an error value (`#N/A` from a formula) reads
as null in both formats and is not refused, and a time-only cell in a 1904 workbook reads on 1904-01-01
with `as_text`. Refusing error values would stop flows that read such cells today, so it waits for a
release that says so. calamine picks its reader by the file's ending, so a web page or text file named
.xls (a common export) fails inside the engine; the first bytes are checked to say what the file holds.
`.xlsm`, `.xlsb` and `.ods` stay refused until someone measures them the same way.

**`sheets_matching` stacks by name.** Not one read step per tab, which has to be edited each time the
workbook gains a tab. Each sheet is read as if named alone. Stacking lines columns up by name; whole and
decimal become decimal; an empty column takes the others' type; any other difference is refused.
`sheet_column` is required, since rows from different sheets must be told apart.

**`as_text` reads four times.** fastexcel reads a whole column as one type. To give each cell the text
of what it stores, the sheet is read as text, figures, true/false and dates, and each cell takes the
reading that suits it. The text reading alone is faster but rounds figures (99999999999.99 comes back
99999999999.990005493). Excel stores dates and times as one number, so midnight reads as a date and a
time-only cell reads as that time on 1899-12-31. A test pins each case.

**Lazy import.** fastexcel and xlsxwriter (for the examples) are imported inside the functions that use
them, so importing the package does not load them (findings G-17 / B-21). A missing fastexcel is refused
with the name of the package to install. A test imports the package in a fresh interpreter and checks.

## land_files

**One kind of landing folder.** get_api lands a web API's answers; land_files lands every other file
a run uses. Both write the same manifest, with the same fields, through one writer in
`tools/_api_landing.py`, so one `read_json` with `key_column: file` reads either. For a hand-made
file the fields that describe a request (`method`, `status`, `rows`, `page`) are null rather than
left out: a reader stacking two manifests gets the same columns from both.

**One manifest per writer, never merged.** A folder can hold get_api's answers and hand-made files,
but each step keeps its own record. land_files tells its own manifest by its entries: every one has
no method and no status, which get_api always records. A manifest it did not write is refused even
with `overwrite: true`, and `manifest: files.json` gives the step a file of its own. Merging was
rejected: a manifest with two writers cannot say which step a file came from, and a rerun of either
would have to edit the other's record. The other way round, get_api's `overwrite` replaces only a
manifest with its `landing.json` beside it, so a get_api rerun cannot remove landed files.

**Read twice, then copied, then read back.** A file being saved while it is landed would land half
written with a checksum that looks fine. Each source is read twice before anything is copied and
refused if the reads differ; each copy is read back and compared with what was read. The files are
held in memory between, as get_api holds its answers: hand-made files are small, and the check needs
the bytes that were compared.

**An output step, so a preview never lands.** A land_files step is held back like every writer. (get_api is
a reader, so a preview runs it, and it lands in the preview's own run folder instead of `land_to`.)

**`manifest_to` puts the record somewhere else, never nowhere.** A consumer needed to put one report
into a delivery folder that others read, with nothing else added. The manifest is the evidence of
what was copied, so it is moved, not dropped. Inside the folder is refused, so the folder really gets
only the files. With `manifest_to`, `overwrite: true` replaces the manifest and any landed name, but
removes nothing else from the folder: the old manifest records each file's source, not the folder it
went to, so a file it lists may be someone else's in a different folder. A file the earlier run
landed and this one does not stays in the folder, unlisted.

**Every folder a step makes with `owner_only` is the owner's alone.** Until 0.24.0 only the landing
folder was; folders `make_folders` made above it, and every folder a writer made, followed the umask
(usually 0755), so the names of the folders, often a period or a partner, could be listed by others.
Now every folder the step makes is 0700, set with chmod after it is made, so a umask cannot change
it. A folder already there is never touched: it may be shared on purpose.

## package_files

**It runs after the writers because they hand it their receipts.** A writer used to end a flow, so
nothing could be wired after it, and a step copying the files could run before they existed. Each
file writer now hands on `written`: one row per file, its path and `written` or `skipped` (owner's
ruling, 2026-12-01). The receipt holds no size or checksum: those change with the library that wrote
the file, and every worked example's output is compared exactly. package_files measures the files
it copies instead.

**Everything is checked before anything is copied, and the folder appears whole or not at all.**
A file that is missing, damaged, or named without the text it must hold (a file left from another
month) stops the run with nothing made. The folder is built under a hidden name beside its place and
renamed there, one step on the same disk, so a failure part way leaves no half bundle. A temporary
folder is made owner-only by the system, so the bundle is given the usual permissions back unless
'owner_only' asks otherwise.

**A bundle already there is never deleted or overwritten.** It may have been sent. 'refuse' is the
default and 'new_version' makes the next free '_vN'. 'move_aside' came later, for a consumer whose
readers open the bundle by one fixed name: the old folder, and its zip, move whole into
'_replaced_<UTC time>' beside it, and the new one takes the name. The time is in the folder that
keeps the old bundle, never in the new bundle or its receipt, so the same run twice still gives the
same 'bundled' rows. The 'bundled' port has no column saying where the old one went, because
consumers compare its columns; the help says where it goes.

**Moving aside is all or nothing.** The new bundle is built first, beside its place. Only then is
the old one moved (a rename on the same disk), and the new one moved in. If anything fails after the
first move (moving the zip, moving the new bundle in, writing or checking the zip, measuring), the
new bundle is taken away and every old part moved back, so the place holds the old bundle or the new
one, never neither and never a mix. A '_replaced_' folder of the same second already there is refused
before anything moves. If an old part cannot be moved back, the step stops saying where it is.

**'must_contain' reads the name, not the content.** A stale file is nearly always named for its
period, and reading inside a workbook or a PDF for text is a parser per kind of file. 'must_match'
takes a regular expression for a name that may be spelled several ways. It searches the name, as
'must_contain' does, and counts capitals the same way. It uses Python's own `re` a row at a time,
because it checks a handful of file names, not a column of data.

**The bundle's name can come from data, from one row.** 'folder' holds a '*', as a writer's 'path'
does for one file per value, and the 'folder_name' port gives the one value for it. One row, not
the first of several: a bundle named from whichever row came first would be a quiet wrong answer.
The name goes through the writers' checks for a name made from data, so the rules for a safe name
live in one place.

## write_pdf

**The PDF only draws.** Every figure, rate and total comes from a port; the renderer scripts this
replaces had calculations hidden in them, which a reader of the run could not see. The spec's 'grid'
block, which turned lines and periods into a grid, is left out: that is cross_tab's job, and a
reshape inside a writer has no step on the drawn page.

**Numbers are written as stated.** A PDF shows text, so a figure becomes text somewhere. It is done
with the expression language's format_number, so there is one way to write a number in the
library, and a decimal column with no rule is refused rather than drawn as 1260.0. A minus goes
before the prefix: -$40.00.

**reportlab is a dependency, not an extra.** Every tool's worked example runs in the catalog check,
wherever the package is installed; an optional extra would fail that check for anyone without it.
It is still imported only when a PDF is drawn. Its `invariant` setting keeps the creation time and
document id out of the file, so the same rows give the same bytes. The standard Helvetica fonts are
used, so no font file has to ship.

**Too wide is refused, not cut.** A table is drawn smaller, down to 6 points, and then refused,
naming it; a column drawn off the page is a figure nobody sees. 'widths_fit: shrink' is the one
way past it for stated widths: every stated width is narrowed by the same factor, so the columns
keep their proportions, and the columns without a width keep the size their text needs.

**Leaving out an empty column is a layout choice, not a reshape.** One flow writes a document per
partner from one wide grid; a partner with no figures in a quarter should not get an empty
column. select_columns' 'drop_when_empty' cannot do it, because it looks at all the rows, before
the split. So 'drop_empty_columns' looks at each document's own rows. It only hides a column that
is empty there: nothing is computed, and every column is still checked, so a column that could
not be drawn is refused whether or not one document happens to leave it out.

**Headings are labels, not renames.** 'heading_labels' changes only the text over a column. The
data keeps its names, so every rule (formats, widths, styles) still names the column as the flow
does, and a label can repeat or hold any text without clashing with another column's name.

## write_csv

**A sibling of write_excel, not a format switch.** A text file has no row limit, no cell holding a
double, and no tab-name rules, so none of the workbook's refusals apply; and text has hazards of its
own. Whole numbers and Decimals are written digit for digit.

**Quoting follows the format's own convention.** Only a value holding the delimiter, a quote or a line
break is quoted, wrapped in `"` with inner quotes doubled. read_csv assumes this, so it is not a setting.

**UTF-8 without a byte order mark, line feeds.** Not settings: a writer chooses, while a reader
discovers a fact about someone else's file. Hence read_csv has `encoding` and this tool does not.

**Null and empty text are the same on the page.** polars would quote an empty string to keep them apart;
that is a distinction this format is not entitled to keep, so empty text is written as null. read_csv
reads both back as null. The loss is one-way and stated.

**An empty frame stops the run unless `allow_empty`,** as on the table writers: an empty file from an
upstream failure looks like a quiet month. Allowed, a header-only file is written, so the delivery is
visibly empty rather than missing.

**List, Struct and Duration are refused,** each having a plausible wrong spelling as text. Every check
runs before the file is opened.

**`overwrite`.** A file at `path` is refused at load unless `overwrite: true`. A flow that runs nightly
needs it from its first night, or its second run will not load. Saying true when nothing is there is
accepted.

## read_table

**A schema and a table, never a query.** A `query` setting would be arbitrary SQL in a configuration
file: its column references could not be checked before the run, its dialect would tie a portable flow
to one database, and it would repeat filter and select_columns in a language none of the library's
checks can read. So a step names two identifiers, each checked against a plain-name grammar before a
connection opens (the only defence, since a name cannot be a bound parameter).

**Narrowing at the database is `columns` and `where`.** A list of column names, and a condition in the
expression language that the library turns into SQL, each value bound apart. Only the part of the
language both engines answer as this library does is taken. sql-target.md has the rules and why.

**`connection` names an environment variable.** A pipeline file is then safe to commit and to hand to
another client as a template. `db.py` holds the rest of that ruling.

**Types come from every row.** A column null for its first hundred rows and filled later is ordinary
(an id only recent rows carry, a field added by a later migration). Sampling would infer Null and then
fail on the first value, or infer too narrow a type silently. Reading every row costs one pass and
means the tool cannot invent a schema the table does not have.

**An empty table is typed from its definition**, where that is certain; a column whose values could be
of more than one kind (numeric with no places stated, zone-aware timestamp, most SQLite types) stays
Null. A read with rows never takes this path.

**A Postgres numeric is read as its text and made exact by the tool.** The query names each numeric
column as `"col"::text`, and the tool converts the text with the same plain-digit reader every exact
conversion uses. That gives one answer whichever driver is installed, types a `numeric(p,s)` from its
declaration even with no rows, and turns a value no exact column can hold (more than 38 digits, NaN,
Infinity) into a refusal naming the column, where the engine would raise its own error. A `numeric`
with no places stated keeps arriving at the most places in its data, as it did when the driver's
Python decimals decided; the notes recommend declaring the places at the source, because otherwise a
night with one 3-place value changes the column's type. An exact column from any driver is widened to
38 digits in all, so `numeric(12,2)` and a computed 2-place column always match. SQLite has no exact
type and is read as before.

**A Postgres json or jsonb column is read as its text**, `"col"::text` as a numeric is. psycopg turns
each value into Python objects, and the rows of one JSON column seldom share one shape, so building a
column from those objects stopped the read with an engine error. The text keeps every digit and the
shape, and json_to_rows reads it the way read_json reads a file. SQLite keeps JSON as text already.

**Rows come in no particular order.** A database promises none without ORDER BY; a step that needs
order sorts first.

<a id="one-file-per-value"></a>
## One file per value (write_csv and write_excel)

**A setting on the writers, not a tool.** `file_name_from` names a text column, and each of its
values takes the place of the one `*` in `path`: `out/regions/*.xlsx` and `Acme_2026-06` give
`out/regions/Acme_2026-06.xlsx`. The client computes the whole name in a step (region and
dates), so one setting covers every naming scheme, and the column itself is not written
into the files. `write_excel` takes exactly one sheet entry with it: every region gets the same tab,
from the same template.

**Every file is checked before any file is touched.** A refusal half way would leave some regions
with this week's file and some with last week's. So the names, the rows of each workbook, the files
in the folder and a template tab that needs `overwrite` are all settled first; only then are
matching files removed (when asked) and the files written.

**A value must be a safe file name.** The column's value becomes part of a path, so `/`, `\`, `..`,
the characters Windows refuses, control characters, a space at either end, a full stop at the end,
Windows' device names (CON, LPT1 ...) and names past 200 characters are refused, as is a blank. A
value starting `~$` is refused too: it would look like a lock file. Two values that differ only in
capitals are refused, because Windows and macOS treat them as one file and the second write would
replace the first.

**Excel's row limit is per workbook.** All the regions together may hold more than 1,048,575 rows;
each workbook may not. Every workbook is measured before any is written.

**Files left from an earlier run stop the run.** A file in the folder that fits the path's pattern
but that this run does not write (a region with nothing this week) would sit beside this run's
files as if it were one of them. The client's ruling: never delete silently, refuse by default, and
offer `clear_matching_files: true` to remove every matching file first. A file this run writes again
needs `overwrite`, as a single file does. A file differing from one of this run's only in capitals is
treated as left over, since on Linux both would stay. A spreadsheet's lock file stops the run even
with `clear_matching_files`, because someone has that workbook open. A template that fits the
pattern is refused, so clearing can never remove it.

**Names are compared as Windows and macOS compare them**, ignoring capitals and accent forms, both
between values and against what is in the folder: on those systems `OUT_C.csv` is a file
`out_*.csv` fits. A name starting with a full stop is refused too, since a hidden file is skipped by
a later pattern read and its rows would drop out unseen.

**A folder, a link or another step's file where this step writes is refused before anything is
touched.** A folder named like a target made the write fail after other files were written and
removed; a link sent the write to a file outside the folder. Both are refused with the leftovers.
The lock file of an open workbook is looked for by name (`~$` and the name, or the name less its
first two letters, as Excel shortens it), so `report_*.xlsx` sees it too. And a pipeline in which
another step names a file the pattern fits is refused when it loads: the per-value step would take
that file for its own and refuse it, or remove it with `clear_matching_files`. A failure the disk
raises while writing (a full disk) can still stop the run part way; nothing checkable is left to it.

**`file_name_port` names one file from a port of one row.** A single workbook named by the month
once took a flow 27 cross-join steps, to add the month's column to every port the step wrote. With
`file_name_port`, the column is read from that one port, which must hold exactly one row: zero or
several are refused before anything is written, since either would leave the name unknown. The step
writes one file; the other ports are written whole and are not split. Everything else above still
holds for that one name, because it is still a file the pattern claims. `write_csv` and `write_pdf`
take the name from a port of its own; `write_excel` may also write the naming port as a tab.

**`except_matching` names files in the folder that are not the step's.** Another step, or a person,
may keep files beside the per-value files whose names fit the same pattern, such as backups:
`out/report_*_backup.xlsx` beside `out/report_*.xlsx`. Listed in `except_matching`, those names are
never counted as left over, never removed by `clear_matching_files`, and their lock files do not stop
the run. The step must not write such a name itself, so a value that would give one is refused before
anything is written. Each entry is a file name with at most one `*`, compared ignoring capitals; one
that fits no name of the pattern, or every name of it, is refused. When the pipeline loads, a step's
pattern no longer claims another step's file if every name that file can take fits one of its entries.
We chose this over loosening the load check to names that actually collide, because that would let
one step delete the other's files.

**No rows writes no file.** With `allow_empty`, an empty frame writes nothing, and the folder check
still applies, so last week's files are not left behind looking current.

## Files in cloud storage

**An address, not a tool.** A file in Amazon S3 is named where a path goes: `s3://bucket/key`. A
separate `read_s3` tool would repeat every reader's settings and drift from them. The scheme picks a
backend in the core storage layer: S3 (boto3, the `s3` extra), Google Cloud Storage
(google-cloud-storage, the `gcs` extra) and Azure Blob Storage (azure-storage-blob, the `azure` extra).
Any other scheme is refused, naming the ones that are supported. See
[run-storage.md](run-storage.md#google-cloud-storage-and-azure).

**The same file, through the same code.** A read fetches the object and hands its bytes to the code
that reads a local file (a temporary copy where that code needs a path). A write builds the file
exactly as a local write does, through the same opened-for-writing helper, then uploads it, so the
object holds the bytes a local file would.

**Sign-in is the AWS command line's.** People sign in with SSO (`aws sso login --profile x`), so the
step names a profile (`aws_profile`), never a key. A profile name is not a secret, and a pipeline
file stays safe to commit. Region comes from the profile, then `AWS_REGION`. An AWS error becomes a
refusal naming the error code, the address and what to do; AWS's own message is not repeated, since
it can name accounts and roles.

**The checks before a local write come before an upload, but not at load.** `validate_config` is
called when a pipeline loads and must not reach the network, so the overwrite check, the folder check
of `file_name_from` and a template's tabs are asked of S3 in `validate_inputs`, still before anything
is written. S3 answers a question about a missing object with "forbidden" when the account may not
list the whole bucket, and many accounts may list only their own folder. So a "forbidden" or "not
found" from that question is asked again by listing the object's own key, which needs only that
folder: the key listed means the object is there, nothing listed means it is not, and a listing that
is also refused is refused by name.

**Access is the bucket's.** No ACL is ever sent, and `permissions: owner_only` is refused with an S3
path. Encryption is left to the bucket unless `s3_encryption` asks for `aws:kms` or `AES256`: many
buckets insist on KMS by policy, and a forced AES256 would be refused there.

**What stays local.** `package_files` builds a folder and a zip on disk, and `write_pdf`'s logo is
drawn from disk; both refuse an S3 address by name for now.

## write_table

**`replace` is one transaction.** It empties the table and loads the frame as one unit, so a write that
fails part way (a NOT NULL column fed a null, two rows claiming one key) leaves yesterday's figures,
not an empty table. The failure it rules out: a build that deletes yesterday's numbers, falls over on
row 400, and reports an error over an empty table.

**It never creates a table.** A table made from what a frame inferred today has types decided by one
day's data and no key, no NOT NULL, no index (the constraints that make replace safe), and a typo in
`table` would quietly create a second table and leave the real one stale. DDL belongs in a reviewed
migration.

**`mode` has no default.** `replace` and `append` differ in whether running a flow twice is safe.

**Columns must match exactly, in any order.** An extra column would be dropped, a missing one filled
with null where a figure belongs; a case-only difference is refused, not guessed. Values that will not
fit a column's declared type (text in an integer column, a fraction) are refused before anything is
written. These checks live in `_table_load.py`, shared with publish_tables.

**An empty frame stops the run unless `allow_empty`.** A replace of nothing is the loudest and most
expensive silence a nightly build can leave.

**The output passes the rows on,** not a receipt: a receipt loses the data a flow may want to write
twice or check, and its interesting fields would drift between runs in a way an example cannot pin.

**Finding the offending rows.** When the database refuses a load, the step names the rows. Two routes
must give the same answer. Replaying the load row by row costs three round trips per row (for 130,000
rows, a failed build that looks wedged), so the table's rules are read from the catalog first and the
frame is judged in memory: missing required values per column, then repeated keys walked in order,
keeping only keys from rows actually accepted (a refused row's key stays free; judging the frame as
written blames the wrong rows once two key rules are in play). When appending, keys already in the
table count, fetched in one statement. This route declines, falling back to the replay, when the table
has a rule it cannot judge (a check expression, a foreign key), when SQLite would fill a null rowid key
itself, when reading the rules fails (logged, since it would otherwise show only as slowness), or when
it finds nothing wrong with a load the server just refused. The replay attempts every row inside a
discarded transaction, each in the loader's own undo, because on one driver a failed statement poisons
the rest of the transaction.

## publish_tables

**All the tables, or none.** write_table is one transaction per step. Tables that only make sense
together (rows, a series, an audit, a change log, a dimension) written one step each are that many
transactions, so a build that fails half way leaves three tables from tonight and two from last night,
published, disagreeing, and with no record of which is which. Nothing passes a transaction between
steps, so it has to live inside one step. Every ruling below follows from that.

**Input ports come from `tables`,** as in write_excel (`input_ports_for`, owner's approval for tools
that declare their own ports).

**One instant, read once.** The stamp belongs to the publish, not to any table or frame. Read per table,
tables of one build would carry times milliseconds apart and could no longer be selected as one build;
taken from a constant or a frame, every build would look the same. UTC without a zone, because both
engines store a plain timestamp and a set of figures read a year later elsewhere must still say when it
was built. Renamed `stamp_column` in stage 4.

**A merge states what a null does** (owner's ruling 2026-11-18, finding D-02). `when_incoming_is_null`
has no default. `keep_published` writes `coalesce(excluded.c, target.c)`: one unreadable upstream source
cannot blank a column across every row. `overwrite` writes `excluded.c`, as SQL's MERGE ... UPDATE SET
does. The client's existing entry was migrated to `keep_published`, so nothing it publishes changed.

**A merge stages first.** One driver's bulk path is COPY, which has no conflict handling, so rows are
bulk-loaded into a temporary `_etl_merge_staging` table and upserted in one statement. One fixed name,
created and dropped inside the publish; a permanent table of that name is hidden while a merge runs.
A merge needs one row per key: a null key would add a row on every run, and a repeated key would blend
two rows into one.

**Append never truncates, and `mode` has no default.** A change log is the one table a rebuild cannot
recreate. The three modes differ in whether running twice is safe.

**It never creates a table,** for the same reasons as write_table. Values that cannot go into a
column's declared type are refused before anything is emptied (SQLite stores 'heavy' in an integer
column and reports success). The checks are shared with write_table in `_table_load.py`.

**Columns are compared both ways.** A column the table has and the frame lacks is refused, as is the
reverse. A column added to a table by hand and not to the flow once stopped every publish for twelve
days; the refusal was correct, and nothing reported it. A consumer needs its own freshness alert.

**Every refusal comes before `execute`.** A refusal after four tables have been emptied is not a
refusal; it is a failed publish with a helpful message. Repeated ports and tables are refused because
both fail silently: one port publishes the same rows twice, and two loads into one table in one
transaction leave only the second.

**The receipt is one row,** the time and a row count per table. One pass-through port per table would be
ports nobody wires; a count per table is what someone comparing tonight with last night reads.

## show_message

**The lines are a frame, not a side channel.** The step returns what it shows on a port, `shown`,
with one text column, `line`. So the lines are kept with the run like any other frame, drawn in the
step's panel, and read back from the trace for the command to print. Nothing reaches the terminal that
is not in the saved run. The "... and N more" line and "(no lines)" are rows of `shown` too, so the port
holds exactly what was printed.

**It is an output tool that writes nothing.** It ends a flow, as a writer does, so a pipeline can end
in it without being a dead end. But a preview runs it, and a real run does not list it among what it
writes. The run code knows it by name (`SHOWS_ONLY` in `viewer/messages.py`).

**Printed only when the run finishes.** A run that stops prints what it printed before, and no more.
Half a run's messages would read like the figures of a whole one. In a chain, each pipeline that
finished prints its messages at the end, in the chain's order, even when another pipeline failed:
each of those runs is whole.

**The step id is in the heading, not in the line.** A tool is not told its step's id, so the "more"
line says "this step's input has every one", and the heading above it names the step.

**A null is refused; empty text is a blank line.** A missing value would print as nothing, and the
reader would not know a line was missing. Control characters other than tab are taken out of every
line, so a value cannot move the cursor or recolour the terminal it is printed in.

**Its input port is `rows`,** like every other tool that reads one table.

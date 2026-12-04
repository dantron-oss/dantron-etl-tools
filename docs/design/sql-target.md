# Asking the database for fewer rows

`read_table` can name the columns to read (`columns`) and a condition (`where`) that the database
answers before it sends anything. A weekly job that needs one week of a table with millions of rows
then reads one week, not the table.

The condition is written in the expression language, the same as `filter`'s. The library turns it
into SQL itself. A pipeline file never holds SQL.

The rule behind every decision below: **the database must keep exactly the rows the same condition
keeps in memory.** A database that kept fewer rows would lose figures and raise nothing. That is the
worst outcome this library can produce, so the part of the language a database is given is small,
and each piece of it is measured against both engines.

## A narrow part of the language

**Decided.** A condition read at the database may hold:

- a column compared with a value written in the condition: `[posted_on] >= date'2026-01-01'`;
- a column compared with a value worked out from the run's date alone:
  `[loaded_at] >= add_days(today(), -120)` (see [the run's date](#the-runs-date));
- `in` and `not in` over a list of values;
- `is null` and `is not null`;
- a true/false column on its own;
- any of those joined with `and`, `or` and `not`.

Nothing else: no functions, no calculations, no two columns compared. Each is refused by name, with
the advice to put a `filter` step after the read. The shape is checked before a connection opens.

**Why.** An earlier version compiled almost the whole language to SQL, functions included, and
removed it in commit `b35e4a7` because nothing called it (its parent holds the code). It measured
each function against both engines and found many that disagree: `upper` folds `ß` differently,
`round` breaks ties differently, integer division and overflow differ, date arithmetic lands on a
different day at the end of a short month. A pushdown is worth having for cutting a large table down
to a window, a status or a set of codes. That needs comparisons, not functions. Each function added
would need its own measured agreement with two engines, and would be one more place for a silent
difference. A condition that needs a function goes in a `filter` after the read, where it is
answered by the same code as everywhere else.

`tests/tools/test_read_table_condition.py` reads the same table with and without each condition, on
SQLite and on Postgres, and requires the same rows. Its table holds the values engines disagree on:
NaN, infinity, the largest whole number, whole numbers past 2^53, a decimal past a float's reach,
nulls, empty text, text with a trailing space, `ß`, and an accent written as one character and as
two.

<a id="the-runs-date"></a>

## The run's date

**Decided.** A value worked out from `today()` alone, such as `add_days(today(), -120)` or
`year(today()) - 1`, is allowed. This library works it out with the run's date, the way a `filter`
step would, and sends the answer as a bound value, like a date written out. The database's own
clock (`CURRENT_DATE`) is never asked. The recheck in memory uses the same date.

**Why.** "The last 120 days" is the most common window, and the date is a fact of the run, not of
the database. Working the value out here means no function is asked of a database, so the rule above
still holds: the database only compares a column with a value. A float is refused, because each
database rounds one its own way. A value that reads a column is still a function asked of the
database, and is refused. So are `run_started()` and `run_started_utc()`, which are the computer's clock, not the run's date.

## Values are bound, never written

Every value written in the condition, including one filled in from `${rules.*}`, is sent to the
database apart from the SQL text, as a bound parameter. The SQL text holds only quoted column names
(already checked to be columns of the table), operators and placeholders. A value that looks like
SQL matches nothing.

On Postgres a `%` in a column name is doubled, because psycopg reads every `%` in a statement with
parameters as the start of one.

## Numbers

**Decided.** A number is sent as the kind of number the column is compared with in memory:

- a float column (`double precision`, SQLite `REAL`) gets floats, a whole number included;
- a whole-number column gets whole numbers only, and a decimal written against it is refused;
- an exact decimal column (Postgres `numeric`) gets the decimal exactly as written, so `1.10` keeps
  its places.

**Why.** Found by the review round, each by running it. This library compares a whole-number column
with a decimal as two floats; Postgres compares them exactly, so `[i] >= 3.0000000000000000001`
kept a 3 in memory and not at the database. SQLite compares a whole number with a float exactly
too, so past 2^53, where a float no longer holds every whole number, `[f] = 9007199254740993` kept
different rows. Sending the number as the column's kind makes both sides compare the same two
values. Refusing a decimal against whole numbers costs nothing: `[qty] > 1.5` is `[qty] >= 2`. An
exact column needs the exact value: as a float, `= 0.1` would also keep `0.10000000000000000555`.

## Text

**Decided.** Text can be tested with `=`, `!=`, `in` and `not in`, never put in order with `<` or
`>`. On SQLite each text column is compared `COLLATE BINARY`. On Postgres a condition may test only a
`text` or `varchar` column whose collation compares byte for byte (a deterministic one).

**Why.** This library compares text byte for byte. Postgres orders text by the server's locale, where
`a` sorts before `B`; measured earlier, five of six ordering cases kept different rows. Forcing a
byte order with `COLLATE "C"` would agree but stop the database using an index on the column, which
is the reason to push a condition down at all.

Equality is byte for byte in both engines unless the column says otherwise. SQLite's `NOCASE`
matches `a` to `A`; writing `COLLATE BINARY` on the column side fixes that and keeps an index on a
plain column usable. Postgres's case-blind (non-deterministic) collations cannot be overridden that
cheaply, so such a column is refused. So is `char(n)`: Postgres ignores its trailing spaces in `=`,
while the value arrives with them, so `!=` would quietly drop rows.

## Which columns a condition may test

**Decided.** Before a row is read, each column the condition names is looked up in the table's
definition and must be one the database compares as this library does:

| engine | taken |
|---|---|
| Postgres | `smallint`, `integer`, `bigint`, `double precision`, `numeric`, `text` and `varchar` (byte for byte), `boolean`, `date`, `timestamp` without a time zone |
| SQLite | a declared type SQLite stores as whole numbers, floats or text (its own affinity rule) |

Anything else is refused by name: `real` (Postgres compares the single-precision value it stores,
`0.100000001` for `0.1`, while the value arrives as `0.1`), `char(n)`, a timestamp with a time zone
(which day a moment falls on depends on the session's zone), a domain, an array, a uuid, JSON. On SQLite, a column declared `date`
or with no type stores whatever it was given, so it is refused too.

The condition is then compiled against those declared types, so a date compared with text, or a
number with a word, is refused before the read rather than after reading millions of rows.

## Null in a list

**Decided.** A null inside an `in` or `not in` list is refused.

**Why.** `[code] not in ('A', null)` keeps no row at all in SQL, because a null in the list leaves
`NOT IN` unknown for every row that does not match. In this library it keeps every row that is not
`'A'`. Writing the null test on its own (`[code] is null or [code] in ('A')`) means the same thing
everywhere.

## An empty list

**Decided.** An empty list, which a list parameter with no values gives, is allowed. `in ()` is sent
as false and `not in ()` as true, each null on a row whose column is null.

**Why.** SQL has no way to write an empty list: Postgres refuses `in ()`. In this library `in` on a
null gives null whatever the list holds, so a filter drops that row both ways. Sending a constant
wrapped in a null test keeps the database's answer equal to the library's on every row, which the
recheck after the read then confirms.

## Every row is tested again

**Decided.** After the read, the same condition is applied in memory to every row that arrived. A row
it does not keep stops the step with a `DataError` naming the rows.

**Why.** The measured agreement covers the values in the test table; a client's data holds others.
This check is one pass over the rows already read and catches every row the database kept and should
not have. It cannot see a row the database left out, which is why the rules above are narrow and
measured.

## Types of a narrow read

**Decided.** With `where` or `where_in`, a column with no value in any row read takes its type from
the table's definition, as an empty read does. Without either nothing changes: a column null in every row still
arrives as `Null`.

**Why.** Types come from the values. A week in which every row's note is blank would otherwise
arrive with the note as `Null`, and the next week as text, so a step that worked last week could be
refused this week. A `numeric` with no places stated is the exception: it arrives at the most places
its values have, read in full or not, and the advice stays to declare its places at the source.

## Keys from an earlier step

**Decided.** `where_in: {column, key}` reads only the rows whose `column` holds one of the values in
the `key` column of the `keys` port. The port exists only when `where_in` is set, and is wired like
any other input. It works with `where`: a row must meet both.

- **It pairs keys as `join` does.** A blank key matches nothing; a blank in the table's column is
  matched by no key; a key asked for twice brings its rows once. A whole number pairs with an exact
  decimal (5 with 5.00). The tests hold it to `join` itself: for each set of keys, the rows read are
  exactly the table rows `join` pairs with them, on both engines.
- **Both columns must hold the same kind of value**: whole numbers, text, exact decimals or dates. A
  float key is refused (a float cannot be matched exactly), and so is a key of another kind than the
  column, such as text keys against a whole-number column. They would never be equal, so the read
  would quietly bring nothing back. The column must be one a condition may test, and of one of those
  kinds.
- **All the keys go in one statement, as one value.** On Postgres, an array cast to the keys' type
  (`= any(%s::bigint[])`); on SQLite, a JSON list read with `json_each`. 300,000 keys are one value,
  so no parameter limit is reached, and the read sees one consistent state of the table.
- **No keys reads no rows**, through the same statement, with the table's columns and types.
- **Every row that arrives is checked against the keys**, as every row is checked against `where`.
  Decimals are compared by their digits (5.00 and 5 are both 5), so no value is rounded to match,
  and no value is brought to other places where it would no longer fit in 38 digits. A key too wide
  for the column's places simply matches nothing, as in `join`.

**Rejected.** A temporary table of keys: it needs the right to write on what may be a shared
production database, and a read-only copy refuses it outright. Batches of keys: each statement can
see a different state of the table, so a row that changes between them can be missed or read twice.

**Why.** A table with no business date has no window to cut. Without this, a flow needing 300,000
of its rows reads all of them, every run.

## `columns` and `where` together

**Decided.** When `columns` is given, `where` may test only columns it reads, and `where_in` may match
only a column it reads.

**Why.** Then every row on the drawn page shows the values it was kept for. A reader asking why a row
is there can see it without opening the database.

## A window hides what is outside it

Reading a window is a statement about the data: everything the flow needs is inside it. When a later
step joins against the window, a key whose row fell outside it looks exactly like a key with no row
at all. Check the assumption in the flow: an `assert_rows` on the rows being looked up, checking that
each one's date falls inside the window, turns a silent miss into a stopped run.

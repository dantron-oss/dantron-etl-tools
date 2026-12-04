# The expression language: design notes

Why the bracket expression language (`[amount] > 0`, `round([total], 2)`) works as it does. The code
in `src/dantron_etl/expr/` says what it does; these notes keep the decisions, the alternatives that
lost, and what was measured.

## Why never eval

A tool's configuration is a file, and a person who is not writing code fills it in. A filter needs a
condition and a formula needs an expression, so this package turns text such as
`[status] = 'PAID' and [amount] > 0` into a polars expression. Every character of that text comes
from outside the program, so this package is an execution boundary.

Nothing the author writes is ever executed. There is no `eval`, `exec` or `compile`, no attribute
lookup driven by the text, and no hand-off to a database's own expression parser. The steps are:

1. **Scan** (`scan.py`). A forward pass rewrites the author's syntax: `[name]` and every quoted value
   are lifted into tables and replaced by numbered calls (`col(0)`, `lit(1)`), and `=` becomes `==`.
   No character the author typed reaches the parser. The internal names are refused in the incoming
   text, so the only way to produce one is to write `[name]` or `'text'`.
2. **Parse** (`parse.py`). `ast.parse(..., mode="eval")` builds a tree. Nothing runs.
3. **Check** (`parse.py`). Every node is checked against `ALLOWED_NODES`, and anything else is refused
   by name. It is a whitelist, so the question a reader asks is "why is this node allowed?", never "did
   anyone think of this one?". Attribute access, subscripts, comprehensions, lambdas, binding,
   unpacking and string formatting are all absent.
4. **Compile** (`compiler.py`). The checked tree is translated into a polars expression, with calls
   limited to the function table.

A scan, not a regular expression, does the rewriting, because `[note] = 'a=b'` and `[note] = 'x [y]'`
contain characters the rewrite touches; a blind substitution corrupts the literal, and the corruption
then looks like a data problem.

**The language grows by functions, never by syntax.** No user-defined functions, no attribute access,
no subscripts, no lambdas. That refusal is a security boundary: a pipeline file is edited by people who
are not developers. One more named function needs no new grammar to document, review and teach.

## Limits come before parsing

Building the tree is itself the fragile step: a long enough operator chain exhausts the parser's
stack. So the length limit (`MAX_TEXT_LENGTH`) is checked first, the depth limit (`MAX_DEPTH`) is
checked with an explicit stack, not recursion (a recursive check would crash on the input it exists
to refuse), and `RecursionError` and `MemoryError` from the parser become ordinary refusals. A flat
list of ten thousand values passes the depth limit, so a breadth limit (`MAX_NODES`) refuses it by the
limit that actually applies. `MAX_NODES` sits below half of `MAX_TEXT_LENGTH`, since about two
characters buy one node. One limit applies after compiling: `MAX_COMPILED_PARTS` bounds the engine's
own tree (see [Each value worked out once](#each-value-worked-out-once)).

The limits are public because they are part of the contract: a limit an author cannot see is one they
cannot design around. They are generous next to any real condition (the widest is a membership test
against a list of codes); they bound work on untrusted text and do not shape the language.

## The function table

Every function is defined once, in `DEFINITIONS` in `functions.py`: its arguments in order and what
each must hold, the family and exact type of its result, the builder, a one-line summary and an
example. `ALLOWED_FUNCTIONS`, the arity check and the result types are all read from the entry, and a
test refuses an entry with a part missing. The manual's list (section 4.2) is checked against it.

- **No default arguments, with one exception.** One spelling per call keeps a file reviewable; a
  reviewer should not need to know a default to know what a line does. `substr()`'s length may be
  left out (an entry's `optional`), because "to the end" is the only reading, and the one SQL gives.
- **The result family is declared,** so nesting is checked: without it `upper(len([label]))` would
  compile and fail in polars.
- **The exact result type is declared where known** (`year()` and `len()` give whole numbers), so a
  count of months built from them is known to be whole.
- **Literal-only arguments.** A regex pattern, a group number, `round()`'s places, `format_number()`'s
  places and separators, `regex_replace()`'s replacement and `uuid5()`'s namespace must be written in
  the file. So must the counts of `left()`, `right()`, `substr()`, `split_part()`, `pad_left()` and
  `pad_right()`, the delimiter, the fill character and `parse_date()`'s format: like `round()`'s
  places, they say how text is laid out. A decision a reviewer reads in the line cannot vary by row,
  and a literal can be checked before the run. `add_months()` and `add_days()` are the other way:
  their count is a quantity, and comes from the data.
- **A row with no answer stops the step.** An entry's `no_answer` names the rows a function cannot
  answer (text `parse_date()` cannot read; a count `add_days()` cannot move by exactly), and
  `divides_by` names `mod()`'s divisor. Each tool already checks these with the division check, so
  such a row stops the step with the values quoted, instead of becoming a null nobody asked for.
- **A pattern is checked by polars, both ways,** because polars and Python's `re` disagree (look-behind
  is legal in `re` and not in polars; a Unicode script class is the reverse). Checking with the wrong
  engine either passes a pattern that fails at run time or refuses one that works.
- **`contains()` is literal.** A substring test that accepted patterns would make a dot in an account
  code mean "any character". `regex_match()` is the way to ask a pattern question and get true/false.
- **`regex_extract()` refuses a group the pattern does not have,** counted by polars with no row read,
  so a pattern without brackets asked for group 1 is caught in the file, not left null on every row.
- **`regex_replace()` replaces with text, verbatim.** polars reads `$name` in a replacement as a group
  and deletes it when there is none, so `'$5.00'` would become `'.00'`. The `$` is doubled, and the
  pattern is wrapped in `(?:...)` so polars always takes the path where doubling means one thing (a
  one-character pattern otherwise takes a fast path that leaves the doubled sign).
- **`concat()` gives null if any piece is null.** A key built from parts with a missing part dropped is
  a shorter key that matches the wrong rows; a null key matches nothing and shows in a count. To get the
  other behaviour, write `concat(coalesce([code], ''), '-x')`.
- **`len()` counts characters,** not rows: an expression is one column's values.
- **`add_months()` clamps:** 31 January plus one month is 28 February, not 3 March. polars does this in
  both directions. The count may come from a column, so it is built into polars' offset text (`'3mo'`).
  A count that cannot be shown to be whole is refused (see "Types and widths").
- **`months_between()`, `days_between()`, `make_date()`, `month_end()`** (added in stage 5 because flows
  were casting dates to integers to subtract them) share `dates.py` with date_diff and assemble_date:
  `count_between`, `date_or_null` and `days_in_month`. A tool and a function cannot disagree.
- **`uuid5()` is the standard library's,** run row by row. The point is that the derivation is not this
  library's: an id only this library can reproduce is not a key. A hand-written SHA-1 measured 2.4
  times faster and was refused; the contract is equality with `uuid.uuid5`. polars has no SHA-1 (its
  `hash()` is a different, non-cryptographic one), so there is no column kernel. A batch-at-a-time map
  measured 6% faster and would need null handling written by hand; not worth it. About 5 microseconds
  a row. A null gives a null id: hashing a stand-in would put every row missing a part under one
  real-looking id. The namespace is read from the file and checked with the same `uuid` library before
  any row.

- **`fill()` fills a template in one pass.** Replacing one placeholder after another would let a value
  that holds `{b}` be filled again by the next pair. So the template is cut into pieces (`{{`, `}}`,
  a `{name}`, a run of text), each piece is swapped for what it stands for, and the pieces are joined
  again, on whole columns a batch at a time. A placeholder left unfilled would read as finished text in
  a report, so it is refused: when the file loads for a template written there, and per row, as
  `parse_date()` refuses text it cannot read, for a template from a column. A brace on its own is
  refused with it, as Python's `str.format` refuses one. Nulls follow `concat()`: a sentence with a
  missing part is a different sentence, so the answer is null and shows in a count.

## Rounding like a spreadsheet: 15 significant digits

Owner's ruling (2026-11-18, finding C-03): `round()` takes halves away from zero, like Excel, on the
decimal as written, so `round(1.005, 2)` is 1.01.

1.005 is held in binary as 1.00499999999999989..., below the half, yet it is written 1.005 and a
spreadsheet rounds it to 1.01. So a Float64 is read to 15 significant digits (a Float32 to 6): fifteen
is the most a 64-bit double always carries faithfully from decimal and back, and what a spreadsheet
works to. A value that differs from a half only past its fifteenth digit is treated as a half. In
practice the value is moved away from zero by half a unit of its fifteenth digit, then rounded half
away from zero; the move is far too small to change any value not within noise of a half. When the
digit being rounded on is past the fifteenth, the value comes back unchanged. Whole numbers are already
whole; an exact Decimal type is rounded on its own digits; null, NaN and infinity pass through. With no
schema, the type is unknown when the expression is built, so the choice is made per batch.

**`format_number()` writes what `round()` gives.** The value is rounded by `round()`'s rule, then
written, so -15.215 at two places is -15.22 from both, and they can never disagree in the last place. A
negative value that rounds to zero keeps its minus sign (-0.004 reads -0.00), the one sign that the
figure was below zero. The digits are grouped in threes with the separators stated, row by row: polars
has no kernel for that, and the cost is acceptable because formatting belongs at the end of a flow, on
the rows that reach a report. Details in `formatting.py`:

- The sign is kept out of the grouping, or `-1832` would group as `-,832`.
- Each value goes through an exact `Decimal`, so a whole number is written with its exact digits and a
  double with the digits that double really is.
- `copy_abs()`, not `abs()`: `abs()` on a Decimal rounds to the process-wide context, so a precision set
  by any library would move a published figure (651,623.80 becomes 651,620.00 under prec = 5).
- The rounding mode is stated explicitly, so another thread's context setting cannot move a figure.
- Infinity and NaN are written as null: a cell must tell "no figure" from a figure (and `Decimal(inf)`
  would group as `In,fin,ity`). NaN is checked before the sign test, which would otherwise raise.
- A null stays null: a formatted 0.00 where nothing was measured looks like a real zero.

## Division by zero

Owner's ruling (2026-11-18, finding C-02): **a division whose divisor is zero stops the run.** Left to
polars it gives infinity, or not-a-number for 0/0, and a later filter reads not-a-number as larger than
every number. The compiler records every `/` with its divisor (`divisions()`), and each tool calls
`refuse_rows_without_an_answer` before running, which names the field, the expression, the divisor and up to
five rows. Zero means 0, 0.0 or -0.0. A null divisor is not zero: the division gives null. A divisor
written in the file as zero is refused at compile time, since it would stop every row. case_when checks
each division only on the rows that reach it, as SQL's CASE does, so an earlier case can guard it.

`/` is true division everywhere: 3 / 2 is 1.5.

## Types and widths

**Families are coarse on purpose:** text, number, date, true/false. Whole numbers and decimals are one
family, because separating them would refuse `[qty] > 2.5`, which polars answers correctly; a check
stricter than the engine takes away capability for nothing. Null belongs to every family. A column
with no schema is `UNKNOWN`, which means unchecked, never refused, so a caller without a frame still
gets every other check. An unrecognised dtype is `UNKNOWN` too, rather than a guess.

**Three levels of checking,** chosen by what the caller passes to `compile_expr`: a schema checks that
columns exist and that each operation suits what they hold; a list of names checks existence only; and
`None` checks neither (the loader validating a definition before any frame exists). A literal's family
is known from the text alone, so `'100' + '20'` and `concat([code], 1)` are refused even without a
frame.

**Mistakes fail here, in the author's words, never later in polars'.** Some checks are stricter than
polars, which would answer silently, because a condition that matches nothing while raising nothing
looks in a log like a quiet day:

- `and`/`or` need true/false operands; on numbers polars would do bitwise arithmetic. Write `[qty] > 0`.
- `+` on text is refused: polars would join two amounts imported as text into `'10020'` instead of 120.
  `concat()` is the name for joining.
- Mixed families in a list, a comparison or `coalesce()` are refused: polars would turn a number into
  text to sit beside text, without a word.
- A timestamp compared with a date reads the date as midnight. That is right for `>=` and `<`, and wrong
  for `=`, `in` (false after midnight), `<=` (leaves out the day: the classic month-end slip), `>` and
  `!=`. Those are refused.
- `in` takes only a bracketed list of literals. A column on the right would be a row-by-row join nobody
  reviewing the file would see. polars types a list from its first value, so a list mixing whole
  numbers and decimals is widened here first.

**Widths.** `len()` and some columns hold unsigned numbers, and `3 - 5` on those wraps to 4,294,967,294,
so unsigned operands are cast to Int64 before arithmetic. A whole-number literal outside Int64, or a
decimal place or group number beyond a few thousand, is refused: polars would reject it with its own
error type, breaking the promise that every bad expression raises one error. The bound is measured on
the value as written, sign included, so the most negative Int64 is spellable.

**Exact types where one check needs them.** A family calls 3 and 1.5 both numbers, but `add_months()`
must tell them apart. So each compiled part carries its dtype where it can be worked out: from the
schema, from the literal, or from the parts (arithmetic and `coalesce()` combine theirs; `abs()` and
`round()` pass on their subject's; division always gives a decimal). A count of months that is a
decimal column, a decimal literal, the result of division, or of unknown type is refused: half a month
is not a distance, and a 1.5 usually means a division someone forgot. A null count gives a null date.
With no schema nothing is refused, as everywhere.

**Compact text columns are cast at the leaf.** Categorical and Enum columns store text compactly, and
polars' string functions only work reliably on plain strings. Casting each reference to String where it
is read means every operation built on it meets a plain string, even through `coalesce()`. The result
is a plain String column, so it will not silently pair with an uncast Categorical column as a join key.

**Null follows polars, not intuition.** A comparison with null is null, and a filter keeps only true
rows. Nothing turns null into false. `is null` and `is not null` are the only tests never null
themselves, which is what makes them the way to find a missing value; `coalesce([code], 'Z') = 'Z'`
lets a null row take part.

## Exact decimals

Owner's rulings (2026-11-20): arithmetic on exact decimals is exact and only `round` rounds; a
number typed in a pipeline is exact as written; an exact value meeting a float stops the step.

**A typed number keeps its text.** The scan passes a number's characters to the parser unchanged,
and the parser reads only ASCII outside quotes, so a number node's place in the parsed text is the
author's spelling of it. `Spelling.written_number` reads it back as a Python `Decimal`: `1.10` keeps
its two places. Each compiled part carries that value as `constant`. Beside an exact column the
constant is used, as a literal with its written places; anywhere else the float is used, as before,
so a flow with no exact column computes what it always did.
A calculation made only of typed numbers (`1 + 0.0725`) carries an exact value too, worked out in
Python's decimals by the same rules as the columns: no rounding for `+`, `-` and `*`, and the
division rule for `/`, on whole numbers so nothing is rounded twice. A zero divisor leaves it
without one, and it is then the float it always was.

**Every answer is checked before it is worked out.** The engine's exact arithmetic is not safe to
hand a value: it stops with its own error when a sum passes 38 digits, gives a blank when a value
with many whole digits meets one with many places (it writes both at the larger places first), and
rounds a product half to even. So each exact operator (`exact.py`) builds two columns: the answer,
and a true/false column that is true where the answer would need more than 38 digits. On those rows
the operands are replaced by null before the engine sees them, so the engine never fails and never
wraps round. The compiler registers the true/false column as a row check, and every tool already
runs row checks (`refuse_rows_without_an_answer`) before it writes anything, so the step stops and
names the rows. In `case_when` a row no case reaches is not checked, and its unused answer is null.

- `+` and `-`: both sides are written at the larger places first; a side that does not fit there
  is too large. Otherwise the sum is too large only when both lean the same way and `|a| > 38 nines
  - |b|`, worked out on values that each fit.
- `*`: the engine writes both sides at the larger places before it multiplies, so it rounds the
  product half to even, and a large value times a small one comes back blank. The library multiplies
  the digits each side holds (812.40 holds 81240) as 128-bit whole numbers, read from the value's
  own text, and puts the point back through text. Those hold 38 digits, so a product of two of them
  is checked first: split each at 10^19; if both high halves are above zero the product is at least
  10^38; otherwise one cross term is left and the product reaches 10^38 exactly when
  `cross + low // 10^19` reaches 10^19. No step of the check passes 128 bits.
- Functions that combine values write each at the largest places among them: `coalesce` refuses a
  row only where the value it picks does not fit; `least` and `greatest` where any value does not,
  since each is compared. `nullif` compares by value and gives its first value back in its own
  type. `mod` works on the digits held, as 128-bit whole numbers at the larger places, and takes
  the dividend's sign as PostgreSQL's `mod(numeric, numeric)` does. `floor`, `ceil` and `sign` keep
  the column's type, as they did, and stop the step where the answer needs one more whole digit
  than the column holds (the engine writes it there anyway, as a value too large for its type).
- `round(x, n)` gives exactly `n` places, as PostgreSQL's does. To fewer places it works on the
  digits held, as whole numbers, so a value that rounds up to one more whole digit (99.5 to 100) is
  still held; the engine would round within the column's own type and could not hold it. To more
  places it pads, and a value with too many whole digits for them stops the step. `format_number`
  rounds an exact value in Python's exact decimals, row by row as it already writes, so it never
  meets that limit.
- `/`: the ruling is 16 places, or more if either side has more, the last rounded half away from
  zero. The engine divides at the larger places of its two sides and rounds half to even, so both
  sides are written at the answer's places first; at 16 places that leaves each side 22 whole
  digits, and a larger one is refused by name (the divisor too, since the engine writes it at those
  places as well and would give a blank). A tie is found from the remainder `held * 10^places -
  quotient * divisor`, all as whole numbers of the last place. The two products pass 128 bits, but
  the engine's 128-bit arithmetic wraps round and the remainder itself is at most half the divisor,
  so the wrapped difference is the true remainder; a test pins the wrapping. Where the remainder is
  exactly half the divisor and has the dividend's sign, the engine went towards zero, and the
  answer moves one unit away. The quotient is too large only when the divisor is below 1, and then
  `|dividend| >= |divisor| * 10^(38 - places)` is exact on whole numbers. Zero divisors are made null
  before the engine divides, so a division a `case_when` guards works on every engine version.

**An exact value meeting a float stops the step.** The engine slides to a float without a word,
in arithmetic, comparisons, `coalesce` and the rest, and a comparison is where that hides: 0.30 is
not 0.1 + 0.2 in floats. So the compiler refuses an exact operand beside a float operand that is not
a typed number, and names the float part as written, whether a column (`[ratio]`) or a calculation
that gives a float (`[qty] / 2`). A whole number meets an exact value as an exact value with no places.

**Comparisons are by value.** The engine compares two exact values by writing both at the larger
places, and gives a blank where one has too many whole digits for that. Such a value is larger
than anything the other side can hold, so only its sign decides the comparison, and the library
answers that way. `in` writes its list in the column's own type, so the column is never converted,
and leaves out a listed number that cannot be written there once its trailing zeros are dropped:
0.125 can equal no value of a column with 2 places, and 1.5000 is written 1.50.

**`case_when` branches are compiled one at a time,** so the tool asks the language for each
branch's places (`exact_places_for`: an exact decimal's, 0 for a whole number, a typed number's as
written) and, when any branch is exact, compiles every branch at the largest of them
(`compile_exact_for`). A value too large for those places stops the step only on the rows that take
that branch, through `refuse_exact_too_large`, the same helper a tool uses for any exact answer it
works out itself.

### Each value worked out once

Each exact operation reads its values several times: a product about ten times, to check its
size and then work it out. Up to 0.19.2 a value that was itself a calculation was copied into the
engine's tree at each read, so every level of nesting multiplied the tree. `[a] * [g] * [r]`
compiled to 76,967 parts, and the engine took 585 MB over it on ten rows; `round([a] * round([g], 12) * [r], 10)`
passed two million parts, and a run of it on 13,477 rows passed 28 GB. Some functions did the same
(`mod`, `month_end`, `months_between`, float `round`).

`once` (`expr/once.py`) now builds each operation on stand-ins first and counts the reads. A value
read once, or one of no more than four parts, stays where it is, so `[a] * [b]` on two columns
compiles exactly as before. A larger value read twice is worked out once. The operation then runs
on the result a batch of rows at a time: the same polars expression, on whole columns, through
`map_batches(..., is_elementwise=True)`. Being elementwise, it runs once for the whole column even
inside `group_by` and `over`, never once per group. The answer keeps the name and type the copied
form gave, so every exact answer is unchanged. A test holds the 0.19.2 builders as an oracle and
compares the two on random values; a second compares with Python's decimals. The tree now grows by
a fixed amount per operation, and the reported expression compiles to 138 parts.

A guard stays behind it: an expression whose tree passes `MAX_COMPILED_PARTS` (100,000) is refused
before any row is read, and the refusal says to split it across formula steps. Written plainly,
nothing reaches it. The costliest operation, an exact product, is about 120 parts per part of
text, so the longest expression `MAX_NODES` allows comes to about 60,000. A test holds every
function to that bound.

**The size is counted only when the column types are known.** Working a value out once needs its
type. Without the types (a pipeline file being loaded, a chain file being read), each value is
copied where it is read, as before 0.19.3. That copied tree costs almost nothing to build, because
polars shares the copies, but it is far larger than the tree a step runs. Up to 0.24.1 it was
counted all the same, so a plain date expression, such as a quarter's end worked out from a date,
was refused at load though it compiles to about 200 parts on its step's frame. Now an untyped
build is never counted, and nothing walks it: `once` returns straight away when no type can be
known. The library runs an expression only after compiling it on a schema (a step on its frame, a
chain's derived value on its one-row frame), and the guard counts it then, before a row is read.
A chain's derived value that is too large is told to split part of it into another derived value
above it, since it has no formula step to split into.

## Quoting and literals

- **Text is single-quoted; a quote inside is doubled**, as in SQL and Excel: `'O''Brian'`. The doubling is
  undone in the scan, because Python's parser would read two adjacent literals as one joined string
  (`O` then `Brian`), a plausible value nobody wrote. `quote_text` and `escape_text` are public so a
  caller writing a value into an expression escapes it here rather than by its own string formatting,
  the one route by which author characters could reach the parser.
- **Dates are `date'YYYY-MM-DD'`.** A tagged literal, not a cast such as `'2026-01-01'::date`: one cast
  operator invites every other cast and grows the grammar. Any other prefix Python accepts (`f`, `b`,
  `r` ...) is refused by name.
- **Numbers have one spelling**: digits, a point, an exponent. `0x10` (sixteen, from someone thinking
  of a code), `1_000` (a separator this language lacks) and anything touching the end of a number are
  refused. `1e400` (silently infinity, so `[amount] < 1e400` keeps every row) and `1e-400` (silently
  zero, turning a tolerance into "anything") are refused; `1e-9` stays legal because that is how a
  tolerance is written.
- **`#` and `\` outside quotes are refused**: Python would start a comment and drop the rest of the
  line, or join two lines, both silently.
- **Words from other languages** (`AND`, `<>`, `&&`, `like`, `if(`) get a hint, but only after the parser
  has refused the text, matched as whole words outside quotes and brackets.

## today()

`today()` gives the run's date. A clock read inside a flow would give the same file different figures
on different days and leave nothing to say why, so the date is a fact of the run, not of the step.

- **Taken once, before any step.** The command reads it in the project's `time_zone`, so a run near
  midnight gets the same date on every computer. A chain reads it once for all its pipelines, so a
  chain running across midnight still has one date. `--as-of` gives it instead, to repeat a past run.
- **Recorded.** The date, the zone and whether it was given are saved in `run.json` and shown on the
  page, so the run says which day it was cut on. `PipelineTrace.as_of` holds it.
- **Part of the resume check.** A step calling `today()`, and every step after it, is fingerprinted
  with the date, so a frame cut yesterday is refused today. A flow that never calls `today()` keeps
  the fingerprint it had before the function existed.
- **Never a stand-in in a figure.** The pipeline carries the date (`Pipeline.as_of`); the runner puts
  it in a context variable while each step runs, and the function builds a constant from it. While a
  file is only checked, `today()` builds a stand-in date so its types can be checked. The boundary
  refuses a step calling `today()` with no run date set, and the runner refuses a flow calling it with
  none, so the stand-in cannot reach a figure.
- **One date with `as_of`.** A chain that already passes an `as_of` parameter would otherwise cut two
  windows in one run if the two differed. They must be equal, checked when the pipeline loads and when
  the chain starts, or nothing runs.
- **In `read_table`'s `where`**, `today()` is sent to the database as the date it gives, like a date
  written out, and so is a value worked out from it alone, such as `add_days(today(), -120)`: this
  library works it out and sends the answer. The database's own clock is never asked. The recheck in
  memory uses the same date. See [the run's date](sql-target.md#the-runs-date).
- **In a chain's derived value**, `today()` gives the chain's one date, the one every pipeline gets.
  See [the chain's clock](chains.md#the-chains-clock).

<a id="run_started"></a>

## run_started()

`run_started()` gives the moment the run started, by the computer's clock, to the whole second:
local wall-clock time with no zone, a `Datetime`. It is Alteryx's `DateTimeNow`, read once for the
run rather than once per row or per tool.

- **Why a second clock.** `today()` is the date a run is *for*, and `--as-of` moves it to repeat a
  past run. Some flows also need the real moment: to name a folder for each try
  (`format_date(run_started(), '%Y%m%d_%H%M%S')` gives `20261202_133646`), or to compare a target
  date with the real today. `--as-of` never moves `run_started()`; that is the point of it.
- **Taken once.** The runner reads the clock once when a run starts, and every step gives that
  moment, so two steps never disagree by a second. A chain reads it once in the parent, works its
  derived values out with it, and hands it to every pipeline's process. A preview is a run and gets
  its own moment.
- **Never asked for.** Unlike the date, it is always known, so no flow is refused for want of it. A
  step run on its own, outside a run, reads the clock once for that step. While a file is only
  checked, a stand-in moment is used to check types; it never reaches a figure, because every run
  and every lone step sets the real one first.
- **Recorded.** The trace holds it (`PipelineTrace.run_started`), `run.json` saves it as
  `run_started`, the chain's run saves it, and the page names it when a step calls the function.
- **Part of the resume check.** A step calling it is fingerprinted with the moment, so a frame from
  another run is refused on resume. A flow that never calls it keeps its fingerprint.
- **Its date.** There is no `to_date`. `make_date(year(run_started()), month(run_started()),
  day(run_started()))` gives the date, which compares with a date column as a date. Comparing a date
  with `run_started()` itself compares with the moment, so the date counts as midnight.
- **Not in `read_table`'s `where`.** A database is asked only about the run's date. The real clock
  goes in a `filter` after the read.

## run_started_utc()

`run_started_utc()` is the moment `run_started()` gives, as an instant in UTC
(`Datetime('us', 'UTC')`). It is for comparing the run's moment with instants from the data, such as
`from_epoch()`'s: "the newest saved file is at most three days old".

- **Why a second function, not a changed one.** `run_started()` gives local wall time with no zone,
  and figures already depend on that: a folder named `20261202_133646`, a date cut from it. Changing
  its type or value would move them. A new name moves nothing.
- **Why not convert the wall time.** A freshness check written with the local wall time, on a
  computer at UTC-7, would let a file be seven hours older than the file says. Converting the wall
  time back to UTC is no cure either: in the hour a local clock repeats in autumn, one wall time is
  two instants. So the clock is read once as a UTC instant and then shown in local time with its
  offset (`datetime.now(timezone.utc).astimezone()`). `run_started()` gives that reading's wall time
  and `run_started_utc()` its instant. Neither is worked out from the other.
- **Handed on with its offset.** The moment a pipeline is loaded with (`Pipeline.run_started`), the
  one a chain hands each pipeline's process (ISO text with its offset), and the stand-ins a chain's
  plan uses all carry the offset. The trace keeps both (`run_started` and `run_started_utc`), and so
  do `run.json` and the chain's saved run.
- **No offset, no guess.** A moment given with no offset (as code written before this function
  passes it) still serves `run_started()`. A flow that calls `run_started_utc()` is refused with it,
  naming the step: at load, and again before the first step of a run. Guessing the offset from the
  computer's zone would be wrong in the repeated hour and for a moment read on another computer.
- **Old records.** A `run.json`, a chain's run or a pickled trace saved before 0.27.0 has no UTC
  instant. It still loads, with none.
- **Everything else is `run_started()`'s.** Read once, the same in every step and every pipeline of a
  chain, never moved by `--as-of`, a stand-in while a file is only checked, the clock for a step run
  on its own, part of the fingerprint (with its offset, so the two passes of the repeated hour are
  two moments), and never sent to a database in `read_table`'s `where`.

## An empty list

`[code] in ()` is allowed. It is what a list parameter with no values gives, such as no regions to
add this week. `in ()` is false and `not in ()` true, and both are null on a null, as `in` is
with any list. So a `filter` drops a null row either way, as it does for `not in ('A')`.

It is built by hand, not with polars' `is_in([])`. Inside a filter, polars 1.44 drops the null test
from `~is_in([])` and keeps the null rows that the same expression marks null everywhere else. A
test in `test_rule_values.py` runs both through `filter` and fails if they part.

## Refusals

There is one error, `ExpressionError`, a `ValueError` subclass so callers that already treat bad input
as `ValueError` keep working. Every message names the problem, says what to write instead where there
is an obvious answer, and quotes the expression, truncated, because it is read in a log hours later by
someone with a file of many expressions. Operator refusals give both the typed characters and the node
type. A part of the expression at fault is spelled back from the scanned tree (only the scan knows
which index is which name), so a refusal about a line with four columns says which one. A check that
cannot see the text raises `Refusal`, and the compiler adds the text.

## A condition sent to a database

`read_table`'s `where` turns a small part of the language into SQL. See `sql-target.md`.

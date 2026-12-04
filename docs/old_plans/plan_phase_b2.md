# Plan: Phase B2, Cards, multi-row cards, notes with `{Sum of Amount}`

Status: **done (2026-12-03)**: 20 tests in `tests/test_phase_b2.py`, 923 in all; `/code-review` done and fixed; checked in the browser (2026-12-03, again 2026-12-04).
Earlier plans: B1 in `plan_phase_b1.md`, Phase A in `plan_phase_a.md`, phases 13b–14 in `plan_phase13_14.md`.

Build order: A (done) → B1 (done) → **B2** (this) → C Ask AI with `@` → D Upload reuses transform-data.

## Why
Today a KPI and a note value both need a **saved query** first. To show "Total sales" you save a query, then pick its value. Users want:
- a number straight from the data: `sales` → `Amount` → `Sum` = **₹ 1.2 Cr**;
- several numbers in one block, or one line per group: *Delhi ₹40 L · Pune ₹30 L*;
- live numbers in a note without typing mistakes.

## Start fresh
There are no old dashboards to keep, so nothing is converted:
- **KPI is removed.** The **Card** block takes its place (same idea, more ways to get the number).
- **Note values `[[Avg of Price]]` are removed.** Only `{Sum of Amount}` stays.
- A recipe or dashboard that still has a `kpi` block or `[[…]]` values shows that block as:
  "This block is from an older version. Remove it and add a Card." The recipe still loads.

## One way to pick a value: field → measure
Used by cards, multi-row cards and note values.
1. Pick a **field** (searchable list; ƒ calculated fields are in it, marked ƒ).
2. Pick a **measure**. Only measures that fit the field are offered (from `measures.py`):
   - `Amount` (number) → Sum, Average, Min, Max, Median…
   - `Branch` (text) → Count, Distinct Count, Most Common…
   - `Bill date` (date) → Earliest, Latest, Distinct Months…
   - "% of Total" is not offered (one grand total is always 100%).
3. Optional **Only rows where**: up to 3 tests joined with AND, e.g. `Status = Paid`.
   It uses the same filter box as the query screen.

## B2.1 Card (replaces KPI)
- Shows **one number**.
- Source:
  - **Dataset**: dataset → field → measure (+ optional "Only rows where");
  - **Saved query**: one of its values (as the KPI did).
- Keeps title (default: the value's name, e.g. "Sum of Amount"), subtitle, colour and tone.
- **Short numbers**: ₹ 1.2 Cr, 45.3 L. The full number (₹ 1,20,34,500) shows on hover.
  A **Show full number** tick shows it in full instead.
- A new card gets a row of height **S**.

## B2.2 Multi-row card
- Optional **Group by** (one field) plus **1 to 4 values** (each field → measure).
  - No group: one card with the values stacked: *Sales ₹1.2 Cr · Cost ₹80 L · Profit ₹40 L*.
  - With a group: one line per group: *Delhi — Sales ₹40 L, Qty 1,200*.
- Source: a dataset (as above, with an optional "Only rows where") or a saved query.
- **Lines to show**: 1 to 20 (default 10), sorted by the first value, largest first. No "Others" line.
- Clicking a line filters the other blocks in the tab, like clicking a bar.
- Short numbers as on a card.
- A new multi-row card gets a row of height **M**.

## B2.3 Notes with `{Sum of Amount}`
- Each note has one **Dataset** pick. `{Sum of Amount}` always means that dataset's `Amount`.
  (For values from two datasets, use two notes.)
- **＋ Insert value** opens a small box:
  field → measure → optional "Only rows where" → optional label (e.g. `{Paid amount}`) → **Insert**.
  The value goes in at the cursor.
- The text can still be edited by hand. A `{…}` that matches no value shows **⚠ unknown value** with a hover reason,
  e.g. "No field Amout in sales". The note still saves.
- Values use short numbers (full on hover).
- Formatting (`# Heading`, `**bold**`, lists, links) stays as today.

## B2.4 Same for all three
- Common filters, tab Filter blocks and chart clicks apply.
  A block without the filter's field shows "Branch filter not applied (no such field)".
- Recipes save them by dataset name and field names, like other recipe items.
- ⤓ HTML export shows them as on screen.
- Every choice has a tooltip (e.g. the measure list says what each measure does).

## How it is stored (in memory, as today)
```
DashboardTile (kind: card | multi_card | note | chart | table | filter | flag_counts | flag_rows)
  source        dataset | query
  dataset_id    card, multi-row card, note
  query_id      card / multi-row card from a saved query
  values        [CardValue(column, agg, label, number_format, filters)]
                card: 1 value · multi-row card: 1–4 · note: one per inserted {label}
  filters       card / multi-row card: its "Only rows where" (a note value keeps its own)
  group_by      multi-row card: a field or ""
  line_count    multi-row card: 1–20 (default 10)
  full_number   card: show the full number
  title, subtitle, color, tone, text   as today
Removed: NoteValue, kind "kpi" (value_key stays: a card from a saved query needs it)
```

## Not in B2
- Comparison lines ("▲ 12% vs last month"), targets and budgets.
- A drop-down that opens while typing `{` in a note.

## Files (expected)
- `workspace.py`: `CardValue`; tile fields above; `NoteValue` removed.
- `dashboard.py`:
  - the value question (field → measure → filters → one number, or one line per group);
  - card, multi-row card, note `{…}` rendering; short numbers;
  - KPI and `[[…]]` code removed; old blocks show the "older version" message.
- `measures.py`: measures that fit a field (if not already there), short-number formatting.
- `dashboard_views.py`: card / multi-row card forms, the Insert value box, field → measure options (HTMX).
- `recipe.py`, `export_views.py`, `urls.py`.
- Templates: `add_tile_dialog.html`, `dashboard_tile.html`, `note_editor.html`, `dashboard_export.html`,
  plus a new `partials/value_picker.html` (field → measure → filters), shared by all three.
- Remove KPI / `[[…]]` bits from `views.py`, `sql_query.py`, `templatetags/my_insights.py` and other templates that use them.
- Docs: `docs/project.md` (dashboard step) and `docs/user_guide.html`.

## Tests (new file `tests/test_phase_b2.py`)
- **Picker:** a number field offers Sum/Average…; a text field doesn't offer Average; ƒ fields are listed; no % of Total.
- **Card:**
  - Sum of Amount from a dataset is right; with "Status = Paid" it's right;
  - from a saved query's value;
  - short form (1.2 Cr) and full number on hover; "Show full number" works;
  - common, tab and click filters apply; a missing field gives the "not applied" note.
- **Multi-row card:**
  - no group: values stacked; with group: lines sorted largest first, capped at the line count;
  - 5th value refused; line count outside 1–20 refused;
  - clicking a line filters other blocks in the tab.
- **Note:**
  - `{Sum of Amount}` shows the number; a renamed label with a filter shows its own number;
  - a typo shows ⚠ with the reason; the note still saves;
  - Insert value puts the text at the cursor (view returns the right token).
- **Old blocks:** a `kpi` block / `[[…]]` value shows the "older version" message; such a recipe still loads.
- **Recipes:** cards, multi-row cards and notes round-trip.
- **Export:** HTML shows the card number, the multi-row lines and the note values.
- Old KPI / `[[…]]` tests are removed or moved to cards; the full suite passes.

## Done when
- All tests pass.
- Checked in the demo browser: add each block, the field → measure picker, Insert value, filters and clicks, a phone width.
- `/code-review` has been run and its findings fixed.
- The "Current phase" line in `CLAUDE.md` has been updated.

## Notes from the build
- **One picker** (`value_picker.py`, `partials/value_picker.html`) serves cards, multi-row cards and a note's Insert. It is re-drawn by the server on every change, so lists only offer what fits.
- **"Only rows where"** uses the dashboard filter's tests (is one of with ticks, contains, =, between, last … days…), not the query screen's whole filter box. Ticking values does not redraw the picker; **Done** does.
- **Number format** (12,345 / ₹ 12,345 …) is picked per value, so a card can show ₹.
- **Group by a date** gives one line per month.
- **Multi-row card from a saved query**: its first Group by gives the lines and its first 4 numbers the columns. Lines of an SQL query can't be clicked (there is no field to filter by).
- **✎ on a card** changes its title, small line and "Show full number"; on a multi-row card, its title and lines to show. To change the numbers, remove the card and add a new one.
- **Notes:** a `{…}` typed by hand is read as `{Measure of Field}` (e.g. `{Distinct Count of Item}`, `{Count of rows}`, or a total formula's own name). Inserted values are kept only while their `{name}` is in the text.
- **Old recipes:** a `kpi` block loads and says "from an older version"; old `[[…]]` note values are dropped and show "⚠ older value".
- Tests about KPIs moved to cards (same checks); `test_notes.py` was rewritten for `{…}`.
- `static/css/tailwind.css` was rebuilt for the new classes.

## Review fixes (after /code-review)
- `{…}` is a value only when it is an inserted name, reads "Something of Something" (typos get ⚠ with the reason), or is a total formula's name. Other braces stay text, e.g. `{customer_id}`.
- A note shows at most 10 live values, typed ones included; the 11th says why.
- A multi-row card from a saved query asks it largest-first with the card's own line count (not sorted after the row cap), and both kinds say "Showing the top 10 lines; there are more."
- ₹ 99,99,999 shows as ₹ 1 Cr, not ₹ 100 L.
- Recipes: a typed `{Sum of Amount}` follows a combined dataset's renamed column.
- A total formula's hint says `{Margin %}`; preview problems are logged; changing a note's dataset before opening ＋ Insert value no longer throws a JS error.
- Kept as is: the multi-row card's small table (at most 20 lines, no search / sort / pages / CSV) is drawn by hand, not with django-datatable. It is a card, not a data table.

## Browser check fixes (2026-12-03)
- **Table in a block vanished on sort / clear filter**: django-datatable writes those links as `?sort=…`, so they went to the dashboard page. Fixed in django-datatable 0.4.1: its links now start with `base_url` (the block's own address). my-insights is on 0.4.1.
- **Common filters**: only Edit mode adds or removes them (+ Add filter, ✕, Remove all). On the dashboard people change the values only; with no filters there is no bar.
- **Row height in Edit mode**: a block's body now has the row's height (S / M / L), so a change shows at once.
- **Colour**: moved into the ✎ box (saved with its Save; Cancel puts it back). The 🎨 menu is gone: its picks were never saved.

## Browser check again (2026-12-04)
All fine: card (field → measure, ₹ format, "Only rows where", hover number), multi-row card (group, 2 numbers, 3 lines,
"there are more"), note with ＋ Insert value and a ⚠ typo, line clicks, common filters, tab Filter block,
"Not filtered by Status (no such field)", ✎ title and colour, row height, ⤓ HTML, phone width. Numbers matched the CSV.
- Small, left as is: on an S row, a card with a "Not filtered by …" badge is 14 px taller than the row, so it scrolls a little.

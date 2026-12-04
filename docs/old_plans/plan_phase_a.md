# Plan: Phase A, Query Builder cleanup + shared measures

Status: **Phase A done** (23 tests in `tests/test_phase_a.py`, 867 in all; checked in Chrome on the demo).
The plan for the earlier phases (13b, 13c, 14) is in `plan_phase13_14.md`.

Build order for the new work: **A** (this) → B dashboard builder (rows/blocks, tabs, table tiles) → C Ask AI with `@` → D Upload reuses transform-data. B, C and D get planned one at a time, later.

## Why
- Drag and drop in the Query Builder is extra: the **+ Add** menu on each box already does the same job. The left field list mostly takes up space.
- Cards, multi-row cards and notes (Phase B) need more measures than the 7 we have (Sum, Average, Median, Count, Count unique, Min, Max). We build **one shared list** now, so every part of the app uses the same definitions.

## A1. Query Builder: no drag and drop

| Today | After Phase A |
|---|---|
| Left list of every field, drag into boxes | List removed. Fields are added only with **+ Add** |
| + Add menu, no search | + Add menu has a **search box** at the top ("amo" → Amount) |
| ⠿ handle to drag items into a new order | **↑ ↓** buttons on each item (no ↑ on the first, no ↓ on the last) |
| "Drag a field here…" hints | "Use + Add…" hints, e.g. "Use + Add. Example: Branch → one row per branch." |

- The left card keeps only:
  - the **Dataset** picker (as today)
  - **ƒ Calculated fields**: only calculated fields are listed, each with ✎ (change) and ✕ (remove), e.g. `ƒ Profit ✎ ✕`, plus the **ƒ New calculated field** button
- ∑ Count of rows stays in the Values + Add menu (it is already there).
- The type icon (# number, Aa text, 📅 date) stays in front of each name in the + Add menu.
- ↑ ↓ work in Group by, Values, both filter boxes and Sort. Each is a normal submit (`move_up:<key>` / `move_down:<key>`), so the result updates like any other change.
- Remove: SortableJS from the query page, the `drop_action` hidden input and its JS, `data-field` / `data-zone` drag code. The builder-width handle (between builder and result) stays: it resizes, it does not drag fields.
- Rows keep their ✕ remove button. There are no chips (decided: not needed).
- The page subheading changes from "Drag fields into the boxes…" to "Use + Add on each box. The answer updates as you go."

## A2. Shared measures (one list)
A new module `my_insights/measures.py` holds every measure: key, label, tooltip, which column types it works on, and how to work it out (SQL).
The Query Builder's **Values** box uses it now. Cards, multi-row cards and notes use it in Phase B.

| Column type | Measures |
|---|---|
| Number | Sum, Average, Min, Max, Median, Std Dev, Count, Distinct Count, First, Last, Range, % of Total, Count of Blanks |
| Text | Count, Distinct Count, First, Last, Most Common, Least Common, Count of Blanks, Longest length, Shortest length |
| Date | Count, Earliest, Latest, First, Last, Range in days, Distinct Days, Distinct Months |
| Yes/No | Count Yes, Count No, % Yes |

Rules (confirmed):
- **Count** = rows where the field is not blank (same as today). **Count of Blanks** = rows where it is empty.
- **First / Last** = the first / last value in the file's order (row 1 of the upload first). In a query: the first / last in each group.
- **Range**: numbers = Max − Min. Dates = Latest − Earliest, in days.
- **Most / Least Common**: on a tie, the A → Z first value wins.
- **% of Total**: this group's share of the total of all rows after the filters, before "Top N". Example: Delhi 25 of 100 → 25%.
- **% Yes** = Yes ÷ (Yes + No). Blanks are left out.
- Old measures keep their old column headings ("Count unique of Branch", "Max of Date"), while the dropdown shows the new words (Distinct Count, Latest). A dataset made from a query names its columns after the headings, so new headings would break what is built on it. Min / Max still work on yes/no for old queries, but are not offered for it.
- Old keys stay the same (`sum`, `avg`, `median`, `count`, `count_unique`, `min`, `max`, plus `rows` and `formula`). So saved queries, recipes and dashboards keep working. New measures only add new keys.
- Each measure gets a tooltip in the Values dropdown, e.g. Std Dev: "How spread out the values are; small = close to the average".
- Number format: whole numbers for counts; 2 decimals for Average, Median, Std Dev and %; a % sign for % of Total and % Yes; dates stay dates (Earliest, Latest, First, Last of a date).
- The default stays the same as before: numbers → Sum, everything else → Distinct Count (e.g. 3 branches).
- Recipes accept every new key (`recipe.AGGREGATIONS` is built from the shared list).

## Not in Phase A
- Formula functions inside calculated fields (`SUM([x])`, `MEDIAN([x])`) stay as they are.
- AI query writing, the SQL query screen and dashboard KPI tiles: no change.
- Cards, multi-row cards and notes with `{Sum of Sales}`: Phase B.

## Files (expected)
- New: `my_insights/measures.py`
- Change: `querying.py` (use `measures`, keep `AGGREGATIONS` as a thin alias so the other modules still work), `query_views.py` (move up/down actions, drop `drop_action`), `recipe.py` (accept the new keys), `templates/my_insights/query.html` (remove the drag JS, new subheading), `partials/query_screen.html` (remove the field list, add the calculated-fields list and ↑ ↓), `partials/query_add_menu.html` (search box), `partials/query_filter_row.html` (↑ ↓ instead of ⠿)
- Docs: `docs/project.md` step 3 ("by dragging fields…" → "+ Add"), `docs/user_guide.html`

## Tests (new file `tests/test_phase_a.py`)
- Every measure on a small dataset with a known answer, e.g. Sales 10, 20, 30, blank → Sum 60, Average 20, Count 3, Count of Blanks 1, Range 20, Std Dev 10, First 10, Last 30
- Text: Most Common / Least Common with a tie (A → Z wins), Longest / Shortest length
- Dates: Earliest, Latest, Range in days, Distinct Days / Months
- Yes/No: Count Yes, Count No, % Yes with blanks left out
- % of Total with a filter and with Top N (share still counts all filtered rows)
- Each measure is offered only for its column types (no Sum on text)
- Move up / move down in each box; the first item can't move up
- The query page has no SortableJS, no `data-field` list, and no "Drag" text; + Add has a search box
- Calculated fields: listed with ✎ ✕; New calculated field still opens the popup
- An old saved query and an old recipe (`count_unique`, `avg`) still load and give the same answer
- The full suite (776 tests) still passes

## Done when
All tests pass, the page has been checked in the demo browser, `/code-review` has been run and fixed, and the "Current phase" line in `my-insights/CLAUDE.md` has been updated.

## Review fixes (after /code-review)
- Total filters ("Totals of values") now test the grouped result, after every value is worked out. So a "% of Total" stays a share of all groups, and it can be filtered too, e.g. % of Total > 30.
- Across cells are worked out for every group first and then cut to the shown groups, so a "% of Total" cell matches the plain table.
- Picking a number format keeps a percent value's % sign (₹ is dropped).
- Old headings kept (see above); Min / Max on yes/no kept for old queries.
- + Add search: the "Totals of values" heading hides when none match, and "No field matches “…”" shows.

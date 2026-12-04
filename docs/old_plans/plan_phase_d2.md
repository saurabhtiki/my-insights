# Plan: Phase D2, recipes replay the transform

Status: **built (2026-12-04)**: 15 tests in `tests/test_phase_d2.py`; transform-data +13 (1194), FinData 319 with the
new transform-data. `/code-review` done and its 10 findings fixed. Browser check done (desktop + phone): next month's
Excel with a moved header + CSV → Apply → dashboard updated; N/A in Sales → stop → fixed in Transform Data → Send → Apply.
Grill done and confirmed (2 rounds, 12 decisions).
Earlier plans: D1 in `plan_phase_d1.md`, C2 in `plan_phase_c2.md`, C in `plan_phase_c.md`, B2 in `plan_phase_b2.md`,
B1 in `plan_phase_b1.md`, A in `plan_phase_a.md`.

Build order: A → B1 → B2 → C → C2 → D1 (all done) → **D2** (this).

## Why
In D1 a dataset sent from Transform Data is saved in a recipe like a plain uploaded file. Next month the user would have
to clean the files again by hand. D2 makes the recipe replay the cleaning:

> Load recipe → match screen: `sales.xlsx (header row 4, skip last 1)` [upload], `customers.csv` [upload],
> `orders (database)` [Fetch again] → **Apply** → steps run in the background → `sales_clean`, `customers` made →
> queries, charts, dashboards built. Transform Data opens only when something goes wrong.

## Decisions (grill, confirmed)
1. **Apply** runs the steps silently: one row per raw input on the match screen, no Transform Data page.
2. Inputs remembered: **files** (header row, rows skipped at the bottom, odd-value choice per column),
   **database** (server, database, user, password, SQL or table), **API** (address, method, headers, body, rows at).
3. **Secrets**: My Insights keeps `RECIPE_KEEP_SECRETS` (default True). Transform Data's own recipe download gets the
   same setting, default **False** (saved blank; a downloaded file travels).
4. **Stops and opens Transform Data** (raw data read, steps loaded, a message naming the problem) when a step fails,
   a sent table is not made, or a column has **new** odd values with no saved choice. All or nothing.
5. transform-data gets `run_recipe_tables(recipe, inputs) → {name: table}`; one-table `run_recipe` stays (FinData).
6. Transform Data's own page is unchanged: it only saves the new details into its recipe. No "fetch again" there.
7. **One upload box per raw file** (an Excel file with two used sheets = one box), labelled with last month's name and settings.
8. **Header moved**: try the saved row; if its names don't match last month's columns, search the first 20 rows for
   the row that does; else stop (decision 4). Bottom rows: a saved count.
9. **After a stop**: Send in Transform Data → back to the match screen, those inputs show "✓ ready from Transform Data"
   → Apply again builds the rest.
10. **Mixed recipe**: direct datasets keep today's rows; transform datasets show raw-input rows; one Apply.
11. **Transform Data not installed**: transform datasets fall back to today's match (pick a cleaned dataset), with the note
    "Steps can't run here: Transform Data is not installed."
12. **Old recipes** (saved in D1, no input details) work the old way.

## D2.A transform-data repo (change there, push, then upgrade here)
- **Remember each input**: a table keeps its `InputSource` after load (file: file name, sheet, header row, skip bottom,
  odd-value choices `{column: blank|zero|keep}`; database: `Server` fields + select/table; API: url, method, headers,
  body, rows_at). `PipelineTable` → recipe `tables[i]["source"]`. Recipe `version` bumped; old recipes still read.
- **Secrets**: `TRANSFORM_DATA["RECIPE_KEEP_SECRETS"]` (default False) for its own download; `recipe_dict(...,
  keep_secrets=)` so a host decides for itself.
- **Re-read an input**: `read_input(source, file_bytes | None, typed_secrets) → (frame, problem)`, using data-core
  (`load_file` with header row / skip bottom, `reading(...).rows(select)`, `fetch_json`). Header moved → search the
  first 20 rows. New odd values without a saved choice → a problem, not a guess.
- **`run_recipe_tables(recipe, inputs) → {output: frame}`**; raises `RecipeFailed` (step number, message).
- Tests: each source kind remembered and in the recipe; secrets blank/kept; re-read with the same settings; header moved;
  new odd values flagged; several outputs; one-table `run_recipe` and the host hand-off unchanged; old recipe reads.

## D2.B my-insights
- **Save**: a Transform Data dataset's recipe entry gets `transform` = {group, output, the Transform Data recipe}
  (secrets by `RECIPE_KEEP_SECRETS`). Datasets of one transform share one recipe (stored once per group).
- **Match screen**: per transform group, one row per raw file (upload box) / database / API (Fetch again, secrets asked
  when blank). "✓ ready from Transform Data" after a stop-and-Send. Not installed / old recipe → today's row.
- **Apply**: read inputs → `run_recipe_tables` → datasets (same loader as D1) → rest of the recipe as today.
  All or nothing. A problem → Transform Data opens via `open_for_host` with the read tables + steps, `context` marks the
  pending recipe; `take_tables` stores the result and returns to the match screen.
- Docs: `project.md` recipes, `user_guide.html`, README (new setting).

## Tests (`tests/test_phase_d2.py`)
- Saved recipe carries the transform (once per group); secrets blank when `RECIPE_KEEP_SECRETS=False`.
- Apply with new raw files → datasets rebuilt, query + dashboard card show the new numbers.
- Database and API inputs fetched again (fakes, as in the C-phase tests).
- Header moved → still works. New N/A in a column → stop → Transform Data opens with the data → Send → match screen
  "ready" → Apply → done.
- Mixed recipe; not installed → cleaned-dataset row + note; old D1 recipe → old way.
- Full suites pass in my-insights, transform-data and FinData.

## Done when
- All tests pass in the three repos.
- Browser check: save recipe → new month's messy Excel + CSV → Apply → dashboard updated; one stop-and-fix path.
- `/code-review` run and fixed. "Current phase" in `CLAUDE.md` updated.

## Notes from the build
- The Transform Data recipe keeps `version` 1: `source` is an extra key, so older copies of Transform Data still read it.
- Every input remembers its odd-value choices; a column left as text counts as "keep", so only *new* odd values stop a replay.
  After a stop, those columns are marked "keep" in the steps sent back, so next month they don't stop it again.
- The raw files picked on the match screen stay in memory until Apply / Cancel (like an upload waiting to be checked);
  after a stop they are dropped (Transform Data has the data).
- A replay makes **new** datasets (as an upload of next month's file does); the recipe then points at them.

## Review fixes (after /code-review)
- Damaged `transforms` (tables not objects, no file name, an output the steps don't make) are refused on load.
- Unreadable steps, Transform Data without its addresses, an output not made: a message on the match screen, never a 500.
- The steps' tables go through the same row and memory limits as a Send.
- Picks made on the match screen survive a trip to Transform Data; an output renamed in capitals is still "ready".
- Nothing made by the replay is left behind on any error; an empty file pick never replaces a file given before.
- Saving uses the newest steps of a group (the recipe that makes most of its tables).

## Browser check fixes
- Phone width: the raw-files box was wider than the screen (a fieldset does not shrink by itself); it now wraps.

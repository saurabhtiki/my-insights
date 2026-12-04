# Plan: Phase D1, Upload & transform

Status: **built (2026-12-04)**: 21 tests in `tests/test_phase_d1.py`, 1004 in all; transform-data 1181
(pushed, `9360c03`); FinData 319 with the new transform-data. `/code-review` done and its 9 findings fixed.
Browser check done (2026-12-04, desktop + phone 390 px): see "Browser check" below.
Earlier plans: C2 in `plan_phase_c2.md`, C in `plan_phase_c.md`, B2 in `plan_phase_b2.md`, B1 in `plan_phase_b1.md`, A in `plan_phase_a.md`.

Build order: A → B1 → B2 → C → C2 (all done) → **D1** (this) → D2 recipes replay the transform next month.

## Why
Step 1 loads a file, an API or a database straight in. Messy data can't be cleaned there:
a title above the header, a `Total` row at the bottom, `N/A` in a number column, two files to join first.
Transform Data (our sister add-on) already does all of that. D1 makes it a door into My Insights:

> Step 1 → **Upload & transform** → Transform Data opens → add `sales.xlsx` + `customers.csv` (or a database / API)
> → steps: join on Customer ID, `Profit = [Sales] - [Cost]` → tick `sales_clean` and `customers`
> → **Send to My Insights** → both are datasets in Step 1 → queries, charts, dashboards as usual.

## Decisions (grill, confirmed)
1. A **4th tab** in Step 1 beside Upload files / From API / From database. Today's direct upload is **unchanged**.
2. Transform Data hands back **several tables**, picked with ticks. This is a change in the transform-data repo;
   FinData's one-table hand-off keeps working as it is.
3. Inside Transform Data every source is offered: **files, database, web API**.
4. **Change steps later**: a dataset that came from Transform Data shows **Change steps**. You pick the raw files again,
   Transform Data opens with the steps ready, you edit, Send, and the datasets are **replaced under the same names**,
   so queries, charts and dashboards keep working. Raw files are not kept in memory.
5. **Optional install**: `uv add "my-insights[transform]"` (brings transform-data, data-core and pandas).
   The tab shows only when it is installed and `ALLOW_TRANSFORM` is on (default on).
6. **D2 (next)**: recipes replay it next month. Transform Data's recipe learns each input's source
   (database / API connection, header row, rows skipped at the bottom, odd-value choices; same "blank secrets" rule).
   My Insights' recipe carries it. Apply runs the steps silently and opens Transform Data only if a step fails.
7. Dropped: the row picker / odd values inside My Insights' own upload (Transform Data's upload already has them).

## D1.A transform-data repo (change there, push, then upgrade here)
- `open_for_host(..., several=False, return_hook=None)`:
  - `several=True`: the page shows **ticks** instead of the one-table list, pre-ticked with the recipe's outputs
    (else the tables the steps made). Button: "Send 2 tables to My Insights".
    The hook gets `{name: DataFrame}` and the recipe with `outputs` = the ticked names.
    None ticked → "Tick at least one table to send."
  - `return_hook`: a dotted path for this open only (falls back to `TRANSFORM_DATA["RETURN_HOOK"]`),
    so My Insights and FinData can live on one site.
  - `several=False`: exactly today's behaviour.
- Opened with **no tables**: "Add data" (file / database / API) stays on the page in host mode, so the user can add
  several sources. With a recipe's steps waiting, the page lists the input tables it still needs.
- Tests there: several ticks → hook gets a dict; none ticked refused; one-table path unchanged; per-open hook used;
  empty open shows Add data.

## D1.B my-insights
- **Settings**: extra `transform`; `ALLOW_TRANSFORM = True`; tab shown only when `transform_data` is installed and in
  `INSTALLED_APPS`. Demo installs it (`/transform/`), `DATA_CORE` limits copied from `MY_INSIGHTS`, Tailwind scans its templates.
- **`transform_link.py`**:
  - `open_transform(request, recipe=None, replacing=())` opens Transform Data empty, for "My Insights", several tables.
  - `take_tables(request, recipe, tables, context)` (the hook): each table → a dataset through the normal loader
    (`write_raw` + `_build_dataset`, column types from the table, an empty table is kept). All or nothing.
    Too big / out of memory → the message shows on the Transform Data page and nothing is added.
    A name that came from the same transform is **replaced in place** (`swap_in_fresh`); another name is new
    (a clash with unrelated data gives "sales (2)"). Exceptions rules run after. Message:
    "Loaded from Transform Data: sales_clean (1,240 rows), customers (85 rows)".
  - Each dataset remembers the transform's steps (`TransformSource`: the recipe, no data).
- **Screens**: Step 1 tab **Upload & transform** (what happens + example, button **Open Transform Data**).
  Dataset card: badge **🔧 Transform Data** (tooltip: number of steps) and **Change steps**
  (tooltip: "Pick the raw files again; the steps open ready to edit").
- **Recipes**: in D1 these are saved like normal uploaded datasets (match screen as today). Replay is D2.
- **Docs**: `project.md` item 1, `user_guide.html`, README (install + settings).

## Tests (`tests/test_phase_d1.py`)
- Tab only when installed + switched on; the URLs give 404 otherwise.
- Open → Transform Data in host mode, empty, for "My Insights".
- Two tables sent → two datasets with the right types (number, date, text, yes/no), rows and profile; an empty table kept.
- Too many rows / memory → refused on the Transform Data page, nothing added.
- Change steps → steps preloaded; sending again replaces in place: same id and name, a saved query and a dashboard
  card still work, a removed column is noted.
- Name clash with unrelated data → "sales (2)". Exceptions rules run after a send.
- End to end through Transform Data's real pages: upload CSV → one step → tick 2 → Send.
- Full suites pass (my-insights 954 + new, transform-data, FinData).

## Done when
- All tests pass in the three repos.
- Browser check: a messy Excel (title rows, Total, N/A) + a CSV → join + formula → Send 2 → query + dashboard card →
  Change steps → edit → Send → the dashboard updates. Also at phone width.
- `/code-review` run and fixed. "Current phase" in `CLAUDE.md` updated.

## Notes from the build
- Sent tables go through the normal loader, so types are worked out from the values, as for a file
  (a column of `001`-style codes stays text). Blank rows are skipped, as for a file.
- The tab also needs Transform Data's URLs; without them it is hidden.
- The demo gives Transform Data its own memory budget (150 MB) next to My Insights' (350 MB).
- `my-insights[transform]` points straight at GitHub (a host's install doesn't read our `[tool.uv.sources]`).

## Review fixes (after /code-review)
- A table with no columns: "“x”: It has no columns." instead of a database error.
- A table not ticked on Change steps keeps the **newest** steps, so opening it later can't undo newer edits.
- A table of only blank rows is kept (0 rows, its types) instead of refused with "file" wording.
- Errors name the table (`“sales”`), never the temporary `sales (new)`.
- Http404s are logged; the badge tooltip mentions Change steps only when the button is there.

## Browser check (2026-12-04, Playwright on the demo, desktop 1366 px and phone 390 px)
Passed: tab → Transform Data opened empty → `sales.xlsx` (title rows, Total, N/A) + `customers.csv` → header row 4 found,
skip last 1, N/A made blank → join + `Profit = [Sales] - [Cost]` → tick 2 → Send → both datasets (types right) →
SQL query + dashboard card (Austin 110, Leeds 45, Pune 90) → Change steps → raw files again → steps re-ran → formula
`- 10` → Send → same datasets replaced, dashboard 100 / 35 / 70. No console errors, no server errors. Phone layout fine.
Small things seen, then fixed:
- A re-send now says "Updated from Transform Data: … Queries, charts and dashboards now use the new data."
  (new tables still say "Loaded from Transform Data").
- The Step 1 tabs stay on one row and scroll sideways at phone width.
- Transform Data logs a step's missing table at INFO (normal while Change steps waits for the raw files).
- No Link hint when a dataset already has every column of the other (they were joined before sending).

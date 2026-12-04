# Plan: Phase B1, Dashboard builder (rows, blocks, tabs, filters, tables, flags)

Status: **Phase B1 done** (32 tests in `tests/test_phase_b1.py`, 899 in all; checked in Chrome on the demo: tabs, drag into another row, toolbar, flags tab, phone width).
Earlier plans: Phase A in `plan_phase_a.md`, phases 13b–14 in `plan_phase13_14.md`.

Build order: A (done) → **B1** (this) → B2 cards, multi-row cards, notes with `{Sum of Sales}` → C Ask AI with `@` → D Upload reuses transform-data.
B2 is grilled and planned after B1. Until then, today's KPI and note tiles keep working as they are.

## Why
Today a dashboard is one long grid of tiles with 4 widths and a packing trick. Users want:
- a simple layout: rows with equal blocks;
- tabs;
- filters per tab;
- tables of raw data;
- a place for exceptions.

## B1.1 Rows and blocks

| Today | After B1 |
|---|---|
| Tiles, each ⅓ / ½ / ⅔ / full wide, packed | **Rows**. Each row holds 1 to 5 **blocks**, all the same width (100%, 50%, 33%, 25%, 20%) |
| Each tile short or tall | Each **row** has one height: **S** (~140px, one number), **M** (~340px, a normal chart), **L** (~540px, a tall chart) |
| Packing script | Removed. Rows are plain flex rows. On a phone every block is full width |

- **Heights are fixed.** Content taller than its block scrolls inside the block. Tables show 10 rows a page in S and M, and 25 in L.
- **Widths come from the count.** Add a third block to a row and all three become 33%. There is no width menu and no question.
- **Edit mode controls:**
  - drag a block by ⠿, inside its row or into another row; it takes that row's width and height;
  - a **full row** (5 of 5) refuses the drop: "This row is full (5 blocks). Drop it in another row.";
  - each row has **＋ Add block** (hidden when full), an **S M L** height pick, **↑ ↓** to move the row, and **✕** to remove it;
  - a row left empty shows "Empty row" until it is removed;
  - **＋ Add row** sits at the bottom of each tab;
  - each block has **Move to tab…** and ✕.
- **Block kinds (B1):** Chart, Table, KPI, Note (all as today), plus three new ones: **Filter**, **Flag counts** and **Flagged rows** (below).
- The 40-block limit stays, counted across all tabs.

## B1.2 Tabs
- Every dashboard has at least one tab. The tab bar is always shown.
- Up to 10 tabs.
- In Edit mode you can:
  - **＋ Add tab** (a plain tab, or **Exceptions & Flags**);
  - rename a tab;
  - move it **← →**;
  - delete it, after a confirm: "Delete tab “Sales” and its 6 blocks?";
  - keep at least one tab, since the last one can't be deleted.
- The open tab is kept in the address (`?tab=2`), so a link opens the same tab.
- Only the open tab's blocks load. The other tabs load when you click them.

## B1.3 Filters
- **Common filters** are today's filter bar. It moves above the tab bar and applies to **every tab**.
- **Tab filters** are **Filter blocks**. A Filter block holds one field's test, e.g. "Branch is one of Delhi, Pune", and applies only to the blocks in **its own tab**.
- Common and tab filters combine with AND. Example: common Year = 2026 and tab Branch = Delhi means 2026 Delhi rows.
- **Click filters** (clicking a bar or slice) apply only inside the tab you clicked in.
- If a block's data doesn't have the filter's field, the block ignores that filter and shows a small note: "Branch filter not applied (no such field)". This is today's behaviour.
- Flag blocks ignore every filter and show the same kind of note.

## B1.4 Table block: dataset or query
- The source picker has two choices:
  - **Dataset**: "raw rows, as uploaded". Example: every sale line.
  - **Query**: "calculated results". Example: total sales per branch.
- A dataset table shows every column, with search, sort and pages.
- Every table block shows django-datatable's toolbar with **S / M / L** row density, **Lines**, and **Columns** (hide or show columns).
  - These are switched on with the package's own options (`density_switch`, `border_toggle`, `column_toggle`).
  - We don't change the package.
- Filters and click filters work on a dataset table too, since a dataset table has the same fields.

## B1.5 Exceptions & Flags tab
- A **new** dashboard gets an "Exceptions & Flags" tab when Exceptions is switched on (`ALLOW_EXCEPTIONS`).
- Old dashboards don't get one, but **＋ Add tab → Exceptions & Flags** adds it.
- It is a normal tab: you can edit it, add blocks to it and delete it.
- It starts with two rows:
  - **Flag counts**: open flags by severity, e.g. High 4 · Medium 12 · Low 3. Each number links to the Flagged page.
  - **Flagged rows**: a table of open flags (severity, rule, reason, row id, group, amount) with the datatable toolbar.
- Both blocks show only flags from the **datasets this dashboard uses**, matched by dataset name.
- The tab name shows a count badge of open flags, e.g. "Exceptions & Flags (19)".
- When Exceptions is switched off, flag blocks say "Exceptions & Flags is switched off on this server."

## B1.6 Old dashboards, recipes, export
- **Old dashboards** (made before B1) open in a single tab, "Overview". **Each old tile becomes its own row**, in the same order. This is the simple way: nothing is guessed.
  - Row height: KPI and note tiles get S, short tiles get M, tall tiles get L.
  - You can then drag blocks together, e.g. three KPIs into one row.
- **Recipes:** old recipes still load, converted the same way. New recipes save tabs, rows and the new block kinds. A dataset table block is saved by the dataset's name, like other recipe items.
- **⤓ HTML export:** every tab, one after another, each under its tab name, with rows laid out as on screen.
- **Add to dashboard** (from the chart or query screen) adds a new full-width M row at the bottom of the **first** tab.

## How it is stored (in memory, as today)
```
Dashboard
  filters        common filters (as today)
  tiles          every block (as today, plus kinds filter / flag_counts / flag_rows)
  tabs           [Tab(tab_id, name, rows=[Row(row_id, height S|M|L, tile_ids=[3, 7])])]
DashboardTile adds: source (query | dataset), dataset_id, filter (one FilterItem)
```
A tile's old `width` and `height` are used once, when an old dashboard is converted, and are then ignored.

## Not in B1
- New **cards**, **multi-row cards** and notes with `{Sum of Sales}`: these are B2.
- Ask AI and the Upload changes: these are C and D.

## Files (expected)
- `workspace.py`: `DashboardTab`, `DashboardRow`, new tile fields.
- `dashboard.py`:
  - converting old dashboards;
  - row and tab helpers (add, move, full-row check);
  - tab filters;
  - dataset tables;
  - flag blocks.
- `dashboard_views.py`:
  - tab actions: add, rename, move, delete;
  - row actions: add, height, move, remove;
  - block move (drag, and Move to tab);
  - the table toolbar;
  - the filter block.
- `recipe.py` (tabs and rows; old recipes converted), `export_views.py` (tabs) and `urls.py`.
- Templates:
  - `dashboard.html`: the tab bar, and the packing script removed;
  - `partials/dashboard_grid.html`: rows instead of the packed grid;
  - `partials/dashboard_tile.html`: the filter block and the flag blocks;
  - `partials/add_tile_dialog.html`: the source picker and the new kinds;
  - `dashboard_export.html`.
- Docs: `docs/project.md` (dashboard step) and `docs/user_guide.html`.

## Tests (new file `tests/test_phase_b1.py`)
- **Rows:**
  - add a block and widths share out (3 blocks → 33%);
  - a 6th block is refused;
  - dragging into a full row is refused with the message;
  - a moved block takes the new row's height;
  - move a row up or down, and remove it.
- **Tabs:**
  - add, rename, move, delete with its blocks;
  - the last tab can't be deleted;
  - the limit is 10;
  - `?tab=` opens that tab;
  - Move to tab works.
- **Filters:**
  - common filters reach every tab;
  - a tab filter reaches only its own tab;
  - common AND tab combine (Year 2026 + Delhi);
  - a missing field gives the "not applied" note;
  - clicks stay in their own tab.
- **Table:**
  - a dataset table shows raw rows, and filters apply to it;
  - the toolbar has S/M/L, Lines and Columns, for both a dataset and a query table.
- **Flags:**
  - a new dashboard gets the tab when Exceptions is on, and not when it is off;
  - counts by severity cover only this dashboard's datasets;
  - Flagged rows lists open flags;
  - the tab badge count is right;
  - the tab can be deleted and added back.
- **Old data:**
  - an old dashboard opens as one "Overview" tab with one row per tile and the right heights;
  - an old recipe loads;
  - a new recipe round-trips tabs and rows.
- **Export:** HTML has every tab's name and blocks.
- **Add to dashboard:** it lands in a new row on the first tab.
- The full suite (867 tests) still passes.

## Done when
- All tests pass.
- The dashboard has been checked in the demo browser: drag between rows, a full row refused, tabs, filters, a phone width.
- `/code-review` has been run and its findings fixed.
- The "Current phase" line in `CLAUDE.md` has been updated.

## Review fixes (after /code-review)
- In Edit mode, a table's search or a Filter block's Apply no longer also saves and redraws the whole tab (only the tab's own form saves the layout).
- A tab removed in another window is never swapped for another tab: Delete / Rename / ← → say "That tab was removed. Reload the page."
- ＋ Add block only adds to a row of the open tab.
- A "% of Total" value is not offered for KPIs and note values (one grand total is always 100%).
- From Phase A: % values keep their % sign with 0 or 1 decimals too (charts and Excel), and an old Min / Max of a yes/no field stays in its dropdown so a later change keeps it.
- Flag-block problems are logged before they are shown.
- Kept as is: the HTML file writes its flagged-rows table by hand, like its other tables (the file has no server behind it, so django-datatable can't run there).

## Notes from the build
- Old test files about tiles and filters run with Exceptions off (`no_flags_tab` fixture), so new dashboards there have no flags tab; the flags tab is tested in `test_phase_b1.py`.
- `static/css/tailwind.css` was rebuilt (`tools/build_css.ps1`) for the new row and height classes. A host app rebuilds its own Tailwind (README step 5).

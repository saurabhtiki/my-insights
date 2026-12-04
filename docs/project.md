# My Insights: Project Requirements and User Flow

## Purpose
My Insights is a reusable Django add-on. Users upload 1 or more tabular data sets (CSV or Excel), explore it, and build their own queries, charts, and dashboards without writing SQL. It plugs into host Django applications (for example, Stock Audit).

## Core principles
- **No data at rest:** uploaded data lives in memory only. It is never stored in the database or on disk. One exception: Exceptions & Flags (item 8) saves rules, tasks and the flagged rows' id, group, amount and message in the host's database.
- **Dynamic:** any dataset, any columns, no schema setup.
- **Self-service:** users build everything themselves.
- **Reusable:** configured per host app through a single settings block.
- **Add-on scope:** data in → build → output. The add-on stores nothing, except Exceptions & Flags rules and tasks (item 8). Users, permissions, and storage belong to the host app.

## Engine
- DuckDB, in memory only. Nothing is written to disk.
- One session = one in-memory database. It is deleted on logout or timeout.
- Designed for 1–5 concurrent users per server. The app warns when memory use is high.

## User flow

1. **Upload**
   The user uploads one or more CSV, Excel or JSON (`.json` / `.jsonl`) files, or imports JSON from a web API (GET/POST, headers, body; fetched on click, with a **Refresh** button). Nested JSON objects become dotted columns (`customer.city`), and lists of objects become linked child datasets. SQLite database files (`.db`) go in the same box: the user ticks the tables to import, and foreign keys become link suggestions. Or the user connects to a live PostgreSQL or MySQL server ("From database": host, database, user, password), ticks tables or writes one SELECT, and imports them read-only; a **Refresh** button reads them again. The password stays in the session's memory only. The app detects headers, data types, and date formats, then shows a profile of each dataset (columns, types, null counts, sample values). See "Bad data" below.

   **Upload & transform** (Phase D1, optional `my-insights[transform]`): a fourth tab opens Transform Data, where the user adds files, a database or a web API, cleans and combines them with steps (header row, odd values, joins, formulas …), ticks the finished tables and presses **Send to My Insights**. Each ticked table becomes a dataset (badge 🔧 Transform Data). **Change steps** on such a dataset opens Transform Data again with the same steps; the user adds the raw files again (nothing raw is kept), and the datasets are replaced under the same names, so queries, charts and dashboards keep working. Next-month replay through recipes is Phase D2.

2. **Relate datasets**
   The app suggests joins between datasets based on column names, types, and value overlap. The user accepts, edits, or adds joins and chooses the join type.

3. **Build a query**
   The user builds the query with each box's **+ Add** menu (with a search box) for Group by, Across, Values, Filters and Sort, and orders items with ↑ ↓ (no drag and drop since phase A). Values use the shared measures list (`measures.py`): numbers (Sum, Average, Min, Max, Median, Std Dev, Count, Distinct Count, First, Last, Range, % of Total, Count of Blanks), text (Count, Distinct Count, First, Last, Most / Least Common, Count of Blanks, Longest / Shortest length), dates (Count, Earliest, Latest, First, Last, Range in days, Distinct Days / Months) and yes/no (Count Yes, Count No, % Yes). Cards and notes use the same list. They can add date ranges, group-by fields, aggregations, and calculated fields. A calculated field is a new column made from a formula, for example `Profit = Sales - Cost`. Results appear in a table with a live preview.

4. **Visualize**
   The user turns the result into a chart: bar, horizontal bar,Stacked Bar / Column Charts, line, area, pie, Donut ,catter, or combo with multiple axes. Charts update as the query changes. A **Number format** (Auto, Full, K, L, Cr, M) and **decimals** (0–2) set how numbers on the chart and its axis look (Phase C2); hover always shows the full number, and % values keep their %.

5. **Dashboard(HTML)**
   The user builds a dashboard from **tabs** of **rows**. Each row holds 1 to 5 **blocks** of equal width (100%, 50%, 33%, 25%, 20%) and has one height (S, M or L); on a phone blocks stack full width. A block is a chart, a table (a dataset's raw rows or a saved query's results, with the datatable toolbar: S/M/L, Lines, Columns), a **card**, a **multi-row card**, a note, a tab filter (in the filter panel, for its own tab only), or a flag block (Flag counts, Flagged rows). A card shows one number, picked **field → measure** straight from a dataset (e.g. `Amount` → `Sum` = ₹ 1.2 Cr; only measures that fit the field are offered) or a saved query's value, with an optional "Only rows where" (up to 3 tests). Big numbers are short (₹ 1.2 Cr, 45.3 L) with the full number on hover, or in full with "Show full number". A multi-row card shows 1–4 numbers stacked, or one line per group (top 1–20, largest first); clicking a line filters the other blocks in the tab. A note picks one dataset and shows live values written `{Sum of Amount}`: **＋ Insert value** builds them (field → measure → optional tests and name), or they are typed by hand; one that doesn't fit shows ⚠ and why. Since Phase C2 a note value can also come from a saved query (`{Sales by mode — Sum of Sales}`): the same number a card from that query shows (its total, groups left out). (Phase B2 replaced the KPI block and `[[…]]` note values; old ones say "from an older version".) Blocks are dragged between rows (a full row refuses the drop), rows move ↑ ↓, and blocks move to another tab. Filters sit in a **filter panel** left of the blocks (Phase C2; « folds it away, a Filters button opens it on a phone): **Common filters** apply to every tab (added or removed in Edit mode; on the dashboard only their values change); **tab filters** apply to their tab; both combine (AND). A filter with nothing picked does nothing until a value is picked. A block without the filter's field shows "Not filtered by …". Clicking a chart element filters the other blocks in the same tab. When Exceptions is switched on, a new dashboard gets an **Exceptions & Flags** tab (open flags of the dashboard's data, with a count badge); it can be edited or deleted like any tab. Old dashboards open as one "Overview" tab with a row per tile (Phase B1).

6. **Export**
   Results export to CSV or Excel, and charts export as images,dashboards in HTML. Cells starting with `=`, `+`, `-`, or `@` are escaped so they cannot run as formulas when opened in Excel.

7. **AI assistant (optional)**
   The user adds their own AI provider endpoint and API key, selects a model, and describes the request in plain language. The AI drafts a query. It only sees dataset structure (column names and types), not the data. The user reviews every query before it runs. The key lives in the session only, never in the database. Optional "Notes for AI" map the user's words to columns (e.g. Item code = "Item no"), and the AI remembers the last 5 questions so follow-ups work ("show average also"). It also picks a chart type.
   Since phase 11c the AI writes SQL instead of filling the builder: the user picks datasets, sees the SQL with a plain explanation and the result, can change it by hand or ask for changes, and answers the AI's questions back. Users can also write SQL themselves ("New SQL query", even with AI off). A renamed dataset keeps working in saved SQL. SQL queries can be edited, charted, saved, put on dashboards (dashboard filters apply) and kept in recipes. Every SQL is checked first (one read-only SELECT, loaded datasets only, timeout). Sending 5 sample rows is an opt-in tick box, with sensitive columns left out.
   Since phase C, typing `@` in any AI box (question, Notes for AI, SQL follow-up, new rule, playbook) opens a list of datasets, each with its fields as `Dataset.field` (what is typed after `@` searches both; picking a dataset writes `@sales.` and lists its fields): `Total @sales.Amount by @sales.Branch` (names with spaces in quotes: `@"sales 2024"."Net Amt"`). Only the mentioned datasets are sent (none = all; a follow-up keeps its SQL's tables and adds new mentions; a rule keeps its Main dataset and reads the mentioned ones too), plus a line naming the exact fields. A mention close to a real name but not matching it (or quoted) stops the send with "Did you mean …"; other `@` words such as `@gmail.com` stay plain text. This replaced the dataset tick boxes and the rule's "Also use" boxes.

8. **Exceptions & Flags (optional)**
   A second top-level tab beside Dashboards. The user describes an exception in plain English ("price more than 15% below the item's 3-month average"). The AI writes the SQL, and the app shows the SQL, an explanation, counts and sample rows. The user refines it, edits named settings (3 → 6 months) without AI, then saves it as a rule with a scope and severity. Saved rules run with no AI whenever a dataset with that name is loaded or refreshed, or on **Run all**. Flagged rows show in a **Flagged** tab by severity, rows that are fixed are cleared, and rows can be waived with a reason. Each rule has a playbook of if / otherwise actions that make tasks (all rows, per group or per row) with assign to, due days and approval. The playbook is set up **with AI** (described in words; the AI fills in the form once) or **without AI** (the user fills in the form), previewed ("12 rows → 5 tasks"), then saved. After each run, new rows join the open task of their step and group; a row goes into a task only once, unless it cleared and came back. Rows in a task are marked done or waived, and fixed rows drop out; the task closes when none are open. A **Tasks** sub-tab lists all tasks (Mine / All, overdue in red), and tasks can also be made by hand from ticked rows. Nothing is sent to other systems: task templates are filled in to copy, and rows export as CSV. Rules and tasks are shared by everyone on the site and saved in the database. Full requirements: `plan_phase11.md` (phase 11).

9. **Ready-made checks (phase 12)**
   Rules without SQL or AI: on **New rule → Pick a check** the user fills in a small form and the app writes the SQL. The result is a normal rule (preview, save, runs on load, flags, waive, playbooks), and it reopens as its form. Editing its SQL or refining it with AI turns it into an SQL rule for good. The checks are general purpose (audit words appear only as examples), each with an optional "Only rows where" filter and an "Open as SQL query" button:
   - 12a: Custom filter (flag rows where your tests pass, e.g. Amount > 20000; added in 13a), Wrong format (GSTIN / PAN / IFSC / email / mobile, or a custom pattern; called Row check before 13a), Compare with usual value (history per group, or a value in other data), Duplicate (with closeness), Sequence gap, Missing match in other data, Limit (just below / above, and splitting), Missing value, Date check (weekends, last days of a period, date A before date B, outside a period).
   - 12b: Company lists (holidays, limits, keywords; shared, read fresh on every run), Trend (vs the period before, last year, a budget, or falling / rising N periods in a row), Top N / share, Round amount, Ratio, Ageing, Outlier (auto), Keyword; holidays in the Date check, a company limit in the Limit check, "most common value" in Compare.
   - 12c: New value, Quiet then active, Opposite entry (minus amount or a Dr/Cr type column), Same value in two columns (or different), Shared value (here or across two datasets), Similar names (fuzzy, % of letters alike); "outside working hours" in the Date check.
   - 13b: calculated fields belong to the dataset. **ƒ Calculated fields (n)** sits next to New query on the dataset's card and page (a popup: add, change, remove). Every check, and its "Only rows where" filter, can pick a per-row calculated field like a column (marked ƒ), e.g. compare `Gross pay` with `Gross = [Basic] + [DA]`. A rule keeps its own copy of each formula it uses, so it runs the same after the session ends; when the dataset's field changes, the reopened rule says so and offers "Use the new formula".
   - 13c: **Wrong calculation 🧮** works out what a column should be from a formula and flags rows where it isn't, e.g. `Total amount` should equal `[Amount] + [Tax]`, commission 5% / 10% / 2% by product, or `Due date` = `[Bill date] + 30`. Numbers have an allowed difference (amount and/or % of the expected value; default 1) and "Treat blanks as 0"; text ignores capitals and end spaces; dates allow N days. The formula box is the query screen's (chips, IF / SWITCH builders) with starter buttons (A + B, A × rate %, Rate by type) and "Use a saved field". "Also save as a calculated field" adds the formula to the dataset when the rule is saved. Formulas can now add days to a date (`[Bill date] + 30`).
   Full plan: `plan.md` (phase 12, 13b, 13c).

## Recipes and host hooks
- A **recipe** is a small JSON description of the whole setup: links, calculated fields, queries, charts, and dashboards. It never contains data or sample values. For API / database datasets it remembers where they came from (address, headers, server, SQL), so Apply fetches them again.
- **Save recipe** downloads a `.json` file. A host app can store recipes itself instead, through two settings: `RECIPE_SAVE` → `save(request, recipe, name)` and `RECIPE_LOAD` → `load(request, recipe_id)`. The host shows its own list and links to `/insights/recipe/load/?id=7`.
- Example: Stock Audit's "Save recipe" stores the JSON in its own table; next month the user clicks it in Stock Audit's list.
- To reuse a recipe, the user uploads the new files and loads the recipe. A match screen guesses which dataset is which (same name, then similar name with the right columns) and lets the user change it.
- Every column the recipe uses must be there. If one is missing, the screen names it (e.g. "“sales” is missing: Cost.") and Apply stays off, so no wrong report is ever shown.
- Applying replaces the current queries, charts, dashboards and combined datasets; uploaded data stays. It is all or nothing.
- Datasets sent from Transform Data: the recipe keeps its steps and how each raw input was read (header row, rows skipped at the bottom, odd-value choices; database / API). On the match screen the user gives next month's raw files (one box per file) and Apply runs the steps silently. A moved header is found; a failing step or new odd values open Transform Data with the data read, and its Send comes back to the match screen ("✓ Ready"). Without Transform Data installed, or for older recipes, such datasets are matched like uploaded files.
- Secrets (API headers, keys in the address, the database password) are kept in plain text by default (`RECIPE_KEEP_SECRETS = True`, internal use). Set it to False and they are saved empty and asked on the match screen. Fetching from a recipe follows the same safety rules as a manual import.

## Security
- The API key is kept in the session only.
- Each session's data is isolated from other users.
- Excel macros are ignored.
- API import: internal and localhost addresses are blocked (unless the host allows them), and there are timeout and size limits. API keys and headers stay in the in-memory session only.
- Exports escape formula-like cells (see Export).

## Bad data
- **Fixed automatically:** extra spaces are trimmed, dates are detected, and blank rows are skipped.
- **Rejected with a specific message:** corrupt or unreadable files, files over the limits, and duplicate or empty column names (the message names the problem and the column).
- Mixed-type columns are kept as text, and the profile flags them.

## Key limits (configurable)
- Max file size: 100 MB per file
- Max rows per dataset: 2,000,000
- Max columns: 300
- Result preview cap: 100,000 rows

## Localization
English (India) formatting: lakh/crore number grouping, ₹ currency option, dd-mm-yyyy dates, and April to March financial year presets.

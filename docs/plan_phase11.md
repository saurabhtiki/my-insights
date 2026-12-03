# Plan: Phase 11, Exceptions & Flags + SQL Ask AI (my-insights)

**Status: 11a, 11b and 11c done** (631 tests pass; 11a: 53 tests in `tests/test_rules.py`, 11b: 46 in `tests/test_playbook.py`, 11c: 33 in `tests/test_sql_query.py` plus the Ask AI tests rewritten for SQL in `tests/test_ai_assist.py`).
Note: re-uploading a file in the same session names it "sales (2)", which doesn't match rules on "sales": remove the old dataset first. (Phase 10 plan: `plan_phase10.md`.)

## Context
Users want the app to point out odd data on its own, for example "sale price is 15% below the
item's 3-month average" or "cash balance is negative". They describe it in plain English, the AI
writes the SQL, they check it, save it as a rule, and the rule then runs without AI each time
the data loads. Each rule can have a playbook that turns flagged rows into tasks.
The full requirements are in `Downloads/exception-flags-requirements.md`, and they will be copied
into `docs/project.md` as item 8. Once the better AI screen exists, it also replaces today's Ask AI
in the query builder.

## Decisions (agreed in grilling)
| # | Topic | Decision |
|---|---|---|
| 1 | Storage | Rules, playbooks, runs, exceptions, tasks and the audit log go in the Django DB (new models). An exception keeps only row_id, group, amount, message and details, never the whole row. Data loaded in DuckDB stays in memory as today. |
| 2 | Phases | **11a** rules, **11b** playbook and tasks, **11c** SQL Ask AI in the query builder. Each phase is built, tested and reviewed on its own. |
| 3 | AI writes SQL | It writes SQL for rules (11a), and for the query builder too (11c). Every query is checked before it runs: one read-only SELECT, only loaded datasets, a timeout. |
| 4 | Sample rows | Off by default. A tick box sends 5 sample rows, and the user can untick sensitive columns. |
| 5 | Tab | Two top-level tabs: **Dashboards** (today's home, datasets, dashboards) and **Exceptions & Flags**. |
| 6 | Builder SQL | The AI always answers with SQL (11c). An SQL query can be run, edited by hand, charted, saved, put on a dashboard and kept in recipes, and dashboard filters apply too (filtered at the tables; see 11c decision 4). |
| 7 | row_id | The user picks a key once per dataset (e.g. `Invoice no`, or `Invoice no + Line`). With no key, the row number is used and a warning is shown. |
| 8 | Users | Created, approved and waived by come from the host's logged-in user (or "anonymous"). Assign to is free text, with suggestions from names used before. No new roles. |
| 9 | Sharing | Everyone on the site sees the same rules and tasks. |
| 10 | Run when | A rule belongs to a dataset **by name** (e.g. "Sales"). Loading or refreshing that dataset runs its active rules with no AI, and a **Run all** button does the same. A missing column puts the rule in "needs attention", never "0 flagged". |
| 11 | Highlight | A new **Flagged** tab on the dataset page lists only flagged rows, coloured by severity, with the reason on hover and filters by rule or severity. Flagged rows in the first-100 preview are coloured too. |
| 12 | Old Ask AI | Replaced in 11c by the SQL Ask AI. Notes for AI and the 5-question memory stay. The builder boxes stay for hand-made queries. |
| 13 | Sending | Nothing is sent to other systems. A task's template is filled in for the user to copy, and its rows can be exported as CSV. "Approval needed" means the task can't be started or closed until someone approves it. |
| 14 | Row cap | No cap on flagged rows saved per run (the user's choice). We log the count and show it. |

## Phase 11a: rules (build first)
**The flow, with example 1 ("price 15% below 3-month avg"):**
1. In the Exceptions & Flags tab, press **New rule**. Pick the dataset(s), and optionally pick key columns and add notes ("use net_price, skip returns"). Tick sample rows only if you want them sent. Type the rule.
2. The AI answers in JSON with:
   - the SQL;
   - a plain explanation;
   - named settings (`months = 3`, `pct = 15`, written as `$months` and `$pct` in the SQL);
   - the columns it needs;
   - or a clarifying question.
3. The SQL is checked, then run. The screen shows the SQL, the explanation, "rows checked 12,400 · flagged 37", sample flagged rows and a few unflagged rows for comparison.
4. You can **Refine** ("ignore invoices below 1,000"), which sends the old SQL and the new instruction to the AI. You can also change the settings in a small form (3 → 6 months) without the AI.
5. **Save**: give a name, scope, severity and the active flag. The rule gets version 1, and any later edit makes a new version.

**Running:** on load or refresh, and on Run all, the app runs the stored SQL with the stored settings. It saves a Run row, adds new exceptions, and marks the ones that no longer break the rule as **cleared**. Waived ones stay waived. A failed run is shown as failed.

**Waive:** pick exceptions and give a reason (required). The audit log records who and when.

## Phase 11b: playbook and tasks
- Actions are ordered as if / else-if / otherwise. Each action has: a condition (column op value, combined with AND/OR, ops `= != > >= < <= IN, NOT IN, BETWEEN, IS NULL, contains`), the task, the grouping (all rows / per group / per row), group by, assign to, due days, approval, and a template.
- You can describe the playbook in plain English. The AI turns it into these fields once and you confirm. Conditions are stored as settings and checked in Python, never as SQL.
- A preview shows the split: "12 rows → action 1, 30 → otherwise".
- After each run, tasks are made in code with no AI. Cleared rows drop out of open tasks, and a task closes when all its rows are done or waived.
- You can also make a task by hand from selected flagged rows.
- My tasks / All tasks lists. Each task shows its rows, a CSV export and the filled template.

### 11b decisions (agreed in grilling)
| # | Topic | Decision |
|---|---|---|
| 1 | Where | A **Playbook** section on the rule's page, saved on its own. Changing it does not bump the rule version, and the change goes into History. |
| 2 | Two ways | **✨ With AI**: describe it in words, and the AI fills the form once. **✍ Without AI**: fill the form yourself. Both end in the same form, checked before saving (columns exist, values fit their type, e.g. amount is a number). |
| 3 | Repeat runs | One open task per rule + action + group. New rows join that open task, and a new task is made only once the old one is closed. |
| 4 | Row states | A row in a task is **open**, **done**, **waived** (reason required, which also waives the flag) or **cleared** (the data was fixed). The task closes on its own when no open rows are left. |
| 5 | Once only | A row goes into a task once. It is tasked again only if it **cleared** and later came back. |
| 6 | Approval | The task waits in **Waiting for approval**, and its rows can't be marked done until someone approves it. Any logged-in user may approve, and who and when are recorded. |
| 7 | Lists | There are two sub-tabs in Exceptions & Flags: **Rules** and **Tasks**. Tasks filters: Mine / All, status, overdue, rule and assignee. "Mine" means "Assign to" matches the login name or full name. Overdue tasks are shown in red. Nothing is sent (no email). |
| 8 | By hand | Tick flagged rows on the rule page, then **Make task** with a title, assignee and due date. Rows already in an open task are skipped, and the app says so, e.g. "2 rows skipped: already in task #14". |
| 9 | Template | Placeholders: `{group} {count} {total} {rows} {due} {assignee} {rule}`. The task page shows it filled in, with **Copy** and a CSV of the rows. There is no AI "improve wording" in 11b. |
| 10 | Playbook changed | Open tasks stay as they are, and the assignee can be changed per task. The new playbook applies from the next run. |
| 11 | Rule deleted | Its tasks are deleted too, and the confirm box says so: "…40 flagged rows and 3 tasks". |
| 12 | Title | Automatic: "Investigate: Customer A", or "Review: all rows". It can be renamed on the task page. |
| 13 | Preview + save | Before saving, a preview shows how today's open rows would split ("12 → action 1 (5 tasks) · 30 → otherwise (1 task) · 3 → no task"). Saving makes the tasks for today's open rows straight away. |

### What we build (11b)
1. **Models and migration `0002_playbook.py`:**
   - `PlaybookAction`: rule, order, condition JSON, is_otherwise, task, grouping (all / group / row), group_by, assign_to, due_days, needs_approval, template.
   - `Task`: rule, action (null when made by hand), group key, title, assign_to, due_date, status (waiting_approval / open / closed), approved_by and approved_at, created_by, dates.
   - `TaskItem`: task, flag, status (open / done / waived / cleared), done_by and done_at. The rule that a flag sits in only one open task is kept in code.
2. **`my_insights/playbook.py` (new):**
   - `check_actions(actions, columns)`: checks the column names, the operators and the value types.
   - `matches(condition, flag)`: a pure-Python check on the row's fields (row_id, group_value, amount, message, details and the `extra` columns).
   - `split(rule)` builds the preview counts, and `apply(rule, by)` makes or extends tasks and closes finished ones. It runs after each rule run and when the playbook is saved.
   - `ask_playbook(...)` asks the AI and reuses `ai_assist._call`. The answer is only used to fill the form.
3. **Changes to `rules.py`:**
   - After `_save_flags`, call `playbook.apply`.
   - Waive and clear update the task items, and closing a task follows from that.
   - Deleting a rule removes its tasks.
4. **Views and templates:**
   - A playbook section on the rule page: the action list, the With AI / Without AI tabs, the preview and save.
   - A Tasks list built with django-datatable (filters, CSV).
   - A task page: rows (done / waive), approve, rename, change assignee and due date, the filled template with Copy, and the row CSV.
   - Make task from ticked flagged rows.
   - Sub-tabs Rules / Tasks.
5. **Docs:** update `docs/project.md` item 8, the README, and "Current phase" in `CLAUDE.md`.

### Tests (11b), with a fake AI
- **The requirements' acceptance checks:**
  - #4 per customer → one task per customer with the right rows.
  - #5 all rows → one task.
  - #6 a cleared row drops out, and the task closes when no rows are left.
  - #7 an approval task can't be worked until it is approved.
  - #9 `amount > 100` + otherwise go to the right branches.
  - #10 `department IN (A,B,C)` with no otherwise → the other rows get no task.
- A second run adds rows to the open task, and a done row is not tasked again.
- Making a task by hand skips rows that are already tasked.
- The playbook check refuses an unknown column or a text value for amount.
- The AI form-fill path works with the fake AI, and the hand-filled path works without the AI.
- Deleting a rule removes its tasks, and the template fills in correctly.
- A browser check of the playbook, tasks, approve and done.

## Phase 11c: SQL Ask AI in the query builder
Example: "sales by branch this year" → the AI writes
`SELECT Branch, SUM(Amount) AS Sales FROM Sales WHERE YEAR(Date) = 2026 GROUP BY Branch`,
with a plain explanation and the result. You save it, chart it and put it on a dashboard like any query.

### 11c decisions (agreed in grilling)
| # | Topic | Decision |
|---|---|---|
| 1 | Two kinds | A saved query is **Builder** (today's boxes) or **SQL** (an SQL box), with an "SQL" badge in lists. Old queries and recipes work unchanged. |
| 2 | One way | SQL never turns back into builder boxes. |
| 3 | Hand SQL | A **New SQL query** button lets users type SQL without AI (works even with `ALLOW_AI = False`). The same check applies: one SELECT, loaded tables only, time limit. |
| 4 | Dashboard filters | Filter the **tables first**: Branch = Pune makes the SQL run on Pune rows only (`WITH "Sales" AS (SELECT * FROM ds_3 WHERE Branch = ?)`). If no used table has the column, the tile says "Not filtered by Branch". This replaces the earlier "wrap the result" idea. |
| 5 | Charts | The default x is the first text or date column, and number columns are the values. The user can change type, x, series and shown values. A date x gives a line chart. |
| 6 | Click-to-filter | Works only when the chart's x column has the same name as a real table column. Otherwise the click does nothing, and a tooltip says why. |
| 7 | KPI / note values | Use a chosen number column from the **first row**. A warning "KPI uses the first row only" shows if the query returns more rows. |
| 8 | Joins | Allowed. The query belongs to every table it uses, and removing one removes the query. |
| 9 | Calculated fields | Shown to SQL as normal columns. A renamed field is not rewritten in SQL, and the query shows which column is missing. |
| 10 | $settings | None in SQL queries (rules only). |
| 11 | Limits | New `QUERY_RUN_SECONDS = 30`. The screen shows up to `PREVIEW_ROW_CAP` rows, and export uses the export cap. |
| 12 | Recipes, query → table | Recipes store the SQL plus its table map. On load each SQL is checked, and a missing column stops the whole load (all or nothing). "Make a table from this query" works for SQL. |
| 13 | Ask AI screen | Pick tables (default: the one you came from), with an opt-in "send 5 sample rows" tick and sensitive columns unticked. **Refine** sends the old SQL plus the new instruction. The AI can ask a question back. Notes for AI and the 5-question memory stay. `to_draft` (fill the boxes) is removed. |
| 14 | Table renamed | The query keeps a map {name in SQL → table id}, so `FROM Sales` keeps working after a rename to "Sales 2025". The SQL box notes "Sales is now called Sales 2025". Recipes use the same map. |
| 15 | Number look | Column type (number, date, text) comes from DuckDB. Numbers get thousands separators, and table filters work by type. There's no per-column format screen. |
| 16 | Name | The AI suggests a name (e.g. "Sales by branch"), and the user can change it. Hand SQL gets "SQL query 1", "SQL query 2"… |

### What we build (11c)
1. **`workspace.py`:**
   - `SqlSpec(sql, tables: {name in SQL: dataset_id})` and `SavedQuery.sql: SqlSpec | None` (spec or sql, never both).
   - `queries_of`, `sources_of`, `built_on_query` and `remove_dataset` look at every table the SQL uses.
2. **`sql_query.py` (new):**
   - `sources(workspace, tables, filters)` gives `{name: "SELECT *, <calc fields> FROM ds_N [WHERE dashboard filters]"}`.
   - `run(workspace, sql_spec, filters, cap)` uses `sql_check.run` with `QUERY_RUN_SECONDS` and returns a `QueryResult` with `ResultColumn`s typed from DuckDB.
   - Also: the table map from names, renamed-table notes, and a `fields_used` guess for recipes and dashboards.
3. **AI (`ai_assist.py`):**
   - New SQL `INSTRUCTIONS`. The answer is `{sql, explanation, name, chart_type?}` or `{question}`.
   - It reuses `rules.describe` (samples and hidden columns), the notes and the 5-question history.
   - `to_draft` and the builder JSON checks are removed. Drafts become `SqlDraft`s.
4. **Query screen (`query_views.py` + templates):**
   - SQL mode: an SQL box, Run, explanation, a results table (django-datatable), the chart tab, Save, Refine and the follow-up question box.
   - A **New SQL query** button, and an "SQL" badge in lists.
5. **Charts (`charting.py`):** `default_chart` and `build_chart` take an SQL result: keys are column names, and x, series and values are picked from the result columns.
6. **Dashboards (`dashboard.py`):**
   - `tile_source` and `tile_query` branch for SQL: filters go into the table sources, and skipped filters are reported.
   - Click-to-filter works only on matching names, and the KPI and note values read the first row.
7. **Export, query → table, recipes:** CSV/Excel stream the checked SQL. `query_dataset._fill` runs the SQL. Recipe version 2 holds `sql` + `tables`, version 1 recipes still load, and the remaps on apply plus a dry run are all-or-nothing.
8. **`conf.py`:** `QUERY_RUN_SECONDS = 30`. The `ALLOW_AI` comment is updated (the AI writes SQL).
9. **Docs:** README (Ask AI writes SQL, and the sample-rows opt-in), `docs/project.md` item 7, and CLAUDE.md current phase.

### Tests (11c), with a fake AI
- Ask → SQL + explanation + result, refine, a question back, the 5-question memory, and notes sent. Samples are sent only when ticked, and hidden columns never.
- Hand SQL works with `ALLOW_AI` off. INSERT, unknown tables and file functions are refused. A slow SQL stops at the time limit.
- Save, reopen, edit and the "SQL" badge. A join query is removed when either table is removed.
- A calculated field is usable. A renamed table keeps working with a note, and a renamed calc field gives a clear error.
- Chart defaults (text x → column, date x → line), and changing x, series and values.
- Dashboard: Branch = Pune changes the totals. The "Not filtered by X" note, click-to-filter on a matching name, and the KPI first-row warning.
- CSV/Excel export, query → table, a recipe round trip (v2), a v1 recipe still loads, and a missing column stops the load.
- Old builder queries, charts and dashboards still pass (the whole suite).
- A browser check with the fake AI: ask, save, chart, dashboard filter.

## What we build (11a)
1. **`my_insights/models.py` + migrations (new):**
   - `Rule`: name, scope, prompt, sql, explanation, settings JSON, required columns, datasets by name, severity, version, active, created_by, dates.
   - `RuleVersion`.
   - `DatasetKey`: dataset name → key columns.
   - `Run`, `Exception`, `AuditEntry`.
   - The 11b models are added in 11b.
   - The README tells the host to run `migrate`, and that exceptions are data at rest.
2. **`my_insights/sql_check.py` (new):**
   - Uses DuckDB's own parser (`json_serialize_sql`) to make sure the SQL is one SELECT that reads only the loaded datasets.
   - Swaps dataset names for `ds_{id}`, binds `$settings` as parameters, and adds a timeout (a watchdog calls `conn.interrupt()`).
   - The same checker is reused in 11c.
3. **`my_insights/rules.py` (new):** builds the AI prompt, reusing `ai_assist._call`, `AiSettings`, notes, the address check and `describe_datasets` (plus optional sample rows). It also parses the answer, checks the standard output columns (`row_id, group_value, amount, message, details`), and runs rules (run, insert, clear).
4. **`my_insights/rule_views.py` + templates:**
   - The exceptions tab: summary per rule with flagged, amount at risk and status.
   - The rule editor, with htmx partials for ask, refine, settings and save.
   - The waive form, the key picker, and the dataset **Flagged** tab built with django-datatable.
   - A top-level tab bar in the base layout.
5. **Hooks:** run rules after a dataset is loaded or refreshed, in `loading.py`, `db_views.dataset_refresh`, `api_views.dataset_refresh` and recipe apply. It runs only if `ALLOW_EXCEPTIONS` is on and rules exist for that name.
6. **`conf.py`:** `ALLOW_EXCEPTIONS = True`, `RULE_RUN_SECONDS = 30`, `AI_SAMPLE_ROWS = 5`.
7. **Docs:**
   - `docs/project.md` item 8 (the requirements, with the decisions above).
   - The current `docs/plan.md` moves to `docs/plan_phase10.md`, and this plan is written to `docs/plan.md`.

## Tests (11a), with a fake AI and no real calls
- The SQL check refuses INSERT, DROP, two statements, `read_csv('...')` or other file and table functions, unknown tables, and missing output columns.
- A slow query is stopped by the timeout and shown as failed.
- Both example rules (price vs 3-month average, negative cash balance) work with demo data: ask → preview counts → refine → change a setting → save.
- Reloading runs the rules with no AI call. Fixed rows are marked cleared, and waived rows stay waived with their reason.
- A missing column gives "needs attention". A version change is recorded on new exceptions.
- Sample rows are sent only when ticked, and never the unticked columns. The key never appears in logs.
- The Flagged tab shows rows by severity and filters.
- A browser check in the demo with the fake AI on port 8099.

## End of each phase
Update "Current phase" in `my-insights/CLAUDE.md`, run ruff and all tests, then run `/code-review`.

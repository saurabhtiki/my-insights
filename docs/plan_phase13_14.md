# Plan: Phase 14, Simple step tabs

Status: **Phase 14 done** (16 tests in `tests/test_step_tabs_14.py`, checked in the demo browser).

## Why
The home page held everything at once: upload, recipes, dashboards and dataset cards with about 7 buttons each, so new users couldn't tell what comes first.

## What we built
One row of numbered tabs on every page (`partials/step_tabs.html`, made by `views.step_tabs`):
`1 Data · 2 Link · 3 Calculated fields · 4 Query & Charts · 5 Dashboards · 6 Exceptions`
- Each tab has a count, e.g. `Data (2)`. Exceptions shows open tasks 🚩.
- Tabs 2–5 are locked until data is loaded. Link stays locked until there are 2 datasets. Hovering explains why. Exceptions is always open (its rules and tasks are shared, even with no data).
- A small **Next: … →** button points to the next open step.
- New pages: `/fields/` (Calculated fields, the same ƒ popup), `/queries/` (saved queries and charts, plus New query / New chart / New SQL / ✨ Ask AI with a dataset picker), `/dashboards/`.
- Dataset cards on Data keep only **Open profile, Refresh, Remove**. Link suggestions stay on Data as a nudge.
- After a remove, the user goes back to the tab they were on (`views.removed_response`).
- After an htmx upload, the tabs are sent out of band, so the counts and locks update without a reload.

## Decisions (confirmed with the user)
Numbered tabs on top (not a side menu). Locked until data. Ask AI is a button, not a tab. A Next button is shown. Exceptions has the sub-tabs Rules · Flagged · Tasks, and the playbook stays inside each rule.

## 14d (done)
**Flagged** sub-tab (`/exceptions/flagged/`): open and waived rows from every rule, most severe first, with a Dataset column. It reuses `views.flagged_table` (the dataset page's table, now for one dataset or all) and `flagged_row.html`. The badge shows open rows. The full row, waive and Make task stay on the rule's page.

## Review fixes (after /code-review)
- Query & Charts rows show which dataset they read, e.g. `Sales`.
- New dashboard's "name taken" message has its own session key, so other pages' notices never show on tab 5.
- The Exceptions tab badge reads "1 task" instead of 🚩 1, which looked like flagged rows.
- The Calculated fields tab reloads only after a save or remove (the popup sends `HX-Trigger: fields-changed`).

# Plan: Phase 13b + 13c, Calculated fields for the whole dataset, then the "Wrong calculation" check

Status: **13b done** (18 tests in `tests/test_checks_13b.py`). **13c done** (19 tests in `tests/test_checks_13c.py`, checked in the demo browser).

## Why
People want to test sums in their data, for example:
- `Total amount` should equal `Amount + Amount × Tax rate %`
- `Gross` should equal `Basic + DA`
- `Commission` should be 5% for product X, 10% for product Y, and 2% for everything else

Today calculated fields can only be made inside **Build a query**, and checks can't see them.

## What we found in the code
- A calculated field already belongs to the **dataset** (`Dataset.calculated`), not to one query.
  Every query on that dataset already sees it.
- `formula.py`, `querying.save_formula`, rename handling and the "used by" warning
  (`_formula_remove_confirm`) all exist and can be reused.
- `sql_query._source` already turns a dataset into "its rows + its calculated fields as extra
  columns". Checks can do the same thing.
- **Checks don't read calculated fields** (`Writer._column` only looks at `dataset.columns`).
- **Calculated fields live in the session (memory). Rules live in the database.** If a rule only
  pointed to "Gross", it would break once the session ends. So a rule must keep **its own copy**
  of every formula it uses.

## Proposed decisions (to confirm)
| # | Decision |
|---|---|
| 1 | A new **ƒ Calculated fields** button sits next to **New query / New SQL query** in both places they show: the dataset page (`dataset.html`) and the dataset card (`workspace_panel.html`). It opens a list: add, edit, remove. It saves to the same place as the button in Build a query, which stays. |
| 2 | Both buttons open the **same** formula popup (`formula_dialog.html`). It is made standalone so it works outside the query form. |
| 3 | Every check's column pickers and its **Only rows where** filter offer **per-row** calculated fields with an **ƒ** badge. Per-group fields (`SUM(...)`) are not offered: Ratio and Top already cover totals. |
| 4 | When a rule uses a calculated field, the field's SQL is written into the rule's SQL, and its formula text is kept in `check_form`. The rule keeps running after the session ends, and its "required columns" are the real columns behind the formula. |
| 5 | If you reopen a rule and the dataset's field has changed since, you see: "This rule uses its own copy of Gross = [Basic] + [DA]. The field is now … [Use the new formula]". Nothing changes by itself. |
| 6 | Editing or removing a field warns about the rules too: "2 rules keep their own copy and won't change." |
| 7 | New check **Wrong calculation 🧮** in "Wrong or missing data in a row", after Custom filter. |
| 8 | Its form: **Column to check** (a number), **Should equal** (a formula box with chips, plus a "Use a saved field" dropdown that copies a formula in), **Allowed difference** (an amount, default 1) and optional **or %**, plus a **Treat blanks as 0** tick box. Also the usual Only rows where / Belongs to / Amount at stake. |
| 9 | Starter buttons above the formula box: **A + B**, **A × rate %**, **Rate by type (IF)**. Each one fills in a pattern with the column names left for you to set. |
| 10 | Flag message: "Total amount is 1,180 but Amount + Tax = 1,170 (off by 10)". Details hold Expected and Difference. Suggested name: "Total amount ≠ Amount + Tax". |
| 11 | An **Also save as a calculated field** tick box saves the formula to the dataset, so queries can use it. |

## How it works (example)
1. Open the dataset **Payroll**, press **ƒ Calculated fields**, add `Gross = [Basic] + [DA]`.
2. Go to Exceptions & Flags → New rule → Pick a check → **Wrong calculation**.
3. Column to check = `Gross pay` (the column in the file). Should equal → Use a saved field → `Gross`
   (the box fills with `[Basic] + [DA]`). Allowed difference = 1.
4. The preview shows rows where `Gross pay` is wrong by more than 1: "Gross pay is 52,000 but
   Basic + DA = 50,000 (off by 2,000)".
5. Save. The rule keeps `[Basic] + [DA]` inside itself and runs every time new data is loaded.

## What we build
1. `views.py` / `urls.py`: dataset-page fields list (`datasets/<id>/fields/`), with add / edit /
   remove reusing `querying.save_formula` and the remove confirm (with rules added). The popup is
   made standalone, and the query screen keeps working.
2. `checks.py`: the Writer knows the dataset's per-row calculated fields. `_column` accepts them,
   `base()` adds them as columns of `__base`, the formula is kept in the form, and the real
   columns are listed as required. The column pickers and filter show them with ƒ.
3. `checks.py`: the `calculation` check + `_calculation` writer (the formula is compiled with
   `formula.compile_formula`, and only per-row number formulas are allowed).
4. `rule_check.html`: formula box, starter buttons, "Use a saved field", "Also save as a field",
   and the "own copy differs" note on reopen.
5. Tests: the fields page, checks on a calculated column, a rule still running after its field is
   removed / the session is gone, Wrong calculation with tolerance, %, blanks and IFS commission.
   Then docs (README, project.md, user guide) and the CLAUDE.md phase line.

## Agreed (grilling round 1)
- Split: **13b** = the fields button + checks can use calculated fields (decisions 1–6). **13c** = the Wrong calculation check (decisions 7–11).
- Allowed difference default **1**. Blanks are **treated as 0** by default; with the tick box off, those rows are skipped.
- Starter buttons: A + B, A × rate %, Rate by type (IF). The "Also save as a calculated field" tick box is off by default and asks for a name.

## Agreed (grilling round 2)
- The button shows a count when there are fields, e.g. **ƒ Calculated fields (2)**.
- It opens a **popup on the same page** (card list or dataset page): a list of fields with Edit / Remove and **+ Add field**. Add / Edit opens the same formula box as in Build a query. On close you stay where you were and the count updates.

## 13c in detail: Wrong calculation 🧮 (done)
**Form** (in "Wrong or missing data in a row", after Custom filter):
| Box | Example | Notes |
|---|---|---|
| Column to check | `Total amount` | number, text or date columns, and per-row ƒ fields |
| Should equal | `[Amount] + [Tax]` | the formula box from Build a query (chips, functions). Starter buttons **A + B**, **A × rate %**, **Rate by type**. **Use a saved field** copies a field's formula in. Per row, and the same kind as the column. |
| Allowed difference | `1` | and/or `%` (of the expected value) |
| Treat blanks as 0 | ticked | off = rows with a blank are skipped |
| Also save as a calculated field | not ticked | asks for a name |
| Only rows where / Belongs to / Amount at stake | | as in every check |

**Flags:** "Total amount is 1,180 but Amount + Tax = 1,170 (off by 10)". Details: Expected, Difference.
Name: "Total amount ≠ Amount + Tax".

**How it is built:** a new form-box kind `formula`. The writer compiles the text with
`formula.compile_formula` against the dataset's columns + calculated fields (copies from 13b work
the same), refuses per-group results or a kind that differs from the column, and for numbers writes
`ABS(col − (formula)) > $allowed_difference`. The formula text is kept in the rule's form.

**Agreed (13c round 1)**
- Amount and % both filled in → flagged only when off by more than **both** (like the Limit check).
- % is measured against the **expected value** (expected 1,000, 2% → up to 20 off is fine).
- **Text and dates too**, not only numbers (details in round 2).
- Blanks ticked: an empty "Column to check" is flagged ("0 vs 1,170"). Not ticked: the row is skipped.
- Message: a saved field shows its name ("Commission rule = 250"); a typed formula is cut to ~60 characters.
- Amount at stake defaults to **the difference**.

**Agreed (13c round 2: text and dates)**
- The formula must give the **same kind** as the column (number/number, text/text, date/date), else a
  clear message: "Due date is a date, but this formula gives a number".
- **Text:** match ignores capitals and spaces at the ends ("Delhi" = "delhi "). No allowed difference.
- **Dates:** allowed difference in **days** (default 0), no %. "Due date is 15 Oct but Bill date + 30 =
  14 Oct (off by 1 day)".
- **Blanks:** numbers → 0 (tick box), text → empty text (tick box "Treat blanks as empty"). Dates: a blank
  checked date is flagged when the expected date is known; a blank date inside the formula skips the row.
- Amount at stake: the difference for numbers; **nothing** by default for text and dates.

**What we build**
1. `checks.py`: `formula` box kind, the `calculation` check and its writer, message, name.
2. `check_views.py` + `rule_check.html`: show the formula box (reuse `formula_box` / `formula_script`)
   with starter buttons and "Use a saved field"; "Also save as a calculated field" with a name box.
3. Tests: plain sum, % rate, IFS commission, text match (case/spaces), date + days, allowed difference (amount, %, both), blanks on/off,
   a bad or per-group formula refused, saved as a field, rule runs after the session is gone.
4. Docs (README, project.md, user guide) and the CLAUDE.md phase line.

---

# Plan: Phase 13a, Custom filter check (and Row check becomes "Wrong format")

## Why
"Row check" did two jobs: format tests (GSTIN, PAN …) and "flag rows where Amount > 20000".
People looking for a plain filter did not find it there.

## Decisions (agreed with the user)
| # | Decision |
|---|---|
| 1 | New card **Custom filter**, first in "Wrong or missing data in a row". Its form is only **Flag rows where** (plus the usual Belongs to / Amount at stake). At least one test is needed. |
| 2 | **Row check** is renamed **Wrong format** and is about formats only: column and format are required. |
| 3 | Every check, Wrong format included, keeps the optional **Only rows where** box (to narrow it down). |
| 4 | Saved rules made from the old Row check with tests but no format reopen as Custom filter (a data migration changes their kind). Old ones with a format stay Wrong format; their tests now show under "Only rows where" and flag the same rows. |

## What we build
1. `checks.py`: add the `custom` check + `_custom` writer; make `row` format-only; group order.
2. Migration `0006`: old `row` rules with no format → `custom`.
3. `rule_check.html`: start with one empty test and no "(optional)" for Custom filter.
4. Tests, docs (README, project.md, user guide), CLAUDE.md phase.

---

# Plan: Phase 12, Ready-made checks (exception rules from forms, no SQL, no AI)

## Context
Auditors want common exceptions without writing SQL or using AI, for example "cash payments just below
₹20,000" or "duplicate supplier bill no.". The user's Word file (`Documents/exceptions.docx`) lists
20 kinds of checks, each built from a small form.
Today a rule is stored SQL with `$settings`, and runs, flags, waive, playbooks and tasks work no matter
who wrote the SQL. So each form only has to **write the SQL for the user**. Everything after the
preview stays the same.

## Decisions (grilling round 1, all accepted)
| # | Decision |
|---|---|
| 1 | Three parts: 12a, 12b, 12c, as listed below. The checks are **general purpose**: names are generic, and audit words appear only as examples. |
| 2 | A rule made from a form remembers the form. Edit SQL or Refine with AI turns it into an SQL rule for good, after a warning. |
| 3 | New rule shows **Pick a check** (first) and **Ask AI**. Checks work with AI off. |
| 4 | What gets flagged: a single row → the row. A group → the group value. A gap → the missing number. A duplicate → every row in the set, with "same as …". A fuzzy match → one flag per pair "A ↔ B". |
| 5 | Every form has an optional "Only rows where" filter. |
| 6 | % and amount thresholds are both optional. If both are filled in, a row is flagged only when it crosses both. |
| 7 | The as-on date is blank (= the latest date in that column) or a typed date. |
| 8 | Company lists (holidays, limits, keywords) live on one shared page, and rules read them live on every run. |
| 9 | Auto outlier: median ± k × typical spread, with Low / Medium / High = 4 / 3 / 2.5. Groups with fewer than 5 rows are skipped. |
| 10 | Fuzzy: cleaned names, 85% similarity by default. Over 5,000 names → "add a filter". |
| 11 | Built-in formats: GSTIN, PAN, IFSC, email, mobile number, plus a custom pattern. |
| 12 | Budgets: upload them as a small dataset (no typed grid). |
| 13 | The form suggests a name and writes a plain explanation, and both can be edited. |
| 14 | The preview has **Open as SQL query**, which opens the check's SQL on the 11c SQL screen (to chart, add to a dashboard or export). No copy is kept. |
| 15 | No currency is built in: forms say "amount", and numbers are stored plain. ₹ appears only in example text. |
| 16 | "Only rows where" reuses the query builder's filter boxes and `querying._row_condition`. |

## How it works (example: Limit check)
1. Go to Exceptions & Flags, press **New rule**, then **Pick a check**. A grid of check cards appears,
   each with an example. Pick **Limit check**.
2. Fill in the form. Column dropdowns only offer the right kind of column (numbers for amount, dates for date):
   - Amount = `Amount`
   - Limit = 20,000
   - Just below within 5 %
   - Only rows where Mode = Cash
   - Splitting test: same party, same day
3. **Build** writes the SQL, with numbers as `$settings` and column names quoted. It also writes a
   plain explanation and a suggested name. It then shows the same preview as today ("flagged 12 of 4,300").
4. **Save** makes a normal Rule, with its kind and form values kept. Reopening the rule opens the form.
   **Edit SQL** or **Refine with AI** turns it into a plain SQL rule (one way only, after a warning).
5. It works with AI turned off.

## What we build
1. **`my_insights/checks.py` (new):** the check registry. Each check kind has:
   - a title, help text and examples;
   - its form fields (dataset or column pickers filtered by kind, numbers, choices, an optional "Only rows where" condition);
   - `build(form, datasets) -> (sql, settings, columns, explanation, name)`.
   It reuses `querying._row_condition` for conditions, `quote()` for names, and `rules.sources` with `_row_key`.
2. **`models.py`:** add `Rule.check_kind` (blank = AI or SQL rule) and `Rule.check_form` (JSON), plus a migration.
   Add `CompanyList` (12b): holidays, limits and keyword lists, shared site-wide.
3. **`rules.py`:** `RuleDraft` gets `check_kind` and `check_form`; `new_draft` and `save_rule` carry them,
   and a version is kept as today.
4. **`rule_views.py` + templates:**
   - a chooser (Pick a check / Ask AI);
   - the check grid;
   - one generic form partial driven by the registry (htmx: Build → the existing preview partial);
   - the Company lists page (12b);
   - a "Form" badge in the rules list.
5. **Docs:** `docs/project.md` gets a new item 9 with the check list. `docs/plan.md` gets this plan,
   and the old one moves to `docs/plan_phase11.md`.

## Phases
**Status: 12a done** (26 tests in `tests/test_checks.py`, checked in the demo browser). The "Only rows
where" box offers fixed tests only: "this month" style dates are left out, because a saved rule runs
again later. Values for "is one of" are typed, separated by commas. Rule edit also gained
**Run my SQL** (hand-edited SQL) for any rule draft.
- **12a:** the framework and 8 checks: Row (incl. formats GSTIN/PAN/IFSC/email + custom pattern),
  Compare, Duplicate (incl. closeness), Sequence gap, Cross-dataset match, Limit (+ splitting),
  Missing value, and Date/time (weekends, last N days of the period, date A before B).
- **12b (done:** 19 tests in `tests/test_checks_12b.py`, checked in the demo browser; Outlier is auto
  only, and Compare gained "most common value"**):** Company lists (holidays, limits, keywords) plus Trend, Top N / concentration, Round amount,
  Ratio, Ageing, Outlier (auto + manual), Keyword, and holidays in Date/time.
- **12c:** these checks work on any column, not only "party". The audit words appear only as examples:
  - **New value**: a value seen for the first time (or in its first N days) with a big amount.
    Examples: a new vendor, item or account.
  - **Quiet then active**: no rows for N months, then a big amount. Examples: a dormant vendor or customer.
  - **Opposite entry**: a matching opposite row within N days. Examples: a reversal or credit note,
    money in and out on the same day.
  - **Same value in two columns**: two columns hold the same value. Example: maker = approver.
    This check also covers the time window (rows after 9 pm).
  - **Shared value**: one value used by two different records, optionally across two datasets.
    Examples: the same bank account for two vendors, or a vendor and an employee.
  - **Fuzzy name match**.

## 12b in detail (done)
**Company lists page** (new menu item under Exceptions & Flags). Three kinds of list, typed one item per line:
- Holidays: `2026-08-15, Independence Day`
- Limits: `Cash limit, 20000`
- Keywords: `cash`, `adjustment`, `write off`
A rule that uses a list reads it fresh on every run, so changing "Cash limit" to 10,000 changes every rule
that uses it. A list that a rule uses cannot be deleted (the page names those rules). Changes go to the audit log.
How: before a run, each list becomes a tiny table (e.g. `list_holidays`) that the rule's SQL joins, and a picked
limit is a setting whose value is read from the list at run time. So Edit SQL and Open as SQL query keep working.

**New checks** (all with the "Only rows where" filter):
| Check | Form | Flags |
|---|---|---|
| Trend | group by + measure + period (month / quarter / year) + compare with (previous period, same period last year, budget dataset, or falling N periods in a row) + threshold (% and/or amount) | one flag per group + period, e.g. "Item A, Aug 2026: 1.2 L vs 1.6 L last month (−25%)" |
| Top N / share | group by + measure + "any group above X% of the total" or "the top N groups" | the group, with its share |
| Round amount | amount + multiple of (1,000 / 10,000 / typed) + optional "at least" amount | the row |
| Ratio | column A ÷ column B, per row or per group (totals) + above / below / outside a range | the row or the group |
| Ageing | date + as-on date (blank = latest) + older than N days | the row, with its age in days |
| Outlier (auto) | amount + optional group + sensitivity Low / Medium / High | the row, with the group's normal range |
| Keyword | one or more text columns + a keyword list and/or typed words | the row, with the word found |
| Date check (more) | new test "on a holiday" + a tick "also holidays" on the weekend test | the row |
| Limit check (more) | the limit can be typed or picked from company limits | (as today) |

**12b decisions (grilling round 1, all accepted)**
| # | Decision |
|---|---|
| 1 | Company lists are typed one item per line in a text box (paste from Excel works). |
| 2 | Outlier is auto only. Compare check gains "median" and "most common value". |
| 3 | Trend flags every period that crosses (key = group + period); use the filter to limit the months. |
| 4 | Trend: a period with no rows counts as 0. |
| 5 | Trend measure: total, count, average, A ÷ B, or margin (A − B) ÷ A. No typed formulas. |
| 6 | Budget dataset = group column + date column (any date in the month) + amount column. |
| 7 | Ageing has no "settled" field; use the filter (e.g. Paid date is blank). |
| 8 | Ratio skips rows or groups where B is 0 or blank. |
| 9 | Keyword: case ignored, whole words; a tick allows "part of a word". |
| 10 | Top N: "any group above X% of total", or "top N groups" (optional "only if their share is above X%"). |
| 11 | Outlier: if the usual spread is 0, use the average distance instead; all values equal → nothing flagged. |
| 12 | A "Company lists" button on Exceptions & Flags, plus a small link beside each list picker. |
| 13 | Build order: Company lists → holidays and limits → the 7 checks; tests per check; browser check at the end. |

## 12c in detail (done: 12 tests in `tests/test_checks_12c.py`, checked in the demo browser; Fuzzy name match is called "Similar names" on screen)
All six checks have the "Only rows where" filter and work on any column.
| Check | Form | Flags |
|---|---|---|
| New value | value column + date + "its first N days" + optional "amount at least" | each row in a value's first N days, e.g. "New: first seen 3 Aug 2026, 2.4 L on day 2" |
| Quiet then active | value column + date + quiet for N months + optional "amount at least" | the row that ends the quiet spell, e.g. "Nothing for 7 months, then 3.1 L" |
| Opposite entry | match on columns + amount + within N days + opposite = minus amount, or a type column (Dr/Cr) | each row of the pair, with "opposite of row 123, 2 days later" |
| Same value in two columns | column A + column B + same / different + ignore case and spaces | the row |
| Shared value | shared column (e.g. bank a/c) + owner column (e.g. vendor), optionally a second dataset | one flag per shared value, listing its owners |
| Fuzzy name match | name column, optionally a second dataset + similarity % (85) + words to ignore | one flag per pair "A ↔ B (92%)" |
| Date check (more) | new test "time outside 09:00 – 21:00" (a range may cross midnight, e.g. 21:00 – 06:00) | the row |

**12c decisions (grilling round 1, all accepted)**
| # | Decision |
|---|---|
| 1 | New value: values first seen in the data's first month don't count, or type a "first seen on or after" date. |
| 2 | New value: the amount is per row (e.g. any row of 1 L or more in a value's first 30 days); blank = every row in those days. |
| 3 | Quiet then active: flag the first row after the quiet spell, e.g. "Nothing for 7 months (last on 2 Jan 2026), then 3.1 L"; the amount is optional. |
| 4 | Opposite entry: amounts cancel out (5,000 and −5,000), or a type column (Dr / Cr) with the same amount; optional "within ±X". Each row of the pair is flagged; a row with several opposites lists up to 5. |
| 5 | Two columns: same / different, plus "ignore case and spaces". Time of day moves to the Date check. |
| 6 | Shared value: one flag per shared value listing its owners; with a second dataset, "Vendor A (Vendors) ↔ Ram (Employees)". Case and spaces ignored. |
| 7 | Fuzzy: "% of letters the same" (edit distance), on cleaned names (lower case, no punctuation, typed words to ignore). Names under 4 letters are skipped; exact repeats are not flagged. |
| 8 | Fuzzy: within one dataset or across two; one flag per pair; over 5,000 names → "add a filter". |
| 9 | Time test needs a column with a time part; a date-only column gives a clear message. |
| 10 | Build order: the 6 checks in table order, then the time test; tests per check; a browser check at the end. |

## Tests (each phase)
- For each check, a `build()` test on demo data checks the flagged rows (e.g. ₹19,800 cash is flagged,
  ₹15,000 is not, and 3 × ₹15,000 to one party on one day is flagged as splitting).
- Odd column names (spaces, quotes) are safe. A missing column gives "needs attention" on reload.
- Saving, reopening the form, changing a number, and a new version.
- Edit SQL turns it into an SQL rule.
- It works with AI off.
- Playbook tasks work from a form rule.
- A browser check in the demo.

## End of each phase
Update "Current phase" in `my-insights/CLAUDE.md`, run ruff and all tests, then run `/code-review`.

## 12d: Full row in flagged tables (decided in chat 28-11-2026)
Problem: flagged-row tables showed only Row id, Group, Amount, Reason, so users couldn't tell which row it was.
| # | Decision |
|---|---|
| 1 | When a rule flags a single row (its SQL has `_row_key AS row_id`), save a copy of the whole row on the flag (`Flag.row_data`), as it was when flagged: taken when the flag is made or opens again, not refreshed each run. Group, gap and pair checks get no copy. Dates are kept as ISO so they sort as dates. |
| 2 | Both tables (a rule's page and the dataset's Flagged tab) show every column, however many. The table scrolls sideways. No "View row" pop-up. |
| 3 | Search and CSV cover the row's columns too. Flags made before this show blank cells until the rule runs again. |
| 4 | If the copy can't be read, flags are still saved (logged, no copy). |
Tests: row copy saved on run; both tables show the dataset's columns; old flags without a copy still render.
- The "Check what it finds" preview also shows every column of the flagged row (row_id, message, the row's columns, then group, amount, details). A row column named like a rule column gets " (row)", e.g. "amount (row)". The rule's saved output columns stay as before. Group, gap and pair checks show only their own columns.

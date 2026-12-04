# Plan: Phase E1, Exceptions screen upgrades

Status: **built (2026-12-04)**: 16 new tests (1044 in all), ruff clean, `/code-review` done and fixed.
Browser check: by the user (no Playwright here). Grill: 4 answers, all "recommended".
Earlier plans: `docs/old_plans/` (T1 in `plan_phase_t1.md`, D2 in `plan_phase_d2.md`, …).

## Why
Four small asks from using the Exceptions screens: easier check picking, choosing the AI model where you ask,
acting on all flagged rows at once, and richer filters (mix "all" and "any").

## Do

### 1. Pick a check: groups become tabs
- `rule_check_pick.html`: the 5 group buttons become DaisyUI tabs (Alpine `tab` state). Only the open tab's cards show.
- "Other checks" is a 6th tab, shown only when it has checks. First tab open by default.
- Typing in search hides the tabs and shows matches from **all** groups. Clearing the search brings the tabs back.
- Tooltip on each tab: one short line saying what kind of checks it holds.

### 2. Ask AI: model box
- The Ask AI tab (`rule_new` / `rule_ask`) gets a Model box with **Load models**, the same as in AI service
  (`partials/ai_settings.html`, datalist + `ai_models`).
- It is the **same shared setting** (`workspace.ai_settings.model`): change it here and Queries & charts use it too.
- If AI isn't set up yet (no address), show the existing "set up AI service first" note instead of the box.
- Small view to save only the model (keeps address/key). Tooltip: "Used by Ask AI everywhere".

### 3. Flagged rows: select all filtered rows
- Tickbox in the Row id header (`lead_column` / `.dt-lead` from django-datatable; no edits to the package).
- Ticking it shows: **"All 5,671 filtered rows selected · Clear"**. It means every *open* row passing the current
  search and filters, on all pages, not only this page.
- The form posts `select_all=1` + the table's `filter_query`. Server rebuilds `_flags_table` with that query and takes
  ids from `table.filtered` (open rows only). Single ticked rows work as today.
- **Waive** and **Make task** ask "Waive 5,671 rows?" / "Make a task for 5,671 rows?" before running when select-all is on.
- Changing search/filter/page clears select-all, so the count never goes stale.

### 4. Filters: "All of these must match" + "Any one of these" (every check)
- `rule_check.html` filter section (Alpine `checkFilters`): two lists like Build a query, each with **+ Add**, and a
  ⇄ button on each row to move it between lists. Replaces the single "Any one is enough" tick.
- Each row posts a hidden `filter_group` (`all` / `any`). `read_form` stores `"any": true/false` per filter.
- `filter_sql` builds: `(all1) AND (all2) AND ((any1) OR (any2))` (`_join_filters`, same shape as `querying._combine`).
- Old saved rules: `filter_any=True` → every row goes to "Any"; otherwise every row goes to "All". No migration
  needed (read on the fly).
- Rule summary words: "Status is Open and Location is Baroda, and one of: Phone is blank, Email is blank".

### 5. Dashboard "Exceptions & Flags" tab shows every open flag (asked during the build)
- Before: only flags whose dataset name matched the dashboard's data, so a dashboard on other data showed 0.
- Now: every open flag from all rules and all data; the Dataset column filters them. `dash.dataset_names` removed.

## Not in this phase
- Nested groups like "(A or B) and (C or D)".
- A separate AI model just for rules.
- Select-all on other tables.

## Tests
- Pick a check: page has 5 (or 6) tabs; each card sits in its group's tab.
- Ask AI: saving the model changes `ai_settings.model` and keeps address/key; with no AI set up the note shows.
- Select all: with a search filter, `select_all` waives exactly the filtered open rows (not cleared/waived ones, not
  rows filtered out); Make task gets the same rows; without `select_all` only ticked rows are used.
- Filters: All-only, Any-only and mixed give the right rows; an old rule with `filter_any=True` gives the same rows as
  before; summary words read right.
- `ruff check` + `ruff format --check` clean; full suite passes.

## Done when
Tests pass, browser check of all 4 screens, `/code-review` run and fixed, "Current phase" in `CLAUDE.md` updated.

## Review fixes (after /code-review)
- Select all: the page posts the count the user saw (`select_count`). If a run changed the rows meanwhile,
  nothing is waived / no task is made, and the message says how many match now.
- A page opened before this change still posts the old "Any one is enough" tick: it is read as every line in "Any".
- One line alone in "Any one of these" shows a hint: it must pass, like the lines above.
- The Model box's Use button is the one disabled while saving.
- Tick box column moved into django-datatable 0.5.0 (`lead_heading`, `above_table`, `alpine_state` on
  `list_table.html`). `rule_flags.html` is now one include of it, with `flag_pick_all.html` and
  `flag_picked_note.html`. Needs the package pushed and `uv lock --upgrade-package django-datatable`.

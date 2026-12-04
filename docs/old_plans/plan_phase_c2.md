# Plan: Phase C2, polish (5 fixes from the browser check)

Status: **built (2026-12-04)**: 26 tests in `tests/test_phase_c2.py`, 980 in all; `/code-review` done and its 7 findings fixed.
Still to do: the browser check.
Earlier plans: C in `plan_phase_c.md`, B2 in `plan_phase_b2.md`, B1 in `plan_phase_b1.md`, A in `plan_phase_a.md`.

Build order: A → B1 → B2 → C (done) → **C2** (this) → D Upload reuses transform-data.

## C2.1 The `@` list: datasets and fields together
Today: picking `@Customers` adds a space. To see its fields you delete the space and type `.`.

- Typing `@` opens one list. Each dataset is a heading, with its fields under it as `Dataset.field`:
  ```
  🔍 cust no
  Customers
     Customers.No
     Customers.Name
  ```
- What you type after `@` is the search. It is shown at the top of the list, and there is no separate search box,
  so you never leave the text box. Words match anywhere and in any order: `cust no` → `Customers.No`.
- Picking a **field** writes `@Customers.No ` (with a space) and you carry on typing.
- Picking a **dataset** writes `@Customers.` with **no space**, and the list switches to its fields at once.
- Quotes, keys (↑ ↓ Enter Tab Esc), the 20-line limit, the playbook's columns-only list and the typo checks stay as they are.

## C2.2 Ask AI page: the question first
New order in the box: **Question** → **Send 5 sample rows** → **Notes for AI**. Only the order changes.

## C2.3 Chart number formats
The chart settings get a **Number format** choice next to "Numbers on chart", plus **Decimals** (0, 1, 2).
Example for 12,34,567:

| Format | Shows |
|---|---|
| Auto (default, as today) | 12,34,567 on bars · 12.3 L on the axis |
| Full | 12,34,567 |
| Thousands | 1,234.6 K |
| Lakhs | 12.35 L |
| Crores | 0.12 Cr |
| Millions | 1.23 M |

- Used for the numbers on bars / points / slices and the number axis.
- Hovering still shows the full number.
- ₹ stays on money values. % values (100% stacked, % of Total) are not changed.
- Saved with the chart (`ChartSpec.number_style`, `ChartSpec.decimals`). Old charts read as Auto, so they look the same.
- A dashboard block shows the chart with its saved format. Recipes keep it, and an unknown value becomes Auto.

## C2.4 Filters in a panel on the left
- On a dashboard, a left panel holds **Common filters** (every tab) and then **This tab's filters**.
- This tab's filters are today's Filter blocks. They now show in the panel, not in the rows.
  Old dashboards: their Filter blocks move into the panel by themselves, and a row left empty disappears. Nothing is lost.
- Edit mode: the panel has **＋ Common filter** and **＋ Tab filter**, and ✕ removes a filter.
  "Filter" is no longer one of the block kinds in ＋ Add block.
- **«** folds the panel away so the charts get the full width. The browser remembers this per dashboard.
- On a phone, a **⏷ Filters** button (with a count) opens the panel above the blocks.
- The word **"waiting"** is removed. An unused filter shows an empty box that says "Pick a value",
  and its tooltip says it filters nothing until a value is picked.
- The downloaded HTML file stays as it is now. That change can come later.

## C2.5 Notes can use a saved query's numbers
- "＋ Insert value" gets the same two choices as a Card: **Field → measure** (the note's dataset) or **Saved query**.
- A query value is **the same number a Card from that query shows**: the query's total with its filters,
  and its groups are ignored. An SQL query gives its first row.
  Example: query "Sales by mode" (Group by Mode · Sum of Sales, Avg of Sales):
  `Total {Sales by mode — Sum of Sales}, average bill {Sales by mode — Avg of Sales}` → `Total ₹ 9.7 L, average bill ₹ 1,150`.
- One note can mix dataset values and query values, from more than one query. The limit on live values in a note stays.
- The note's dataset is only needed when it uses Field → measure values.
- Typing `{Sales by mode — Sum of Sales}` by hand works too, with `—` or `-`, and upper/lower case does not matter.
  A query or value that is not found shows ⚠ with the reason, as typed values do today.
- Dashboard filters and chart clicks change a query value just as they change a Card from that query.
- Stored as two new optional fields on a note value (`CardValue.query_id`, `CardValue.value_key`).
  Old notes are unchanged.
- **Multi-row card:** it already works from a saved query (add box → Saved query). Its ✎ box gets one line saying
  where the numbers come from, e.g. "From saved query: Sales by mode".

## Files (expected)
- `partials/mention_script.html`, `partials/mention_list.html`: grouped list, search line, the dataset pick.
- `partials/ai_question.html`: box order.
- `workspace.py` (ChartSpec, CardValue), `chart_views.py`, `charting.py`, `partials/chart_panel.html`,
  `partials/chart_script.html` (K / L / Cr / M and decimals), `recipe.py` (clean old / bad values).
- `dashboard.html`, `partials/dashboard_filters.html`, `partials/dashboard_filter_row.html`, `partials/dashboard_grid.html`,
  `partials/add_tile_dialog.html`, `dashboard.py` / `dashboard_views.py` (tab filters in the panel, filter-block move).
- `dashboard.py` (note query values: parse, work out like a card), `value_picker.py`, `partials/note_editor.html`.
- Docs: `docs/project.md`, `docs/user_guide.html`, README.

## Tests (new file `tests/test_phase_c2.py`)
- **@ list:** the page data lists datasets with their fields. The picks are covered by a small JS-free check of the template
  (the dataset pick ends in `.` with no space); the keys and the look are checked in the browser.
- **Ask AI:** the Question box comes before the samples box, and that comes before Notes.
- **Charts:** each format and decimals is saved and sent to the page as a `_fmt` hint. Old charts read as Auto.
  % values keep %. A bad value in a recipe becomes Auto.
- **Filters:** the panel shows the common filters and this tab's filters. An old dashboard's Filter blocks move into the panel
  and empty rows go. Adding and removing a tab filter works. "waiting" is gone and "Pick a value" is shown.
  Filtering still reaches the right blocks.
- **Notes:** a query value shows the card's number. Mixed dataset and query values work. A note with no dataset but a query value works.
  Typing `{Query — Value}` by hand (— or -, any case) works. An unknown query or value gives ⚠ with the reason.
  Dashboard filters and chart clicks change the value. A removed query gives ⚠. Old notes are unchanged.
- The full suite passes.

## Not in C2
- The downloaded HTML file with a filter panel.
- Picking one row of a grouped query in a note (e.g. only the UPI row).
- Changing a multi-row card's source in ✎ (remove it and add it again, as today).

## Done when
- All tests pass.
- Checked in the browser: the @ list, the Ask AI order, each chart format, the panel (fold, phone width, edit mode),
  and a note with query values.
- `/code-review` has been run and its findings fixed.
- The "Current phase" line in `CLAUDE.md` has been updated.

## Notes from the build
- Phone: the panel opens in place above the blocks (no slide-in drawer). It is simpler, and dropdowns inside the panel
  are not cut off.
- Tab filters stay Filter blocks in the data, in rows of their own at the bottom of the tab. The grid skips those rows,
  so recipes, "move to tab" and tab delete work as before. An older dashboard's Filter block moves out of a shared row
  by itself.
- `{Query - text}` with no " of " stays plain text (e.g. `{Sales - Q1 plan}`), so a note's own braces are not turned into ⚠.
- Number format "Full" with auto decimals uses the value's own decimals (2 when the value has no set format).
- Browser check: the filter panel was hidden in the demo. `static/css/tailwind.css` had not been rebuilt for C2
  (`tools/build_css.ps1`), so `lg:block` did nothing. Rebuilt; the panel now shows and hides with Alpine (`x-show`),
  and a test checks that the demo CSS has the dashboard's screen-size classes.
- Browser check: a note's Number picker kept showing the first field. Its `hx-include="this, [name=…]"` is not read
  by htmx 2 ("this" inside a list), so only the dataset was sent. Now `[name^='n5_'], [name='t5_dataset']`.
  The filter panel got `relative z-20`, so a value list that sticks out shows over the blocks, not under them.
- The @ list is tested in node (`tests/test_phase_c2.py`); skipped if node is not installed.
- From /code-review: the Filters badge count, a % axis kept as %, recipes skip note values of removed queries,
  query values are listed only in Edit mode, and the tab's block count leaves out tab filters.

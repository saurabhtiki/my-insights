# Plan: Phase C, Ask AI with `@`

Status: **done (2026-12-04)**: 28 tests in `tests/test_phase_c.py`, 954 in all; `/code-review` done and fixed; checked in the browser.
Earlier plans: B2 in `plan_phase_b2.md`, B1 in `plan_phase_b1.md`, Phase A in `plan_phase_a.md`.

Build order: A (done) → B1 (done) → B2 (done) → **C** (this) → D Upload reuses transform-data.

## Why
Today you tick datasets in checkboxes, then type the question. The AI sometimes picks the wrong column
("Net Amt" when you meant "Amount"). With `@` you point at the exact dataset and field while typing:

> Total `@sales.Amount` by `@sales.Branch` for this year

## C1. The `@` list (one, shared by every AI box)
- Typing `@` opens a small list under the box: **datasets** first.
  Typing `@sales.` lists that dataset's **fields** (# number, Aa text, 📅 date, ƒ calculated).
- Filters as you type ("amo" → Amount), at most 20 lines.
- Keys: ↑ ↓ move, Enter or Tab picks, Esc closes. Tapping works on a phone.
- A pick writes plain text into the box: `@sales.Amount `. Names with spaces or dots get quotes:
  `@"sales 2024"."Net Amt"`. The text can be typed or deleted by hand like any text.
- It works with no AI set up too (the box then says, as today, to save the address, key and model first).

## C2. Where it works
| Box | What `@` lists | What a mention does |
|---|---|---|
| Ask AI page: **Question** | datasets, fields | The AI sees only the mentioned datasets. No `@` = all datasets. |
| Ask AI page: **Notes for AI** | datasets, fields | Checked for typos only (e.g. `Item code = @sales."Item no"`). |
| SQL screen: **✨ Ask AI to change it** | datasets, fields | The AI keeps the SQL's own tables, plus any new dataset mentioned (`also show @targets.Target`). |
| New rule: **Notes** and **Describe the exception**, and rule **Refine** | datasets, fields | The **Main dataset** pick stays. Other mentioned datasets are the "also use" ones. |
| Playbook **✨ With AI** | the flagged rows' columns only (`@amount`, `@group_value`) | Checked for typos only. |

Removed: the "Datasets for the AI" checkboxes (Ask AI page) and the "Also use" checkboxes (New rule).
Coming to the Ask AI page from a dataset fills the question with `@sales ` instead of ticking its box.

## C3. What the AI is told
- The mentioned datasets' full column lists, as today (it may need a date column for "this year").
- One extra line with the question: `(The user means these exact columns: "sales"."Amount", "sales"."Branch")`.
- The "send 5 sample rows" list stays as is (all datasets' columns). Only mentioned datasets are sent.

## C4. Typos
- A mention that matches nothing stops the send and says why, with a guess:
  `No dataset "sale". Did you mean @sales?` · `No field "Amout" in sales. Did you mean @sales.Amount?`
- The typed text is kept so it can be fixed. Names match without caring about upper/lower case.
- An email like `a@b.com` is not a mention (`@` must start a word).

## Files (expected)
- New `my_insights/mentions.py`: find mentions in text, match them to datasets / fields, the "did you mean",
  the quoted token, the "exact columns" line, the list data for the page.
- New `static/my_insights/js/mentions.js` (Alpine `mentionBox`) and `partials/mention_list.html` (the list).
- `ai_views.py` (+ `ai_assist.py`): datasets from mentions; follow-up adds mentioned datasets; typo check.
- `rule_views.py` (+ `rules.py`): "Also use" from mentions; refine adds them; typo check.
- `task_views.py`: playbook typo check against the rule's columns.
- Templates: `ai_question.html`, `ai_sql_followup.html`, `ai.html`, `rule_edit.html`, `rule_result.html`,
  `playbook_editor.html`, and the base template for the script.
- Docs: `docs/project.md` (item 7), `docs/user_guide.html`, README.

## Tests (new file `tests/test_phase_c.py`)
- **Finding mentions:** `@sales`, `@sales.Amount`, `@"sales 2024"."Net Amt"`, case does not matter;
  `a@b.com` is not one; a mention at the very start and next to commas / brackets.
- **Typos:** unknown dataset / field gives the right message with "Did you mean"; nothing is sent to the AI.
- **Ask AI page:** only mentioned datasets reach the AI; no `@` = all; the exact-columns line is sent;
  calculated fields can be mentioned; a notes typo is refused; coming from a dataset prefills `@name `.
- **Follow-up:** keeps the SQL's tables; a new `@dataset` is added.
- **Rules:** main + mentioned datasets are sent; refine adds a new mention; "also" checkboxes are gone.
- **Playbook:** `@amount` is fine, `@amont` is refused with a guess.
- **Page:** the list data (names, fields, icons) is on each page with an AI box; no data values in it.
- Old tests that tick dataset or "also" boxes move to mentions; the full suite passes.

## Not in C
- Mentioning saved queries (`@Monthly sales`).
- Coloured chips instead of plain text.
- An Ask AI box on the Queries list page.

## Done when
- All tests pass.
- Checked in the demo browser: the list in each box, keys, quotes, a typo message, a phone width.
- `/code-review` has been run and its findings fixed.
- The "Current phase" line in `CLAUDE.md` has been updated.

## Notes from the build
- **One list** for every box: `partials/mention_script.html` (once per page, with the names as JSON),
  `partials/mention_list.html` (the list) and `partials/mention_keys.html` (the box's key handlers).
  No new JS file: the script sits in the page like the dashboard's.
- **Total formulas** (e.g. `SUM([Amount]) / 100`) are not in the list and can't be mentioned: the AI is never told about them.
- **Picking a dataset** writes `@sales `. Typing `.` after it lists its fields.
- The AI's instructions now say what `@sales.Amount` means. The "exact columns" line goes with the message only:
  it is not kept in a rule's saved prompt.
- A broken `@` in Notes for AI also stops follow-ups, with "Fix the @ name in Notes for AI: …".
- `static/css/tailwind.css` was rebuilt for the new classes.

## Review fixes (after /code-review)
- **Plain `@` words stay text**: `emails ending @gmail.com`, `sold @50 each` are sent as they are.
  An unknown name is a typo only when it is close to a real one (`@sale` → "Did you mean @sales?") or is in quotes (`@"zzz"`).
- **Notes for AI** are checked only where they can be fixed (Ask AI page, New rule form). Old notes no longer block a follow-up.
- **Rule Refine**: a newly mentioned dataset is kept only after the AI answers (a failed send leaves the draft as it was).
- Quoted names with two spaces in a row now match (the raw question is read, not the tidied one).
- A dash right after a name is not part of it: `@sales.Amount-@sales.Discount`.
- Playbook: `@amount.totl` is checked as a whole name, so the typo is caught.
- The SQL screen builds the list only on the full page, not on every Run.
- The "mention other data" hint on New rule shows only when there is other data.

## Browser check (2026-12-04)
Checked with a stand-in AI service, at desktop and phone width (390 px): the list in every box (Ask AI question and notes,
SQL follow-up, New rule, Refine, Playbook), ↑ ↓ / Enter / Tab / Esc, tapping, quoted names, typo messages, what reaches the AI.
- **Fix:** a mention typed in full (e.g. `@"sales 2024"."Net Amt"`) left the list open with that one name, covering the
  ✨ button below the box. The list now closes when the only name left is the one typed.

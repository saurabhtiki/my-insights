# My Insights

Reusable Django add-on: users upload CSV / Excel files and explore them. Data lives in memory
only (DuckDB) and is never saved to disk or the database.

## Add it to a host app

1. Install: `uv add "my-insights @ git+<repo-url>"`. For "From database", add the driver you
   need: `"my-insights[postgres] @ git+<repo-url>"` and/or `[mysql]` (or both: `[postgres,mysql]`).
   Without one, users see a message naming what to install.
   For "Upload & transform" (clean data in Transform Data first, then send the tables here)
   add the extra `[transform]` (brings transform-data, data-core and pandas), then
   `INSTALLED_APPS += ["transform_data"]`, `path("transform/", include("transform_data.urls"))`
   and `TRANSFORM_DATA = {"BASE_TEMPLATE": "base.html"}`. Transform Data keeps its tables in
   the server's memory, so run one server process; your Tailwind build must also scan
   `transform_data/templates`. Without it (or with `"ALLOW_TRANSFORM": False`) the tab is hidden.
2. `INSTALLED_APPS += ["django.contrib.humanize", "django_datatable", "my_insights"]`
3. `urlpatterns += [path("insights/", include("my_insights.urls"))]`
4. Settings (all optional; defaults in `my_insights/conf.py`):
   ```python
   MY_INSIGHTS = {
       "BASE_TEMPLATE": "base.html",  # needs title / extra_head / content blocks, htmx 2,
       # Alpine 3, DaisyUI 5 and django-datatable's CSS/JS
       "MAX_FILE_MB": 20,
       "MAX_ROWS": 500_000,
       "SESSION_MEMORY_MB": 150,
       "TOTAL_MEMORY_MB": 350,  # e.g. a 1 GB server
       "DB_ALLOWED_HOSTS": ["erp.local"],  # only these Postgres / MySQL servers ([] = any)
       # Recipes (optional): store them in the host instead of a .json download.
       "RECIPE_SAVE": "stock_audit.recipes.save",
       "RECIPE_LOAD": "stock_audit.recipes.load",
       # API / database datasets in a recipe are fetched again on Apply. True (default)
       # keeps headers, keys and the DB password in PLAIN TEXT in the recipe; False saves
       # them empty and asks the user on load.
       "RECIPE_KEEP_SECRETS": True,
       # "Ask AI" (default on): users type an OpenAI-style address, their own key and a model.
       "ALLOW_AI": True,
       "AI_TIMEOUT_SECONDS": 60,
       "QUERY_RUN_SECONDS": 30,  # longest an SQL query may run (query screen, dashboards)
       # "Exceptions & Flags" tab (default on): rules saved in your database (see below).
       "ALLOW_EXCEPTIONS": True,
       "RULE_RUN_SECONDS": 30,  # longest one rule may run
       "AI_SAMPLE_ROWS": 5,  # rows sent to the AI only when the user ticks "Send sample rows"
   }
   ```
   ⚠ With `RECIPE_KEEP_SECRETS` on, a recipe file holds passwords and API keys as plain text:
   keep it inside the company, like your `.env` file. This also covers datasets from Transform Data:
   their recipe keeps the cleaning steps and how each raw input was read (file header row, database,
   web API), so Apply runs the steps again on next month's raw files.
   Recipe hooks, e.g. in `stock_audit/recipes.py`:
   ```python
   def save(request, recipe: dict, name: str) -> str:
       saved = Recipe.objects.create(owner=request.user, name=name, body=recipe)
       return f"Saved “{name}”."  # shown to the user


   def load(request, recipe_id: str) -> dict | None:
       row = Recipe.objects.filter(owner=request.user, pk=recipe_id).first()
       return row.body if row else None  # None → "That recipe was not found."
   ```
   Your own page lists the user's recipes and links each to
   `{% url 'my_insights:recipe_load' %}?id=<pk>`.
5. Tailwind: add `@source ".../my_insights";` (the whole package folder: templates and the
   `.py` files, where the tile colour classes live) to the host's Tailwind input file.
6. `python manage.py migrate`: creates My Insights' tables for Exceptions & Flags.
7. Run the server as **one process** (threads are fine), e.g. waitress. Users' data lives in
   that process's memory.

Logging out (Django's `user_logged_out` signal) wipes that user's data.

**Ask AI** writes SQL. It sends the AI service: the `@`-mentioned datasets' (or, with no `@`, all datasets') names, column names and
types, the user's "Notes for AI", the question, the SQL on screen (for a follow-up) and the
last 5 questions with the AI's answers. Values go only if the user ticks "Send sample rows"
(`AI_SAMPLE_ROWS` rows, minus columns they leave out). Every SQL query, whether the AI wrote
it or the user typed it, is checked before it runs: one read-only SELECT, loaded datasets only,
no files, and a `QUERY_RUN_SECONDS` time limit. The key stays in the user's in-memory session only. The address follows
`API_BLOCK_INTERNAL` / `API_ALLOWED_HOSTS`, like Import from API.

**Exceptions & Flags** stores data at rest in your database (unlike the rest of the add-on):
rules (their SQL and settings, and for a ready-made check its filled-in form), runs, the history log, and for each flagged row its id,
group, amount, message and details; each rule's playbook steps and the tasks they make
(title, assignee, due date, status, who approved and who marked rows done). Rules, flags and
tasks are shared by everyone on the site. "Mine" on the Tasks list matches a task's
"Assign to" against the logged-in user's login name or full name. Nothing is ever sent:
a task's message is filled in for the user to copy, and its rows download as CSV.
For a playbook described in words, the AI sees only the rule's columns and description.
Ready-made checks (New rule → Pick a check) need no AI: a form writes the SQL.
A check can use a dataset's per-row calculated fields (made on the query screen or with
**ƒ Calculated fields** on the dataset's card / page) like columns. Calculated fields live in the
session only, so a saved rule keeps its own copy of each formula it uses (`Rule.check_form["calculated"]`)
and writes it into its SQL; it runs the same in a later session without the field.
The **Wrong calculation** check (phase 13c) keeps its "Should equal" formula in `check_form["expected"]`;
the formula is compiled again on every build with `formula.compile_formula`, per row only, and must give
the same kind (number / text / date) as the column it checks.
**Company lists** (Exceptions & Flags → Company lists) hold holidays, limits and keywords shared by all
rules; a rule reads its list again on every run (as a small table called "List: <name>").
After an upgrade, run `migrate` again (phase 12 adds two columns to the rules table and the company lists table).
The AI writes each rule's SQL once. It sees column names and types, and up to
`AI_SAMPLE_ROWS` sample rows only if the user ticks the box (minus columns they leave out).
Before it runs, every SQL must be one read-only SELECT on the loaded datasets: no files, no
other tables, and a `RULE_RUN_SECONDS` time limit. Saved rules run with no AI whenever a
dataset with the same name is loaded or refreshed.

## Work on it

```bash
uv sync
uv run pytest
uv run python manage.py migrate
uv run python manage.py serve --port 8010     # demo site: http://127.0.0.1:8010
.\tools\build_css.ps1                         # after changing CSS classes in templates
```

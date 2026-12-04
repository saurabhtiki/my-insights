"""The add-on's settings. A host overrides any of them with one block in settings.py:

MY_INSIGHTS = {"MAX_FILE_MB": 20, "TOTAL_MEMORY_MB": 350}
"""

from django.conf import settings

DEFAULTS = {
    # Template the pages extend. It must have `title`, `extra_head` and `content` blocks and
    # load htmx 2, Alpine 3, DaisyUI 5 and django-datatable's CSS / JS.
    "BASE_TEMPLATE": "my_insights/base.html",
    "MAX_FILE_MB": 100,
    "MAX_FILES_PER_UPLOAD": 10,
    "MAX_ROWS": 2_000_000,
    "MAX_COLUMNS": 300,
    "PREVIEW_ROW_CAP": 100_000,
    # Most rows a CSV / Excel export holds. None = MAX_ROWS. (Excel itself stops at 1,048,575.)
    "EXPORT_ROW_CAP": None,
    # Most cells (rows × columns) an Excel export holds. Excel files are built in memory
    # (never on disk): 10 lakh cells take about 350 MB while building. Bigger → use CSV.
    "EXCEL_MAX_CELLS": 1_000_000,
    # Memory one user's data may use. A load that needs more stops with a clear message.
    "SESSION_MEMORY_MB": 1024,
    # Memory all users' data together may use. None = half of the server's RAM.
    "TOTAL_MEMORY_MB": None,
    "MEMORY_WARN_PERCENT": 80,  # show a "memory is high" banner above this share of the budget
    # "From API" import: fetch JSON from a web address.
    "ALLOW_API_IMPORT": True,
    # True = refuse addresses inside the company network or on this server (localhost, 10.x,
    # 192.168.x …) unless their host name or IP is in API_ALLOWED_HOSTS, e.g. ["erp.local"].
    # Turn on when users you don't fully trust can import: they could otherwise reach
    # internal services through this server.
    "API_BLOCK_INTERNAL": False,
    "API_ALLOWED_HOSTS": [],
    "API_TIMEOUT_SECONDS": 30,
    # Upload a SQLite database file (.db, .sqlite, .sqlite3) and pick its tables. Read in
    # memory only, never written to disk.
    "ALLOW_DB_IMPORT": True,
    # "From database": read tables from a live PostgreSQL / MySQL server. Needs the driver:
    # uv add "my-insights[postgres]" or "my-insights[mysql]". Every read is read-only.
    "ALLOW_DB_CONNECT": True,
    # [] = any server. Otherwise only these host names / IPs, e.g. ["erp.local", "10.0.0.5"].
    "DB_ALLOWED_HOSTS": [],
    "DB_CONNECT_SECONDS": 15,  # wait this long for the server to answer
    # Longest one read may run on the server (a table import or an own query), then it stops.
    "DB_QUERY_SECONDS": 300,
    # "Upload & transform": Transform Data opens, the user adds files / a database / an API,
    # cleans and combines them with steps, ticks the finished tables and sends them here as
    # datasets. Needs `uv add "my-insights[transform]"`, "transform_data" in INSTALLED_APPS
    # and path("transform/", include("transform_data.urls")). The tab is hidden otherwise.
    "ALLOW_TRANSFORM": True,
    # Recipes: a setup (links, queries, charts, dashboards) as JSON with no data. With no
    # hooks the user downloads / uploads a .json file. A host can store recipes itself:
    #   RECIPE_SAVE = "stock_audit.recipes.save"  → save(request, recipe: dict, name) -> str
    #       (the message shown, e.g. "Saved as Monthly review")
    #   RECIPE_LOAD = "stock_audit.recipes.load"  → load(request, recipe_id: str) -> dict
    #       (the host's own page links to /insights/recipe/load/?id=7)
    "RECIPE_SAVE": None,
    "RECIPE_LOAD": None,
    "RECIPE_MAX_KB": 512,  # largest recipe read (a recipe holds no data, so it stays small)
    # A recipe remembers where API / database datasets came from, so Apply fetches them again.
    # True: API headers, keys in the address and the database password are kept as they are,
    # in PLAIN TEXT (keep recipe files inside the company). False: saved empty, asked on load.
    "RECIPE_KEEP_SECRETS": True,
    # AI assistant: the user types an OpenAI-style service address, key and model, then asks in
    # plain words; the AI writes SQL for the query screen. It sees dataset / column names and
    # types only, plus 5 sample rows when the user ticks "Send sample rows". The address follows API_BLOCK_INTERNAL / API_ALLOWED_HOSTS.
    "ALLOW_AI": True,
    "AI_TIMEOUT_SECONDS": 60,
    "QUERY_RUN_SECONDS": 30,  # longest an SQL query may run on the query screen / a dashboard
    # Exceptions & Flags: plain-English rules the AI turns into SQL, saved in the host's
    # database (run `migrate`) and run without AI whenever their dataset is loaded. Rules,
    # tasks and each flagged row's id, group, amount and message are stored: data at rest.
    "ALLOW_EXCEPTIONS": True,
    "RULE_RUN_SECONDS": 30,  # longest one rule's SQL may run, then it stops as "failed"
    "AI_SAMPLE_ROWS": 5,  # rows sent to the AI when the user ticks "Send sample rows"
    "IDLE_WARN_MINUTES": 25,
    "IDLE_CLEAR_MINUTES": 30,
}


def get(name: str):
    """One setting, from the host's MY_INSIGHTS block or the default."""
    return getattr(settings, "MY_INSIGHTS", {}).get(name, DEFAULTS[name])

"""SQL queries (phase 11c): binding table names, running with calculated fields, dashboard
filters on the tables, renamed datasets, the time limit, and the screens that use them."""

import html
import json
import re

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from my_insights import charting, querying, recipe, sql_check, sql_query
from my_insights import dashboard as dash
from my_insights.loading import load_file
from my_insights.workspace import (
    SESSION_KEY,
    CalculatedField,
    ChartSpec,
    FilterItem,
    SavedChart,
    SavedQuery,
    SqlSpec,
    store,
)
from tests.conftest import csv_bytes, insights_settings

pytestmark = pytest.mark.django_db

HTMX = {"HX-Request": "true"}
UPLOAD = reverse("my_insights:upload")
SALES = (
    "Invoice,Date,Branch,Amount,Cost",
    "I1,2026-01-10,Pune,100,60",
    "I2,2026-02-10,Pune,200,150",
    "I3,2026-02-12,Delhi,50,20",
    "I4,2026-03-01,Mumbai,300,100",
)
TARGETS = ("Branch,Target", "Pune,250", "Delhi,100")
BY_BRANCH = "SELECT Branch, SUM(Amount) AS Sales FROM Sales GROUP BY Branch ORDER BY Branch"


@pytest.fixture(autouse=True)
def _plain_dashboards(no_flags_tab):
    """New dashboards here get no Exceptions & Flags tab: these tests are about tiles."""


def upload(client, name, lines):
    file = SimpleUploadedFile(name, csv_bytes(*lines), "text/csv")
    return client.post(UPLOAD, {"files": [file]}, headers=HTMX)


def workspace_of(client):
    return store.get(client.session.get(SESSION_KEY))


@pytest.fixture
def loaded(client):
    upload(client, "Sales.csv", SALES)
    upload(client, "Targets.csv", TARGETS)
    return workspace_of(client)


def dataset(workspace, name):
    return next(d for d in workspace.datasets.values() if d.name == name)


def run(workspace, spec):
    plan = sql_query.plan_sql(workspace, spec)
    assert plan.ok, plan.problems
    return plan, querying.run_query(workspace.connection, plan)


def rows(workspace, spec):
    plan, result = run(workspace, spec)
    return [tuple(row[c.key] for c in plan.columns) for row in result.rows]


def make(workspace, sql):
    return SqlSpec(sql, sql_query.bind(workspace, sql))


def test_bind_finds_tables_and_ignores_with_blocks(loaded):
    sql = "WITH t AS (SELECT * FROM sales) SELECT * FROM t JOIN Targets USING (Branch)"
    tables = sql_query.bind(loaded, sql)
    assert tables == {
        "sales": dataset(loaded, "Sales").dataset_id,
        "Targets": dataset(loaded, "Targets").dataset_id,
    }


@pytest.mark.parametrize(
    ("sql", "says"),
    [
        ("DELETE FROM Sales", "Only a SELECT"),
        ("SELECT * FROM nope", "not one of the datasets"),
        ("SELECT * FROM read_csv('x.csv')", "not allowed"),
        ("SELECT * FROM Sales WHERE Amount > $min", "exception rules only"),
        ("SELECT * FROM Sales WHERE Amount > ?", "exception rules only"),
        ("SELECT 1", "at least one"),
    ],
)
def test_bind_refuses(loaded, sql, says):
    with pytest.raises(sql_check.SqlRefused, match=says):
        sql_query.bind(loaded, sql)


def test_result_columns_are_typed(loaded):
    plan, _ = run(
        loaded, make(loaded, "SELECT Branch, SUM(Amount) AS s, MAX(Date) d FROM Sales GROUP BY 1")
    )
    kinds = [(c.label, c.kind, c.is_value, c.number_format) for c in plan.columns]
    assert kinds[0] == ("Branch", "text", False, "")
    assert kinds[1][2] is True and kinds[1][3] in ("0", "2")
    assert kinds[2][1] == "date"


def test_join_and_calculated_field(loaded):
    sales = dataset(loaded, "Sales")
    sales.calculated.append(CalculatedField("Margin", "[Amount] - [Cost]"))
    sql = (
        "SELECT s.Branch, SUM(s.Margin) AS m, MAX(t.Target) AS t FROM Sales s "
        "JOIN Targets t ON s.Branch = t.Branch GROUP BY 1 ORDER BY 1"
    )
    assert rows(loaded, make(loaded, sql)) == [("Delhi", 30, 100), ("Pune", 90, 250)]


def test_dashboard_filters_apply_to_the_tables_first(loaded):
    spec = make(loaded, "SELECT SUM(Amount) AS total FROM Sales")
    spec.filters = [FilterItem("f", "Branch", op="in", values=["Pune"])]
    assert rows(loaded, spec) == [(300,)]
    spec.filters = [FilterItem("f", "Nope", op="in", values=["x"])]
    assert rows(loaded, spec) == [(650,)]  # no table has it: nothing filtered


def test_renamed_dataset_keeps_working_with_a_note(loaded):
    spec = make(loaded, BY_BRANCH)
    dataset(loaded, "Sales").name = "Sales 2025"
    plan, result = run(loaded, spec)
    assert len(result.rows) == 3
    assert "Sales is now called Sales 2025." in plan.notes
    # editing keeps the old name's meaning
    assert sql_query.bind(loaded, BY_BRANCH + " LIMIT 2", spec.tables) == spec.tables


def test_removed_dataset_is_a_problem(loaded):
    spec = make(loaded, BY_BRANCH)
    loaded.remove_dataset(dataset(loaded, "Sales").dataset_id)
    plan = sql_query.plan_sql(loaded, spec)
    assert not plan.ok and "removed" in plan.problems[0]


def test_wrong_column_is_a_clear_problem(loaded):
    spec = make(loaded, "SELECT Nope FROM Sales")
    plan = sql_query.plan_sql(loaded, spec)
    assert not plan.ok and "did not run" in plan.problems[0] and "Nope" in plan.problems[0]


def test_slow_sql_is_stopped(loaded, settings):
    settings.MY_INSIGHTS = {**settings.MY_INSIGHTS, "QUERY_RUN_SECONDS": 0.2}
    sales = dataset(loaded, "Sales")
    loaded.connection.execute(
        f'CREATE OR REPLACE TABLE "{sales.table_name}" AS SELECT range AS v FROM range(3000000)'
    )
    sales.calculated.clear()
    spec = make(loaded, "SELECT count(*) AS n FROM Sales x, Sales y WHERE (x.v + y.v) % 7 = 3")
    plan = sql_query.plan_sql(loaded, spec)
    if plan.ok:
        with pytest.raises(querying.QueryFailed, match="longer than"):
            querying.run_query(loaded.connection, plan)
    else:
        assert "longer than" in plan.problems[0]
    assert loaded.connection.execute("SELECT 1").fetchall() == [(1,)]


def test_dollar_inside_text_is_fine(loaded):
    sql = "SELECT * FROM Sales WHERE Branch <> 'paid $cash'"
    assert len(rows(loaded, make(loaded, sql))) == 4


def test_next_name(loaded):
    assert sql_query.next_name(loaded) == "SQL query 1"


# ---------- the SQL screen ----------

SQL_URL = reverse("my_insights:query_sql")


def post(client, sql, **fields):
    return client.post(SQL_URL, {"sql": sql, **fields}, headers=HTMX)


def test_hand_sql_runs_saves_and_reopens_without_ai(client, loaded):
    with insights_settings(ALLOW_AI=False):
        page = client.get(SQL_URL + f"?dataset={dataset(loaded, 'Sales').dataset_id}")
        assert page.status_code == 200 and 'FROM "Sales"' in html.unescape(page.content.decode())
        shown = html.unescape(post(client, BY_BRANCH).content.decode())
        assert "Pune" in shown and "300" in shown and "Ask AI to change it" not in shown
        response = post(client, BY_BRANCH, action="save", name="")
    url = response.headers["HX-Redirect"]
    [saved] = loaded.queries.values()
    assert saved.name == "SQL query 1" and saved.spec.sql == BY_BRANCH
    assert f"open={saved.query_id}" in url
    # the builder address sends an SQL query to its own screen
    redirect = client.get(reverse("my_insights:query") + f"?open={saved.query_id}")
    assert redirect.status_code == 302 and redirect.url.startswith(SQL_URL)
    page = html.unescape(client.get(redirect.url).content.decode())
    assert "Save changes" in page and BY_BRANCH in page
    home = client.get(reverse("my_insights:queries")).content.decode()
    assert "SQL query 1" in home and ">SQL<" in home


def test_unsafe_or_broken_sql_is_shown_and_not_saved(client, loaded):
    page = html.unescape(post(client, "DROP TABLE Sales", action="save").content.decode())
    assert "Only a SELECT" in page and "Fix the problems" in page
    page = html.unescape(post(client, "SELECT Nope FROM Sales").content.decode())
    assert "did not run" in page
    assert not loaded.queries


def test_join_query_goes_with_either_dataset(client, loaded):
    sql = (
        "SELECT s.Branch, SUM(Amount) a, MAX(Target) t FROM Sales s "
        "JOIN Targets USING (Branch) GROUP BY 1"
    )
    post(client, sql, action="save", name="Vs target")
    assert len(loaded.queries) == 1
    loaded.remove_dataset(dataset(loaded, "Targets").dataset_id)
    assert not loaded.queries


def chart_option(page: str) -> dict:
    found = re.search(r'id="insights-chart-option"[^>]*>(.*?)</script>', page, re.DOTALL)
    assert found, "no chart drawn"
    return json.loads(found.group(1))


def test_chart_defaults_and_save(client, loaded):
    option = chart_option(post(client, BY_BRANCH, tab="chart").content.decode())
    assert option["xAxis"]["data"] == ["Delhi", "Mumbai", "Pune"]
    monthly = "SELECT Date, SUM(Amount) AS s FROM Sales GROUP BY 1 ORDER BY 1"
    option = chart_option(post(client, monthly, tab="chart").content.decode())
    assert option["series"][0]["type"] == "line"
    response = post(client, BY_BRANCH, action="save_chart", chart_name="Branch bars")
    assert "saved=chart" in response.headers["HX-Redirect"]
    [chart] = loaded.charts.values()
    assert chart.own_query.sql == BY_BRANCH and chart.spec.x == key_of("Branch")
    opened = client.get(reverse("my_insights:query") + f"?chart={chart.chart_id}")
    assert opened.status_code == 302 and opened.url.startswith(SQL_URL)


def test_export_and_answer_as_a_dataset(client, loaded):
    page = post(client, BY_BRANCH).content.decode()
    draft = page.split('name="draft" value="')[1].split('"')[0]
    csv_text = client.get(reverse("my_insights:query_export", args=[draft, "csv"]))
    csv_text = b"".join(csv_text.streaming_content).decode()
    assert csv_text.splitlines()[0].lstrip("﻿") == "Branch,Sales" and "Pune,300" in csv_text
    xlsx = client.get(reverse("my_insights:query_export", args=[draft, "xlsx"]))
    assert xlsx.status_code == 200
    post(client, BY_BRANCH, action="save", name="By branch")
    [saved] = loaded.queries.values()
    client.post(reverse("my_insights:query_as_dataset", args=[saved.query_id]), headers=HTMX)
    made = next(d for d in loaded.datasets.values() if d.query_id == saved.query_id)
    assert [c.name for c in made.columns] == ["Branch", "Sales"] and made.row_count == 3


# ---------- dashboards ----------


def board_with(loaded, sql, kind, **tile):
    spec = make(loaded, sql)
    query = SavedQuery(loaded.new_query_id(), f"Q{loaded._next_query_id}", spec)
    loaded.queries[query.query_id] = query
    board = dash.create(loaded, f"Board {query.query_id}")
    made = dash.add_tile(board, kind, query_id=query.query_id, **tile)
    return board, made


def test_dashboard_filter_changes_totals_and_names_what_it_skips(loaded):
    board, table = board_with(loaded, BY_BRANCH, "table")
    board.filters = [
        FilterItem("f1", "Date", op="between", values=["2026-02-01", "2026-02-28"]),
        FilterItem("f2", "Branch", op="in", values=["Pune", "Delhi"]),
    ]
    fields = dash.dashboard_fields(loaded, board)
    view = dash.build_tile(loaded, board, table, fields, [])
    assert not view.problem, view.problem
    totals = {row["s0"]: row["s1"] for row in view.result.rows}
    assert totals == {"Delhi": 50, "Pune": 200}
    assert view.filtered_by == ["Date", "Branch"]
    # a field no table of the SQL has is named, not used
    view = dash.build_tile(loaded, board, table, fields, [], today=None)
    board2, table2 = board_with(loaded, "SELECT Branch, Target FROM Targets", "table")
    board2.filters = [FilterItem("f1", "Amount", op="gt", values=["10"])]
    wanted = {"Amount": dash.FieldChoice("Amount", "integer", "number", 1)}
    view = dash.build_tile(loaded, board2, table2, wanted, [])
    assert any("Not filtered by Amount" in text for text in view.skipped)


def key_of(name: str) -> str:
    """The stable key charts and KPIs use for an SQL column (its first use)."""
    plan = querying.QueryPlan(columns=[querying.ResultColumn("s0", name, "text")])
    return sql_query.column_keys(plan)["s0"]


def test_sql_kpi_reads_the_first_row_and_warns(loaded):
    board, kpi = board_with(
        loaded, "SELECT SUM(Amount) AS Total FROM Sales", "card", value_key=key_of("Total")
    )
    view = dash.build_tile(loaded, board, kpi, dash.dashboard_fields(loaded, board), [])
    assert view.card_value == "650" and not view.problem
    board, kpi = board_with(loaded, BY_BRANCH, "card", value_key=key_of("Sales"))
    view = dash.build_tile(loaded, board, kpi, {}, [])
    assert view.card_value == "50" and "first row only" in view.notes[-1]
    choices = dash.value_choices(loaded, loaded.queries[kpi.query_id])
    assert choices == [(key_of("Sales"), "Sales")]


def test_repeated_column_names_get_their_own_keys(loaded):
    plan = sql_query.plan_sql(
        loaded, make(loaded, "SELECT Branch, count(*) AS n, sum(Amount) AS n FROM Sales GROUP BY 1")
    )
    keys = sql_query.column_keys(plan)
    assert len(set(keys.values())) == 3
    assert all(querying.re.fullmatch(r"[a-z0-9]{1,16}", key) for key in keys.values())


def test_click_filter_only_on_a_real_field(loaded):
    for sql, clickable in (
        (BY_BRANCH, True),
        ("SELECT upper(Branch) AS b, SUM(Amount) s FROM Sales GROUP BY 1", False),
    ):
        spec = make(loaded, sql)
        query = SavedQuery(loaded.new_query_id(), f"Q{len(loaded.queries)}", spec)
        loaded.queries[query.query_id] = query
        chart = SavedChart(loaded.new_chart_id(), f"C{query.query_id}", ChartSpec(), query.query_id)
        loaded.charts[chart.chart_id] = chart
        board = dash.create(loaded, f"B{query.query_id}")
        made = dash.add_tile(board, "chart", chart_id=chart.chart_id)
        view = dash.build_tile(loaded, board, made, dash.dashboard_fields(loaded, board), [])
        assert view.option is not None, view.problem
        assert (view.click["x"] is not None) == clickable


# ---------- recipes ----------


def test_recipe_round_trip_to_a_differently_named_dataset(loaded):
    loaded.queries[1] = SavedQuery(1, "By branch", make(loaded, BY_BRANCH))
    data = recipe.to_recipe(loaded, "R")
    assert data["queries"][0]["spec"]["sql"] == BY_BRANCH
    read = recipe.read_recipe(json.dumps(data).encode())
    _, other = store.create()
    load_file(other, "Sales Dec.csv", csv_bytes(*SALES))
    load_file(other, "Targets.csv", csv_bytes(*TARGETS))
    sales_dec = next(d for d in other.datasets.values() if d.name == "Sales Dec")
    matches = recipe.guess_matches(read, other)
    matches[dataset(loaded, "Sales").dataset_id] = sales_dec.dataset_id
    recipe.apply_recipe(other, read, matches)
    [copied] = other.queries.values()
    assert copied.spec.tables == {"Sales": sales_dec.dataset_id}
    assert len(rows(other, copied.spec)) == 3


def test_recipe_with_a_missing_column_stops_the_load(loaded):
    loaded.queries[1] = SavedQuery(1, "By branch", make(loaded, BY_BRANCH))
    read = recipe.read_recipe(json.dumps(recipe.to_recipe(loaded, "R")).encode())
    sales_id = dataset(loaded, "Sales").dataset_id
    entry = next(e for e in read["datasets"] if e["id"] == sales_id)
    assert {"Branch", "Amount"} <= {name for name, _ in recipe.needed_columns(entry)}
    _, other = store.create()
    load_file(other, "Sales.csv", csv_bytes("Invoice,Branch", "I1,Pune"))
    with pytest.raises(Exception, match="Amount"):
        recipe.apply_recipe(other, read, recipe.guess_matches(read, other))
    assert not other.queries


def test_version_1_recipes_still_load(loaded):
    data = recipe.to_recipe(loaded, "Old")
    data["my_insights_recipe"] = 1
    assert recipe.read_recipe(json.dumps(data).encode())["name"] == "Old"


# ---------- review fixes ----------


def test_sorting_after_another_query_ran_does_not_crash(client, loaded):
    page = post(client, BY_BRANCH).content.decode()
    draft = page.split('name="draft" value="')[1].split('"')[0]
    loaded.query_result_cache = None  # another tab ran a query since
    table = client.get(reverse("my_insights:query_table", args=[draft]) + "?sort=s1", headers=HTMX)
    assert table.status_code == 200 and "Pune" in table.content.decode()


def test_sort_click_on_the_sql_screen_keeps_every_column(client, loaded):
    # The table's sort links: "/query/table/<draft>/?draft=…&sort=…" (django-datatable
    # 0.4.1+), or before that "?draft=…&sort=…" on the SQL screen's own address.
    page = html.unescape(post(client, "SELECT * FROM Sales").content.decode())
    link = re.search(r'hx-get="([^"?]*\?draft=\w+&sort=s0)"', page).group(1)
    table = client.get(link if link.startswith("/") else SQL_URL + link, headers=HTMX)
    table = table.content.decode()
    assert table.count("<th") == page.count("<th") and table.count("<td") == 20
    assert "Mumbai" in table and "LIMIT" not in table  # the sorted result, not a fresh page


def test_a_builder_query_is_never_turned_into_sql(client, loaded):
    builder = SavedQuery(
        loaded.new_query_id(), "Boxes", querying.QuerySpec(dataset(loaded, "Sales").dataset_id)
    )
    loaded.queries[builder.query_id] = builder
    post(client, BY_BRANCH, action="save", name="Mine", query_id=str(builder.query_id))
    assert not isinstance(builder.spec, SqlSpec) and builder.name == "Boxes"
    assert len(loaded.queries) == 2  # saved as a new SQL query instead


def test_empty_name_keeps_the_saved_name(client, loaded):
    post(client, BY_BRANCH, action="save", name="By branch")
    [saved] = loaded.queries.values()
    post(client, BY_BRANCH + " LIMIT 2", action="save", name="", query_id=str(saved.query_id))
    assert saved.name == "By branch" and saved.spec.sql.endswith("LIMIT 2")


def test_recipe_with_an_sql_chart_and_kpi_loads_again(loaded):
    loaded.queries[1] = SavedQuery(1, "By branch", make(loaded, BY_BRANCH))
    plan = sql_query.plan_sql(loaded, loaded.queries[1].spec)
    question, shaped, _ = sql_query.chart_parts(plan, [])
    chart = charting.default_chart(question, shaped)
    chart.names = charting.names_of(question, shaped)
    chart.hidden = []
    loaded.charts[1] = SavedChart(1, "Bars", chart, query_id=1)
    board = dash.create(loaded, "Board")
    dash.add_tile(board, "chart", chart_id=1)
    dash.add_tile(board, "card", query_id=1, value_key=key_of("Sales"))
    read = recipe.read_recipe(json.dumps(recipe.to_recipe(loaded, "R")).encode())
    _, other = store.create()
    load_file(other, "Sales.csv", csv_bytes(*SALES))
    load_file(other, "Targets.csv", csv_bytes(*TARGETS))
    recipe.apply_recipe(other, read, recipe.guess_matches(read, other))
    new_board = next(iter(other.dashboards.values()))
    fields = dash.dashboard_fields(other, new_board)
    drawn = dash.build_tile(other, new_board, new_board.tiles[0], fields, [])
    kpi = dash.build_tile(other, new_board, new_board.tiles[1], fields, [])
    assert drawn.option is not None and kpi.card_value == "50", (drawn.problem, kpi.problem)


def test_follow_up_describes_only_the_sql_tables(client, loaded, monkeypatch):
    from my_insights import ai_assist

    seen = {}

    def fake_ask(settings, messages):
        seen["system"] = messages[0]["content"]
        return json.dumps({"sql": BY_BRANCH, "explanation": "x", "name": "x"})

    monkeypatch.setattr(ai_assist, "ask", fake_ask)
    loaded.ai_settings = ai_assist.AiSettings("https://api.example.com/v1", "k", "m")
    tables = json.dumps({"Sales": dataset(loaded, "Sales").dataset_id})
    client.post(
        reverse("my_insights:ai_draft"),
        {"question": "only Pune", "from": "query", "sql": BY_BRANCH, "tables": tables},
        headers=HTMX,
    )
    assert 'Dataset "Sales"' in seen["system"] and "Targets" not in seen["system"]

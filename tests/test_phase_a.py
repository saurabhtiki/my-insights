"""Phase A: the shared measures list, and the Query Builder without drag and drop."""

import json
from datetime import date

import pytest

from my_insights import exporting, measures, querying, recipe
from my_insights.loading import load_file
from my_insights.workspace import (
    FilterItem,
    GroupItem,
    QuerySpec,
    SavedQuery,
    SortItem,
    ValueItem,
)
from tests.conftest import csv_bytes
from tests.test_querying import QUERY, post, upload

TODAY = date(2026, 11, 10)
DATA = csv_bytes(
    "Branch,Sales,Day,Paid,Note",
    "DEL,10,05-04-2026,yes,ab",
    "MUM,20,20-04-2026,no,abcd",
    "DEL,30,03-05-2026,yes,ab",
    "MUM,,10-05-2026,,x",
    "KOL,40,,yes,abc",
)


@pytest.fixture
def data(workspace):
    return workspace, load_file(workspace, "data.csv", DATA)[0]


def one(workspace, dataset, column, agg):
    """The grand total of one measure on one column (no Group by)."""
    spec = QuerySpec(dataset.dataset_id, [], [ValueItem("v", column, agg)])
    plan = querying.plan_query(spec, dataset, TODAY)
    assert not plan.problems, plan.problems
    result = querying.run_query(workspace.connection, plan, None)
    column_view = plan.columns[0]
    value = result.rows[0][column_view.key]
    return value, querying.format_value(value, column_view), column_view


def by_branch(workspace, dataset, values, filters=(), top_n=None, sorts=()):
    spec = QuerySpec(
        dataset.dataset_id,
        [GroupItem("g", "Branch")],
        list(values),
        list(filters),
        list(sorts),
        top_n,
    )
    plan = querying.plan_query(spec, dataset, TODAY)
    assert not plan.problems, plan.problems
    result = querying.run_query(workspace.connection, plan, top_n)
    return plan, result


# ---------- measures on numbers ----------


def test_number_measures(data):
    workspace, dataset = data
    expected = {
        "sum": 100,
        "avg": 25,
        "min": 10,
        "max": 40,
        "median": 25,
        "count": 4,
        "count_unique": 4,
        "first": 10,
        "last": 40,
        "range": 30,
        "count_blank": 1,
    }
    for agg, answer in expected.items():
        assert one(workspace, dataset, "Sales", agg)[0] == answer, agg
    stddev = one(workspace, dataset, "Sales", "stddev")[0]
    assert round(stddev, 4) == 12.9099  # 10, 20, 30, 40
    assert one(workspace, dataset, "Sales", "pct_total")[1] == "100.00%"


def test_known_answer_from_the_plan(workspace):
    """10, 20, 30 and a blank → Sum 60, Average 20, Count 3, Blanks 1, Range 20, Std Dev 10."""
    dataset = load_file(workspace, "s.csv", csv_bytes("Id,Sales", "1,10", "2,20", "3,30", "4,"))[0]
    answers = {
        agg: one(workspace, dataset, "Sales", agg)[0]
        for agg in ("sum", "avg", "count", "count_blank", "range", "stddev", "first", "last")
    }
    assert answers == {
        "sum": 60,
        "avg": 20,
        "count": 3,
        "count_blank": 1,
        "range": 20,
        "stddev": 10,
        "first": 10,
        "last": 30,
    }


def test_percent_of_total_per_group(data):
    workspace, dataset = data
    plan, result = by_branch(workspace, dataset, [ValueItem("p", "Sales", "pct_total")])
    shares = {row["g0"]: round(row["v0"], 2) for row in result.rows}
    assert shares == {"DEL": 40.0, "KOL": 40.0, "MUM": 20.0}
    assert plan.columns[1].label == "% of Total of Sales"
    assert querying.format_value(40.0, plan.columns[1]) == "40.00%"
    assert result.totals["v0"] == 100


def test_percent_of_total_after_filters_before_top_n(data):
    workspace, dataset = data
    not_kol = FilterItem("f", "Branch", "", "not_in", ["KOL"])
    _, result = by_branch(workspace, dataset, [ValueItem("p", "Sales", "pct_total")], [not_kol])
    assert {row["g0"]: round(row["v0"], 2) for row in result.rows} == {"DEL": 66.67, "MUM": 33.33}
    # Top 1 still counts every filtered row: DEL keeps 40%, and the Total stays empty
    sort = SortItem("s", "p", descending=True)
    _, result = by_branch(
        workspace, dataset, [ValueItem("p", "Sales", "pct_total")], top_n=1, sorts=[sort]
    )
    assert len(result.rows) == 1 and round(result.rows[0]["v0"], 2) == 40.0
    assert result.totals["v0"] is None


def test_a_total_filter_keeps_shares_of_all_groups(data):
    """The total filter runs after the shares: MUM (20%) is left out, DEL stays 40%, not 50%."""
    workspace, dataset = data
    total = FilterItem("f", "", "p", "gt", ["30"])
    _, result = by_branch(workspace, dataset, [ValueItem("p", "Sales", "pct_total")], [total])
    assert {row["g0"]: round(row["v0"], 2) for row in result.rows} == {"DEL": 40.0, "KOL": 40.0}
    by_sum = FilterItem("f", "", "s", "gt", ["30"])  # a filter on another value: same idea
    _, result = by_branch(
        workspace,
        dataset,
        [ValueItem("s", "Sales", "sum"), ValueItem("p", "Sales", "pct_total")],
        [by_sum],
    )
    assert {row["g0"]: round(row["v1"], 2) for row in result.rows} == {"DEL": 40.0, "KOL": 40.0}


def test_across_cells_stay_shares_of_all_rows(data):
    workspace, dataset = data
    spec = QuerySpec(
        dataset.dataset_id,
        [GroupItem("g", "Branch")],
        [ValueItem("p", "Sales", "pct_total")],
        [FilterItem("f", "", "p", "gt", ["30"])],
    )
    spec.across = GroupItem("a", "Paid")
    plan = querying.plan_query(spec, dataset, TODAY)
    assert not plan.problems, plan.problems
    cells = workspace.connection.execute(plan.cell_sql, plan.cell_params).fetchall()
    assert [(row[0], row[1], round(row[2], 2)) for row in cells] == [
        ("DEL", True, 40.0),
        ("KOL", True, 40.0),
    ]


def test_percent_keeps_its_sign_with_a_number_format(data):
    _workspace, dataset = data
    spec = QuerySpec(dataset.dataset_id, [], [ValueItem("v", "Sales", "pct_total", "", "r0")])
    column = querying.plan_query(spec, dataset, TODAY).columns[0]
    assert querying.format_value(25.0, column) == "25%"


def test_old_headings_stay_so_query_datasets_keep_their_columns(data):
    _, dataset = data
    catalog = querying.field_catalog(dataset)
    assert querying.value_label(ValueItem("v", "Note", "count_unique"), catalog) == (
        "Count unique of Note"
    )
    assert querying.value_label(ValueItem("v", "Day", "max"), catalog) == "Max of Day"
    labels = {key: label for key, label, _ in querying.aggregations_for(catalog["Day"])}
    assert labels["max"] == "Latest"  # the dropdown uses the new words


def test_min_and_max_of_yes_no_still_work_for_old_queries(data):
    workspace, dataset = data
    assert one(workspace, dataset, "Paid", "max")[0] is True
    offered = [
        key for key, _, _ in querying.aggregations_for(querying.field_catalog(dataset)["Paid"])
    ]
    assert "max" not in offered


# ---------- text, dates, yes / no ----------


def test_text_measures(workspace):
    dataset = load_file(
        workspace, "t.csv", csv_bytes("Id,Name", "1,b", "2,a", "3,b", "4,a", "5,", "6,cc", "7,dddd")
    )[0]
    assert one(workspace, dataset, "Name", "most_common")[0] == "a"  # a and b tie: A → Z
    assert one(workspace, dataset, "Name", "least_common")[0] == "cc"  # cc and dddd tie
    assert one(workspace, dataset, "Name", "longest")[0] == 4
    assert one(workspace, dataset, "Name", "shortest")[0] == 1
    assert one(workspace, dataset, "Name", "first")[0] == "b"
    assert one(workspace, dataset, "Name", "last")[0] == "dddd"
    assert one(workspace, dataset, "Name", "count_blank")[0] == 1
    assert one(workspace, dataset, "Name", "count_unique")[0] == 4


def test_date_measures(data):
    workspace, dataset = data
    assert one(workspace, dataset, "Day", "min")[1] == "05-04-2026"
    assert one(workspace, dataset, "Day", "max")[1] == "10-05-2026"
    assert one(workspace, dataset, "Day", "range_days")[0] == 35
    assert one(workspace, dataset, "Day", "distinct_days")[0] == 4
    assert one(workspace, dataset, "Day", "distinct_months")[0] == 2
    assert one(workspace, dataset, "Day", "first")[1] == "05-04-2026"
    assert one(workspace, dataset, "Day", "count_blank")[0] == 1
    _, _, column = one(workspace, dataset, "Day", "max")
    assert column.label == "Max of Day"


def test_yes_no_measures(data):
    workspace, dataset = data
    assert one(workspace, dataset, "Paid", "count_yes")[0] == 3
    assert one(workspace, dataset, "Paid", "count_no")[0] == 1
    assert one(workspace, dataset, "Paid", "pct_yes")[1] == "75.00%"  # blank left out


def test_measures_only_offered_for_their_column_types(data):
    _, dataset = data
    catalog = querying.field_catalog(dataset)
    offered = {
        name: [key for key, _, _ in querying.aggregations_for(catalog[name])]
        for name in ("Sales", "Note", "Day", "Paid")
    }
    assert "sum" in offered["Sales"] and "sum" not in offered["Note"]
    assert "most_common" in offered["Note"] and "most_common" not in offered["Sales"]
    assert "range_days" in offered["Day"] and "range" not in offered["Day"]
    assert offered["Paid"][:3] == ["count_yes", "count_no", "pct_yes"]
    labels = {key: label for key, label, _ in querying.aggregations_for(catalog["Day"])}
    assert labels["min"] == "Earliest" and labels["max"] == "Latest"
    for kind, keys in measures.ORDER.items():  # every listed measure works on that kind
        assert all(kind in measures.MEASURES[key].kinds for key in keys), kind


def test_a_measure_that_does_not_fit_falls_back(data):
    _workspace, dataset = data
    value = ValueItem("v", "Note", "sum")  # Sum of text: not allowed
    spec = QuerySpec(dataset.dataset_id, [], [value])
    querying.plan_query(spec, dataset, TODAY)
    assert value.agg == "count_unique"


def test_combined_dataset_first_and_last_still_work(workspace):
    """A combined dataset is a view (no row order): First / Last use the rows as read."""
    sql = measures.measure_sql("first", 'src."X"', None)
    assert "rowid" not in sql and sql.startswith("first(")
    assert "rowid" in measures.measure_sql("first", 'src."X"', "src.rowid")


def test_excel_format_for_percent(data):
    workspace, dataset = data
    _, _, column = one(workspace, dataset, "Sales", "pct_total")
    assert exporting.excel_number_format(column) == '0.00"%"'


# ---------- old saved work ----------


def test_old_keys_and_recipes_still_work(data):
    workspace, dataset = data
    assert {"sum", "avg", "median", "count", "count_unique", "min", "max"} <= set(measures.MEASURES)
    assert one(workspace, dataset, "Branch", "count_unique")[0] == 3
    assert one(workspace, dataset, "Sales", "avg")[0] == 25
    assert {"stddev", "pct_total", "most_common", "rows", "formula"} <= recipe.AGGREGATIONS


# ---------- the screen: no drag and drop ----------


@pytest.mark.django_db
def test_query_page_has_no_drag_and_drop(client):
    _workspace, dataset = upload(client, "data.csv", DATA)
    page = client.get(QUERY + f"?dataset={dataset.dataset_id}").content.decode()
    assert "Sortable" not in page and "data-field-list" not in page and "drop_action" not in page
    assert "Drag a field" not in page and "Drag fields" not in page
    assert 'placeholder="Search fields"' in page  # + Add menus have a search box
    assert "ƒ Calculated fields" in page and "None yet" in page


@pytest.mark.django_db
def test_calculated_fields_are_listed_with_change_and_remove(client):
    workspace, dataset = upload(client, "data.csv", DATA)
    querying.save_formula(workspace, dataset, "Double", "[Sales] * 2")
    page = client.get(QUERY + f"?dataset={dataset.dataset_id}").content.decode()
    assert 'aria-label="Change Double"' in page and 'value="remove_formula:Double"' in page
    assert "None yet" not in page


def _groups_form(keys):
    return {"groups": list(keys), **{f"{key}_column": column for key, column in keys.items()}}


@pytest.mark.django_db
def test_move_up_and_down(client):
    workspace, dataset = upload(client, "data.csv", DATA)
    keys = {"ka": "Branch", "kb": "Note", "kc": "Day"}
    post(client, dataset, **_groups_form(keys), action="move_up:kb")
    assert [g.column for g in workspace.query_drafts["tab1"].groups] == ["Note", "Branch", "Day"]
    post(client, dataset, **_groups_form(keys), action="move_down:kc")  # already last
    assert [g.column for g in workspace.query_drafts["tab1"].groups] == ["Branch", "Note", "Day"]
    page = post(client, dataset, **_groups_form(keys)).content.decode()
    assert page.count('value="move_up:ka"') == 1
    up_first = page.split('value="move_up:ka"')[1].split(">")[0]
    assert "disabled" in up_first  # the first item can't move up


@pytest.mark.django_db
def test_filters_move_only_inside_their_own_box(client):
    workspace, dataset = upload(client, "data.csv", DATA)
    form = {
        "filters": ["fa", "fb", "fc"],
        "fa_column": "Branch",
        "fa_op": "contains",
        "fa_a": "D",
        "fb_column": "Note",
        "fb_op": "contains",
        "fb_a": "a",
        "fb_any": "1",
        "fc_column": "Branch",
        "fc_op": "contains",
        "fc_a": "M",
    }
    post(client, dataset, **form, action="move_up:fc")  # jumps over fb (another box)
    assert [f.key for f in workspace.query_drafts["tab1"].filters] == ["fc", "fb", "fa"]


@pytest.mark.django_db
def test_values_dropdown_offers_the_new_measures(client):
    workspace, dataset = upload(client, "data.csv", DATA)
    page = post(client, dataset, action="add_value:Sales").content.decode()
    assert ">Std Dev<" in page and ">% of Total<" in page
    key = workspace.query_drafts["tab1"].values[0].key
    page = post(
        client, dataset, values=key, **{f"{key}_column": "Sales", f"{key}_agg": "pct_total"}
    ).content.decode()
    assert "100.00%" in page
    assert "No field matches" in page  # the + Add search's empty line


def test_saved_query_with_old_keys_runs(data):
    workspace, dataset = data
    spec = QuerySpec(
        dataset.dataset_id,
        [GroupItem("g", "Branch")],
        [ValueItem("a", "Sales", "avg"), ValueItem("u", "Note", "count_unique")],
    )
    workspace.queries[1] = SavedQuery(1, "Old", spec)
    plan = querying.plan_query(spec, dataset, TODAY)
    result = querying.run_query(workspace.connection, plan, None)
    assert [c.label for c in plan.columns] == [
        "Branch",
        "Average of Sales",
        "Count unique of Note",
    ]
    assert {row["g0"]: row["v0"] for row in result.rows}["DEL"] == 20
    assert json.dumps([c.label for c in plan.columns])  # plain strings

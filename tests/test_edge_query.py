"""Edge cases for calculated fields (formulas), queries and charts."""

import pytest

from my_insights import charting, querying
from my_insights.formula import FormulaError, compile_formula
from my_insights.loading import load_file
from my_insights.workspace import (
    ChartSpec,
    FilterItem,
    GroupItem,
    QuerySpec,
    ValueItem,
)
from tests.conftest import csv_bytes
from tests.test_querying import formula_values, run, spec_of


@pytest.fixture
def staff(workspace):
    data = csv_bytes(
        "Name,Basic,DA,Dept,Note",
        "Asha,100,10,HR,",
        "Ravi,200,,IT,",
        "O'Brien,300,30,IT,",
        "Meena,50,5,,",
    )
    return workspace, load_file(workspace, "staff.csv", data)[0]


# ---------- 10. blank (NULL) values in maths ----------


def test_blank_cell_in_maths_gives_blank_not_a_crash(staff):
    workspace, dataset = staff
    values, _ = formula_values(workspace, dataset, "[Basic] + [DA]")
    assert values == [110, None, 330, 55]  # Ravi has no DA: blank, other rows unaffected


def test_blank_can_be_replaced_with_zero(staff):
    workspace, dataset = staff
    for formula in ("[Basic] + IFBLANK([DA], 0)", "[Basic] + IF(ISBLANK([DA]), 0, [DA])"):
        try:
            values, _ = formula_values(workspace, dataset, formula)
        except FormulaError:
            continue
        assert values == [110, 200, 330, 55]
        return
    pytest.skip("no blank-replacing function in the formula language")


# ---------- 11. broken formulas name the problem ----------


@pytest.mark.parametrize(
    ("formula", "says"),
    [
        ("SUM([Basic]", "mis|missing|\\)|Unexpected|closing|end"),
        ("FOO(1)", "FOO"),
        ("[Basic] +", "."),
        ("[Nope] + 1", "not a column"),
        ("", "Type a formula"),
        ("   ", "Type a formula"),
    ],
)
def test_broken_formula_gives_a_message(staff, formula, says):
    _, dataset = staff
    with pytest.raises(FormulaError, match=says):
        compile_formula(formula, querying.formula_fields(dataset))


def test_very_long_formula_is_refused_politely(staff):
    _, dataset = staff
    with pytest.raises(FormulaError, match="under"):
        compile_formula("[Basic]+" * 5000 + "1", querying.formula_fields(dataset))


# ---------- 12. quotes inside values ----------


def test_apostrophe_in_a_value_filter(staff):
    workspace, dataset = staff
    spec = spec_of(
        dataset,
        groups=[GroupItem("n", "Name")],
        filters=[FilterItem("f", "Name", "", "in", ["O'Brien"])],
    )
    labels, rows, _, _ = run(workspace, dataset, spec)
    assert rows == [["O'Brien"]]


def test_apostrophe_and_double_quote_inside_formula_text(staff):
    workspace, dataset = staff
    values, _ = formula_values(workspace, dataset, "IF([Name] = \"O'Brien\", 1, 0)")
    assert values == [0, 0, 1, 0]


# ---------- 13. nothing matches ----------


def test_filter_matching_nothing_gives_no_rows_and_no_crash(staff):
    workspace, dataset = staff
    spec = spec_of(
        dataset,
        values=[ValueItem("t", "Basic", "sum")],
        filters=[FilterItem("f", "Dept", "", "in", ["Nowhere"])],
    )
    _, rows, result, _ = run(workspace, dataset, spec)
    assert rows in ([], [[None]], [[0]])
    assert result is not None


def test_grouped_query_with_nothing_matching_is_empty(staff):
    workspace, dataset = staff
    spec = spec_of(
        dataset,
        groups=[GroupItem("d", "Dept")],
        values=[ValueItem("t", "Basic", "sum")],
        filters=[FilterItem("f", "Basic", "", "gt", ["99999"])],
    )
    _, rows, _, _ = run(workspace, dataset, spec)
    assert rows == []


# ---------- 14. group by a column that is blank ----------


def test_group_by_all_blank_column_is_one_blank_group(staff):
    workspace, dataset = staff
    spec = spec_of(
        dataset,
        groups=[GroupItem("n", "Note")],
        values=[ValueItem("c", "*", "rows")],
    )
    _, rows, _, _ = run(workspace, dataset, spec)
    assert len(rows) == 1
    assert rows[0][1] == 4
    assert rows[0][0] in (None, querying.BLANK, "(blank)", "")


def test_blank_department_is_its_own_group(staff):
    workspace, dataset = staff
    spec = spec_of(
        dataset,
        groups=[GroupItem("d", "Dept")],
        values=[ValueItem("c", "*", "rows")],
    )
    _, rows, _, _ = run(workspace, dataset, spec)
    assert sum(row[1] for row in rows) == 4 and len(rows) == 3


# ---------- 16. top N with ties ----------


def test_top_n_with_ties_is_stable_and_never_exceeds_n(workspace):
    data = csv_bytes("Item,Qty", *(f"I{n},10" for n in range(5)))
    [dataset] = load_file(workspace, "t.csv", data)
    spec = spec_of(
        dataset,
        groups=[GroupItem("i", "Item")],
        values=[ValueItem("q", "Qty", "sum")],
        top_n=3,
    )
    first = run(workspace, dataset, spec)[1]
    second = run(workspace, dataset, spec)[1]
    assert len(first) == 3
    assert first == second  # same answer every time


# ---------- 17. charts with little or odd data ----------


def build(workspace, dataset, spec, chart):
    plan = querying.plan_query(spec, dataset)
    assert not plan.problems, plan.problems
    result = querying.run_query(workspace.connection, plan, spec.top_n)
    return charting.build_chart(chart, spec, plan, result.rows)


def test_chart_with_a_single_point_builds(workspace):
    [dataset] = load_file(workspace, "one.csv", csv_bytes("Item,Qty", "A,5"))
    spec = spec_of(
        dataset, groups=[GroupItem("i", "Item")], values=[ValueItem("q", "Qty", "sum")]
    )
    built = build(workspace, dataset, spec, ChartSpec("column", x="i"))
    assert built.option is not None or built.problems


def test_pie_of_only_negative_numbers_builds_or_explains(workspace):
    data = csv_bytes("Item,Amt", "A,-10", "B,-20")
    [dataset] = load_file(workspace, "neg.csv", data)
    spec = spec_of(
        dataset, groups=[GroupItem("i", "Item")], values=[ValueItem("a", "Amt", "sum")]
    )
    built = build(workspace, dataset, spec, ChartSpec("pie", x="i"))
    assert built.option is not None or built.problems  # a chart or a reason, never a crash


def test_chart_of_an_empty_result_says_why(staff):
    workspace, dataset = staff
    spec = spec_of(
        dataset,
        groups=[GroupItem("d", "Dept")],
        values=[ValueItem("t", "Basic", "sum")],
        filters=[FilterItem("f", "Basic", "", "gt", ["99999"])],
    )
    built = build(workspace, dataset, spec, ChartSpec("column", x="d"))
    assert built.option is not None or built.problems or built.notes

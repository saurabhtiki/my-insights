"""Phase 13c: the Wrong calculation check. A column is worked out again from a formula and rows
where it differs are flagged: numbers (with an allowed difference and/or %), text (capitals and
end spaces ignored) and dates (an allowed number of days)."""

import html

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from my_insights import checks, querying, rules
from my_insights.checks import CheckProblem
from my_insights.models import Rule
from my_insights.workspace import SESSION_KEY, store
from tests.conftest import csv_bytes

pytestmark = pytest.mark.django_db

HTMX = {"HX-Request": "true"}
SALES = (
    "Inv,Amount,Tax,Total,Product,Commission,City,Region,Bill date,Due date",
    "I1,1000,180,1180,X,50,Pune,pune,2026-09-01,2026-10-01",  # all right
    "I2,1000,170,1180,Y,100,Delhi,North,2026-09-01,2026-10-02",  # Total off by 10, due +1 day
    "I3,2000,,2000,Z,40,Mumbai, mumbai ,2026-09-05,",  # Tax blank; due date blank
    "I4,500,90,600,X,30,Agra,Agra,2026-09-10,2026-10-10",  # Total off by 10; commission 25
    "I5,100,18,,Y,10,,,2026-09-10,2026-10-10",  # Total blank; City and Region blank
)
BUILD = reverse("my_insights:rule_check_build")
COMMISSION = '[Amount] * IFS([Product] = "X", 5, [Product] = "Y", 10, 2) / 100'


@pytest.fixture
def loaded(client):
    file = SimpleUploadedFile("Sales.csv", csv_bytes(*SALES), "text/csv")
    client.post(reverse("my_insights:upload"), {"files": [file]}, headers=HTMX)
    return store.get(client.session.get(SESSION_KEY))


def sales(workspace):
    return next(d for d in workspace.datasets.values() if d.name == "Sales")


def build(workspace, **values):
    form = checks.initial_form(checks.CHECKS["calculation"], "Sales") | values
    return checks.build("calculation", form, workspace)


def flagged(workspace, **values) -> dict:
    built = build(workspace, **values)
    draft = rules.RuleDraft("t", built.datasets, sql=built.sql, settings=built.settings)
    draft.columns = built.columns
    preview = rules.preview(workspace, draft)
    assert not preview.problem, (preview.problem, built.sql)
    return {row[0]: row for row in preview.rows}


def test_a_wrong_total_is_flagged_with_the_difference(loaded):
    found = flagged(loaded, check_column="Total", expected="[Amount] + [Tax]")
    assert set(found) == {"2", "4", "5"}  # I3: a blank Tax counts as 0
    message = found["2"][3]
    assert message == "Total is 1,180 but Amount + Tax = 1,170 (off by 10)"
    assert found["2"][2] == 10  # amount at stake: the difference
    assert "Total is 0 but" in found["5"][3]


def test_blanks_not_ticked_skip_the_row(loaded):
    found = flagged(loaded, check_column="Total", expected="[Amount] + [Tax]", blanks=False)
    assert set(found) == {"2", "4"}


def test_allowed_difference_and_percent(loaded):
    # off by 10 on 1,170 (0.85%) and on 590 (1.7%)
    assert set(flagged(loaded, check_column="Total", expected="[Amount] + [Tax]", allowed=10)) == {
        "5"
    }
    both = flagged(
        loaded, check_column="Total", expected="[Amount] + [Tax]", allowed=5, allowed_pct=1
    )
    assert set(both) == {"4", "5"}  # I2 is off by more than 5 but less than 1%


def test_commission_rate_by_product(loaded):
    found = flagged(loaded, check_column="Commission", expected=COMMISSION, allowed=0)
    assert set(found) == {"4"}
    assert "Commission is 30 but" in found["4"][3] and "(off by 5)" in found["4"][3]


def test_text_ignores_capitals_and_end_spaces(loaded):
    found = flagged(loaded, check_column="Region", expected="[City]")
    assert set(found) == {"2"}
    assert found["2"][3] == "Region is “North” but City = “Delhi”"
    assert found["2"][2] in (None, "")  # no money at stake for text


def test_dates_with_days_and_blanks(loaded):
    found = flagged(loaded, check_column="Due date", expected="[Bill date] + 30")
    assert set(found) == {"2", "3"}
    assert (
        found["2"][3] == "Due date is 02 Oct 2026 but Bill date + 30 = 01 Oct 2026 (off by 1 day)"
    )
    assert "Due date is (blank)" in found["3"][3]
    assert set(
        flagged(loaded, check_column="Due date", expected="[Bill date] + 30", allowed_days=1)
    ) == {"3"}


def test_a_saved_field_is_named_in_the_message(loaded):
    assert querying.save_formula(loaded, sales(loaded), "Expected total", "[Amount] + [Tax]") == ""
    by_ref = flagged(loaded, check_column="Total", expected="[Expected total]")
    assert "but Expected total = 1,170" in by_ref["2"][3]
    copied = flagged(loaded, check_column="Total", expected="[Amount]  +  [Tax]")
    assert "but Expected total = 1,170" in copied["2"][3]
    built = build(loaded, check_column="Total", expected="[Expected total]")
    assert built.formulas == {"Expected total": "[Amount] + [Tax]"}
    assert built.name == "Total ≠ Expected total"


@pytest.mark.parametrize(
    ("values", "words"),
    [
        ({"check_column": "Total", "expected": "[Amount] & [Tax]"}, "gives text"),
        (
            {"check_column": "Region", "expected": "[Amount] + 1"},
            "is text, but this formula gives a number",
        ),
        ({"check_column": "Total", "expected": "SUM([Amount])"}, "each row"),
        ({"check_column": "Total", "expected": "[Nope] + 1"}, "Should equal"),
        ({"check_column": "Total", "expected": ""}, "type a formula"),
        ({"check_column": "Total", "expected": 'IF([Product] = "$cash", 1, 2)'}, "setting"),
    ],
)
def test_bad_formulas_are_refused(loaded, values, words):
    with pytest.raises(CheckProblem, match=words):
        build(loaded, **values)


def test_a_long_formula_is_cut_in_the_message(loaded):
    built = build(loaded, check_column="Commission", expected=COMMISSION + " + 0 * [Tax]")
    label = built.name.removeprefix("Commission ≠ ")
    assert label.endswith("…") and len(label) <= 60


def test_save_name_is_checked(loaded):
    with pytest.raises(CheckProblem, match="type a name"):
        build(loaded, check_column="Total", expected="[Amount] + [Tax]", save_field=True)
    with pytest.raises(CheckProblem, match="already has a field"):
        build(
            loaded,
            check_column="Total",
            expected="[Amount] + [Tax]",
            save_field=True,
            save_name="Amount",
        )


# ---------- the form ----------

FORM = {
    "kind": "calculation",
    "page": "check",
    "dataset": "Sales",
    "check_column": "Total",
    "expected": "[Amount] + [Tax]",
    "allowed": "1",
    "blanks": "on",
}


def page_text(response) -> str:
    return html.unescape(response.content.decode())


def test_form_shows_the_formula_box_with_starters_and_saved_fields(client, loaded):
    querying.save_formula(loaded, sales(loaded), "Expected total", "[Amount] + [Tax]")
    page = page_text(client.get(reverse("my_insights:rule_check_form", args=["calculation"])))
    for words in (
        "Should equal",
        "A + B",
        "A × rate %",
        "Rate by type",
        "Use a saved field…",
        "ƒ Expected total",
        "checkFormula()",
        "Treat blanks as 0",
        "Treat blanks as empty",
        "Allowed difference (days)",
        "Also save as a calculated field",
        'x-model="v.check_column"',
        "_kinds",
    ):
        assert words in page, words
    pick = page_text(client.get(reverse("my_insights:rule_check_pick")))
    assert "Wrong calculation" in pick


def test_live_check_says_what_the_formula_gives(client, loaded):
    url = reverse("my_insights:rule_check_formula")
    good = page_text(client.post(url, FORM, headers=HTMX))
    assert "✓" in good and "number" in good and "1,170" in good
    wrong_kind = page_text(client.post(url, FORM | {"check_column": "City"}, headers=HTMX))
    assert "✗" in wrong_kind and "is text, but this formula gives a number" in wrong_kind
    broken = page_text(client.post(url, FORM | {"expected": "[Amount] +"}, headers=HTMX))
    assert "✗" in broken
    assert client.post(url, FORM | {"expected": ""}, headers=HTMX).content == b""


def test_save_rule_also_saves_the_calculated_field(client, loaded):
    form = FORM | {"save_field": "on", "save_name": "Expected total"}
    page = page_text(client.post(BUILD, form, headers=HTMX))
    assert "Total is 1,180 but Amount + Tax = 1,170 (off by 10)" in page
    key = page.split('id="check-draft" name="draft" value="')[1].split('"')[0]
    client.post(
        reverse("my_insights:rule_save", args=[key]),
        {"name": "Total check", "severity": "high", "active": "on", "page": "check"},
        headers=HTMX,
    )
    rule = Rule.objects.get()
    assert rule.check_kind == "calculation" and rule.check_form["expected"] == "[Amount] + [Tax]"
    assert set(rule.required_columns["Sales"]) == {"Total", "Amount", "Tax"}
    assert [(c.name, c.formula) for c in sales(loaded).calculated] == [
        ("Expected total", "[Amount] + [Tax]")
    ]
    assert rule.flags.count() == 3
    # reopened, it shows the form again, still ticked, and builds without a name clash
    again = page_text(client.get(reverse("my_insights:rule_edit", args=[rule.pk])))
    assert "[Amount] + [Tax]" in again and "Use a saved field…" in again
    assert "Total check" in again
    assert not page_text(client.post(BUILD, form | {"rule": rule.pk}, headers=HTMX)).count(
        "already has a field"
    )


def test_a_rule_using_a_saved_field_keeps_running_after_it_is_gone(client, loaded):
    querying.save_formula(loaded, sales(loaded), "Expected total", "[Amount] + [Tax]")
    page = page_text(client.post(BUILD, FORM | {"expected": "[Expected total]"}, headers=HTMX))
    key = page.split('id="check-draft" name="draft" value="')[1].split('"')[0]
    client.post(
        reverse("my_insights:rule_save", args=[key]),
        {"name": "Total check", "severity": "high", "active": "on", "page": "check"},
        headers=HTMX,
    )
    rule = Rule.objects.get()
    assert rule.check_form["calculated"] == {"Expected total": "[Amount] + [Tax]"}
    sales(loaded).calculated = []
    run = rules.run_rule(loaded, rule, "test")
    assert run.status == Rule.OK and run.rows_flagged == 3


# ---------- review fixes ----------


def test_blanks_as_0_leaves_isblank_columns_blank(loaded):
    # row 3: Tax blank, Total 2,000. With Tax → 0 inside ISBLANK, expected would be 2,000 + 0;
    # ISBLANK must still see the blank and pick the 18% branch: 2,360 ≠ 2,000 → flagged.
    formula = "IF(ISBLANK([Tax]), [Amount] * 1.18, [Amount] + [Tax])"
    found = flagged(loaded, check_column="Total", expected=formula)
    assert "3" in found and "= 2,360" in found["3"][3]
    # through a calculated field too
    querying.save_formula(loaded, sales(loaded), "Tax due", "IF(ISBLANK([Tax]), 99, [Tax])")
    by_field = flagged(loaded, check_column="Total", expected="[Amount] + [Tax due]")
    assert "= 2,099" in by_field["3"][3]


def test_a_tiny_difference_is_not_flagged_as_off_by_0(loaded):
    found = flagged(loaded, check_column="Total", expected="[Amount] + [Tax] + 0.004", allowed="")
    assert "1" not in found  # 1,180 vs 1,180.004: rounds to 0
    assert all("(off by 0)" not in row[3] for row in found.values())


def test_live_check_uses_the_blanks_setting(client, loaded):
    url = reverse("my_insights:rule_check_formula")
    ticked = page_text(client.post(url, FORM, headers=HTMX))
    assert "2,000" in ticked  # row 3: blank Tax counts as 0
    unticked = {key: value for key, value in FORM.items() if key != "blanks"}
    assert "2,000" not in page_text(client.post(url, unticked, headers=HTMX))


def test_saved_rule_is_unticked_so_later_edits_dont_clash(client, loaded):
    form = FORM | {"save_field": "on", "save_name": "Expected total"}
    page = page_text(client.post(BUILD, form, headers=HTMX))
    key = page.split('id="check-draft" name="draft" value="')[1].split('"')[0]
    client.post(
        reverse("my_insights:rule_save", args=[key]),
        {"name": "Total check", "severity": "high", "active": "on", "page": "check"},
        headers=HTMX,
    )
    rule = Rule.objects.get()
    assert rule.check_form["save_field"] is False and rule.check_form["save_name"] == ""
    # the field is changed in the popup, then the rule is edited and saved again
    field = sales(loaded).calculated[0]
    field.formula = "[Amount] + [Tax] + 1"
    reopened = dict(rule.check_form) | {"allowed": 2}
    built = checks.build("calculation", reopened, loaded)  # no "already has a field"
    assert built.sql
    sales(loaded).calculated = []
    assert checks.save_calc_field(loaded, "calculation", rule.check_form) == ""
    assert sales(loaded).calculated == []  # removed fields don't come back


def test_starters_use_blanks_a_real_column_cannot_match(client, loaded):
    page = page_text(client.get(reverse("my_insights:rule_check_form", args=["calculation"])))
    assert "fill('[A?] + [B?]')" in page and "[Type?]" in page
    assert r"/\[(A|B|Rate|Type)\?\]/" in page

"""Phase 13b: calculated fields for the whole dataset. The ƒ Calculated fields popup (card and
dataset page), checks that pick calculated fields like columns, and rules that keep their own
copy of each formula they use."""

import html
import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from my_insights import checks, querying, rules
from my_insights.loading import load_file
from my_insights.models import Flag, Rule
from my_insights.workspace import SESSION_KEY, store
from tests.conftest import csv_bytes

pytestmark = pytest.mark.django_db

HTMX = {"HX-Request": "true"}
PAYROLL = (
    "Emp,Basic,DA,Gross pay,Dept",
    "E1,40000,10000,50000,A",
    "E2,30000,5000,35000,B",
    "E3,30000,6000,40000,B",  # Gross pay should be 36,000
)
BUILD = reverse("my_insights:rule_check_build")


@pytest.fixture
def loaded(client):
    file = SimpleUploadedFile("Payroll.csv", csv_bytes(*PAYROLL), "text/csv")
    client.post(reverse("my_insights:upload"), {"files": [file]}, headers=HTMX)
    return store.get(client.session.get(SESSION_KEY))


def payroll(workspace):
    return next(d for d in workspace.datasets.values() if d.name == "Payroll")


def add_field(workspace, name, formula):
    assert querying.save_formula(workspace, payroll(workspace), name, formula) == ""


def fields_url(workspace):
    return reverse("my_insights:dataset_fields", args=[payroll(workspace).dataset_id])


def flagged(workspace, kind, **values) -> dict:
    form = checks.initial_form(checks.CHECKS[kind], "Payroll") | values
    built = checks.build(kind, form, workspace)
    draft = rules.RuleDraft("t", built.datasets, sql=built.sql, settings=built.settings)
    draft.columns = built.columns
    preview = rules.preview(workspace, draft)
    assert not preview.problem, (preview.problem, built.sql)
    return {row[0]: row[3] for row in preview.rows}


def page_text(response) -> str:
    return html.unescape(response.content.decode())


# ---------- the popup ----------


def test_button_shows_on_the_fields_tab_and_the_dataset_page_with_a_count(client, loaded):
    home = page_text(client.get(reverse("my_insights:fields")))
    assert "ƒ Calculated fields" in home and fields_url(loaded) in home
    add_field(loaded, "Gross", "[Basic] + [DA]")
    page = page_text(client.get(reverse("my_insights:dataset", args=[payroll(loaded).dataset_id])))
    assert "ƒ Calculated fields" in page and "> (1)</span>" in page


def test_popup_adds_changes_and_removes_a_field(client, loaded):
    url = fields_url(loaded)
    empty = page_text(client.get(url, headers=HTMX))
    assert "No calculated fields yet" in empty and "fieldsPopup(false" in empty

    saved = page_text(
        client.post(
            url,
            {"action": "save_formula", "formula_name": "Gross", "formula_text": "[Basic] + [DA]"},
            headers=HTMX,
        )
    )
    assert "Saved calculated field “Gross”." in saved and "= [Basic] + [DA]" in saved
    assert 'hx-swap-oob="true"> (1)</span>' in saved  # the button's count is updated
    assert [c.name for c in payroll(loaded).calculated] == ["Gross"]

    bad = page_text(
        client.post(
            url,
            {"action": "save_formula", "formula_name": "Net", "formula_text": "[Basik] - 1"},
            headers=HTMX,
        )
    )
    assert "fieldsPopup(true" in bad and "Did you mean “[Basic]”?" in bad  # stays in the box
    assert len(payroll(loaded).calculated) == 1

    changed = page_text(
        client.post(
            url,
            {
                "action": "save_formula",
                "formula_name": "Gross",
                "formula_original": "Gross",
                "formula_text": "[Basic] + [DA] + 0",
            },
            headers=HTMX,
        )
    )
    assert "= [Basic] + [DA] + 0" in changed

    removed = page_text(client.post(url, {"action": "remove_formula:Gross"}, headers=HTMX))
    assert "Removed calculated field “Gross”." in removed and not payroll(loaded).calculated
    assert 'hx-swap-oob="true"></span>' in removed


def test_query_screen_still_saves_fields_with_the_shared_box(client, loaded):
    page = page_text(
        client.get(reverse("my_insights:query"), {"dataset": payroll(loaded).dataset_id})
    )
    assert 'id="formula-box"' in page and "formulaBox(" in page and "ƒ New calculated field" in page


# ---------- checks use calculated fields ----------


def test_forms_offer_per_row_fields_only(client, loaded):
    add_field(loaded, "Gross", "[Basic] + [DA]")
    add_field(loaded, "DA share", "SUM([DA]) / SUM([Basic])")  # per group: not for checks
    page = page_text(client.get(reverse("my_insights:rule_check_form", args=["outlier"])))
    assert ">ƒ Gross</option>" in page and "DA share" not in page
    custom = page_text(client.get(reverse("my_insights:rule_check_form", args=["custom"])))
    config = json.loads(custom.split('id="check-filter-config"')[1].split(">", 1)[1].split("<")[0])
    assert {"name": "Gross", "kind": "number", "calc": True} in config["columns"]


def test_custom_filter_on_a_calculated_field(loaded):
    add_field(loaded, "Diff", "[Gross pay] - [Basic] - [DA]")
    test = {"column": "Diff", "op": "ne", "a": "0", "b": ""}
    assert set(flagged(loaded, "custom", filters=[test])) == {"3"}


def test_two_columns_compares_a_column_with_a_calculated_field(loaded):
    add_field(loaded, "Gross", "[Basic] + [DA]")
    found = flagged(loaded, "two_columns", column_a="Gross pay", column_b="Gross", test="different")
    assert set(found) == {"3"} and "40000" in found["3"] and "36000" in found["3"]


def test_built_rule_keeps_copies_and_lists_the_real_columns(loaded):
    add_field(loaded, "Base", "[Basic]")
    add_field(loaded, "Gross", "[Base] + [DA]")
    add_field(loaded, "Unused", "[DA] * 2")
    form = checks.initial_form(checks.CHECKS["outlier"], "Payroll") | {"value": "Gross"}
    built = checks.build("outlier", form, loaded)
    assert built.formulas == {"Gross": "[Base] + [DA]", "Base": "[Basic]"}
    assert set(built.columns["Payroll"]) == {"Basic", "DA"}
    assert "\x00" not in built.sql and 'AS "Gross"' in built.sql
    for_query = checks.build("outlier", form, loaded, for_query=True)
    assert "_row_key" in for_query.sql and 'AS "Gross"' in for_query.sql


def test_no_calculated_field_leaves_the_sql_as_before(loaded):
    add_field(loaded, "Gross", "[Basic] + [DA]")
    form = checks.initial_form(checks.CHECKS["outlier"], "Payroll") | {"value": "Basic"}
    built = checks.build("outlier", form, loaded)
    assert built.formulas == {} and "src." not in built.sql


# ---------- rules keep their own copy ----------

DIFF_FORM = {
    "kind": "custom",
    "page": "check",
    "dataset": "Payroll",
    "filter_column": ["Diff"],
    "filter_op": ["ne"],
    "filter_a": ["0"],
    "filter_b": [""],
}


def save_diff_rule(client, workspace) -> Rule:
    add_field(workspace, "Diff", "[Gross pay] - [Basic] - [DA]")
    page = page_text(client.post(BUILD, DIFF_FORM, headers=HTMX))
    key = page.split('id="check-draft" name="draft" value="')[1].split('"')[0]
    client.post(
        reverse("my_insights:rule_save", args=[key]),
        {"name": "Gross pay check", "severity": "high", "active": "on", "page": "check"},
        headers=HTMX,
    )
    return Rule.objects.get()


def test_saved_rule_runs_without_the_field_in_a_new_session(client, loaded):
    rule = save_diff_rule(client, loaded)
    assert rule.check_form["calculated"] == {"Diff": "[Gross pay] - [Basic] - [DA]"}
    assert set(rule.required_columns["Payroll"]) == {"Gross pay", "Basic", "DA"}
    assert Flag.objects.get().row_id == "3"
    _, fresh = store.create()  # a new session: Payroll loaded again, no calculated fields
    load_file(fresh, "Payroll.csv", csv_bytes(*PAYROLL))
    run = rules.run_rule(fresh, rule, "test")
    assert run.status == Rule.OK and run.rows_flagged == 1


def test_reopened_rule_says_when_its_copy_differs(client, loaded):
    rule = save_diff_rule(client, loaded)
    edit_url = reverse("my_insights:rule_edit", args=[rule.pk])
    same = page_text(client.get(edit_url))
    assert "uses its own copy" not in same and '"calc": true' in same

    payroll(loaded).calculated[0].formula = "[Gross pay] - [Basic]"
    changed = page_text(client.get(edit_url))
    assert "This rule uses its own copy of" in changed and "Use the new formula" in changed
    assert "it is now [Gross pay] - [Basic]" in changed.replace("<code>", "").replace("</code>", "")

    payroll(loaded).calculated = []
    gone = page_text(client.get(edit_url))
    assert "no longer has this field" in gone and "Use the new formula" not in gone
    assert '"name": "Diff"' in gone  # still offered from the rule's copy


def test_new_formula_is_used_once_the_copy_is_dropped(client, loaded):
    save_diff_rule(client, loaded)
    payroll(loaded).calculated[0].formula = "[Gross pay] - [Basic]"
    kept = page_text(
        client.post(
            BUILD,
            {**DIFF_FORM, "calculated": json.dumps({"Diff": "[Gross pay] - [Basic] - [DA]"})},
            headers=HTMX,
        )
    )
    assert "Flagged" in kept
    dropped = client.post(BUILD, {**DIFF_FORM, "calculated": "{}"}, headers=HTMX)
    assert dropped.status_code == 200
    draft = list(loaded.rule_drafts.values())[-1]  # the newest
    assert draft.check_form["calculated"] == {"Diff": "[Gross pay] - [Basic]"}


def test_removing_or_changing_a_field_names_the_rules_that_keep_a_copy(client, loaded):
    save_diff_rule(client, loaded)
    popup = page_text(client.get(fields_url(loaded), headers=HTMX))
    assert "These rules keep their own copy and keep working: “Gross pay check”." in popup
    saved = page_text(
        client.post(
            fields_url(loaded),
            {
                "action": "save_formula",
                "formula_name": "Diff",
                "formula_original": "Diff",
                "formula_text": "[Gross pay] - [Basic]",
            },
            headers=HTMX,
        )
    )
    assert "won't change: “Gross pay check”" in saved and "Use the new formula" in saved


def test_bad_copies_in_the_form_are_ignored():
    assert checks.read_copies("not json") == {}
    assert checks.read_copies('["a"]') == {}
    assert checks.read_copies('{"A": "[x]", "": "y", "B": ""}') == {"A": "[x]"}


# ---------- review fixes ----------


def test_a_dollar_in_a_formula_is_refused_with_a_clear_message(loaded):
    add_field(loaded, "Kind", 'IF([Dept] = "$cash", 1, 0)')
    form = checks.initial_form(checks.CHECKS["outlier"], "Payroll") | {"value": "Kind"}
    with pytest.raises(checks.CheckProblem, match=r"has a \$ followed by letters"):
        checks.build("outlier", form, loaded)


def test_too_many_copies_are_refused_not_dropped(loaded, monkeypatch):
    monkeypatch.setattr(checks, "MAX_FORMULA_COPIES", 1)
    add_field(loaded, "Base", "[Basic]")
    add_field(loaded, "Gross", "[Base] + [DA]")
    form = checks.initial_form(checks.CHECKS["outlier"], "Payroll") | {"value": "Gross"}
    with pytest.raises(checks.CheckProblem, match="uses 2 calculated fields"):
        checks.build("outlier", form, loaded)


def test_copies_are_dropped_when_other_data_is_picked(rf):
    data = {"dataset": "Sales", "calculated": '{"Gross": "[Basic] + [DA]"}'}
    moved = checks.read_form(
        checks.CHECKS["custom"], rf.get("/", data | {"calculated_for": "Payroll"}).GET
    )
    stayed = checks.read_form(
        checks.CHECKS["custom"], rf.get("/", data | {"calculated_for": "sales"}).GET
    )
    assert moved["calculated"] == {} and stayed["calculated"] == {"Gross": "[Basic] + [DA]"}


def test_fields_link_opened_as_a_page_goes_to_the_dataset_page(client, loaded):
    response = client.get(fields_url(loaded))
    assert response.status_code == 302
    assert response.url == reverse("my_insights:dataset", args=[payroll(loaded).dataset_id])


def test_only_rules_with_copies_are_named(client, loaded):
    save_diff_rule(client, loaded)
    Rule.objects.create(name="Plain", datasets=["Payroll"], sql="SELECT 1", check_kind="custom")
    assert rules.rules_with_copies("payroll") == {"Diff": ["Gross pay check"]}

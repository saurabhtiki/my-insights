"""Ready-made checks (phase 12a): each form writes SQL that flags the right rows, the screens
(pick a check, build, save, reopen as a form, edit SQL, refine with AI, open as a query)."""

import html

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from my_insights import checks, rules
from my_insights.checks import CheckProblem
from my_insights.models import Flag, Rule
from my_insights.workspace import SESSION_KEY, store
from tests.conftest import csv_bytes, insights_settings

pytestmark = pytest.mark.django_db

HTMX = {"HX-Request": "true"}
UPLOAD = reverse("my_insights:upload")
PAYMENTS = (
    "Voucher,Date,Party,Mode,Amount,GSTIN,Approver",
    "V-001,2026-03-02,Acme,Cash,19800,27AAPCS1234A1Z5,Ravi",
    "V-002,2026-03-02,Beta,Cash,15000,BADGSTIN,Ravi",
    "V-003,2026-03-02,Beta,Cash,15000,,",
    "V-004,2026-03-02,Beta,Cash,15000,27AAPCS1234A1Z5,Ravi",
    "V-006,2026-03-01,Gamma,Bank,50000,27AAPCS1234A1Z5,Ravi",
    "V-007,2026-03-31,Acme,Bank,19800,27aapcs1234a1z5,Ravi",
)
PARTIES = ("Party name,PAN", "Acme,AAPCS1234A", "beta ,AAPCB1234B", "Delta,AAPCD1234D")
SALES = (
    "Invoice no,Date,Item,Price,Customer",
    "INV-1,2026-01-10,A,100,Acme",
    "INV-2,2026-02-10,A,100,Acme",
    "INV-3,2026-03-10,A,100,Beta",
    "INV-4,2026-04-10,A,80,Beta",
    "INV-5,2026-04-12,A,95,Acme",
)
PRICES = ("Item code,List price", "A,100")


def upload(client, name, lines):
    file = SimpleUploadedFile(name, csv_bytes(*lines), "text/csv")
    return client.post(UPLOAD, {"files": [file]}, headers=HTMX)


@pytest.fixture
def loaded(client):
    for name, lines in (
        ("Payments.csv", PAYMENTS),
        ("Parties.csv", PARTIES),
        ("Sales.csv", SALES),
        ("Prices.csv", PRICES),
    ):
        upload(client, name, lines)
    return store.get(client.session.get(SESSION_KEY))


def form_for(kind: str, dataset: str = "Payments", **values) -> dict:
    form = checks.initial_form(checks.CHECKS[kind], dataset)
    form.update(values)
    return form


def flagged(workspace, kind, dataset="Payments", **values) -> dict:
    """{row_id: message} of what the check flags on the loaded data."""
    built = checks.build(kind, form_for(kind, dataset, **values), workspace)
    draft = rules.RuleDraft("t", built.datasets, sql=built.sql, settings=built.settings)
    draft.columns = built.columns
    preview = rules.preview(workspace, draft)
    assert not preview.problem, (preview.problem, built.sql)
    if preview.rows and rules.flags_single_rows(built.sql):  # the row's own columns are shown
        assert len(preview.shown_columns) > len(preview.columns), built.sql
    return {row[0]: row[3] for row in preview.rows}


# ---------- each check ----------


def test_custom_filter_flags_rows_that_pass_the_tests(loaded):
    over = {"column": "Amount", "op": "gt", "a": "19,000", "b": ""}
    found = flagged(loaded, "custom", filters=[over])
    assert set(found) == {"1", "5", "6"}  # row numbers: no key is set
    assert "Amount > 19,000" in found["1"]
    cash = {"column": "Mode", "op": "in", "a": "Cash", "b": ""}
    assert set(flagged(loaded, "custom", filters=[over, cash])) == {"1"}
    assert set(flagged(loaded, "custom", filters=[over, cash], filter_any=True)) == {
        "1",
        "2",
        "3",
        "4",
        "5",
        "6",
    }
    built = checks.build("custom", form_for("custom", filters=[over]), loaded)
    assert built.explanation == "Flags each row where Amount > 19,000."


def test_custom_filter_needs_a_test(loaded):
    with pytest.raises(CheckProblem, match="Flag rows where: add a test"):
        checks.build("custom", form_for("custom"), loaded)


def test_wrong_format_check(loaded):
    found = flagged(loaded, "row", format_column="GSTIN", format="gstin")
    assert set(found) == {"2"} and "BADGSTIN" in found["2"]  # blank and lower case are fine
    found = flagged(loaded, "row", format_column="GSTIN", format="gstin", blank_ok=False)
    assert set(found) == {"2", "3"}
    found = flagged(loaded, "row", format_column="Voucher", format="custom", pattern="^V-00[1-4]$")
    assert set(found) == {"5", "6"}
    bank = [{"column": "Mode", "op": "in", "a": "Bank", "b": ""}]  # "Only rows where" narrows it
    found = flagged(
        loaded, "row", format_column="Voucher", format="custom", pattern="^V-00[1-4]$", filters=bank
    )
    assert set(found) == {"5", "6"}
    built = checks.build(
        "row", form_for("row", format_column="GSTIN", format="gstin", filters=bank), loaded
    )
    assert (
        built.explanation
        == "Flags each row where GSTIN is not a valid GSTIN. Only rows where Mode is one of Bank."
    )
    assert checks.CHECKS["row"].title == "Wrong format"
    assert checks.CHECKS["row"].filter_label == "Only rows where"


def test_wrong_format_needs_a_column_and_a_format(loaded):
    with pytest.raises(CheckProblem, match="Check the format of"):
        checks.build("row", form_for("row"), loaded)
    with pytest.raises(CheckProblem, match="Format: pick the format"):
        checks.build("row", form_for("row", format_column="GSTIN", format=""), loaded)
    with pytest.raises(CheckProblem, match="not a valid pattern"):
        checks.build(
            "row", form_for("row", format_column="GSTIN", format="custom", pattern="("), loaded
        )


def test_custom_filter_is_the_first_card():
    _, first_checks = checks.grouped_checks()[0]
    assert [check.kind for check in first_checks][:3] == ["custom", "calculation", "row"]


def test_old_row_rules_without_a_format_become_custom_filters():
    from importlib import import_module

    from django.apps import apps

    migration = import_module("my_insights.migrations.0006_custom_filter_check")
    tests_only = Rule.objects.create(
        name="Big", sql="SELECT 1", check_kind="row", check_form={"format": ""}
    )
    with_format = Rule.objects.create(
        name="GSTIN", sql="SELECT 1", check_kind="row", check_form={"format": "gstin"}
    )
    migration.split_row_checks(apps, None)
    tests_only.refresh_from_db()
    with_format.refresh_from_db()
    assert (tests_only.check_kind, with_format.check_kind) == ("custom", "row")


def test_compare_with_history_and_with_other_data(loaded):
    found = flagged(
        loaded, "compare", "Sales", value="Price", per="Item", date="Date", pct="15", months="3"
    )
    assert set(found) == {"4"} and "Price 80 vs average 100 (-20" in found["4"]
    found = flagged(loaded, "compare", "Sales", value="Price", date="Date", stat="last")
    assert set(found) == {"4"}  # 80 after 100; 95 after 80 is above
    found = flagged(
        loaded,
        "compare",
        "Sales",
        value="Price",
        mode="other",
        other="Prices",
        match=[["Item", "Item code"]],
        other_value="List price",
        direction="either",
        by_amount="1",
    )
    assert set(found) == {"4", "5"}


def test_duplicate_exact_and_close(loaded):
    found = flagged(loaded, "duplicate", same=["Party", "Amount", "Date"])
    assert set(found) == {"2", "3", "4"} and "repeat in 3 rows" in found["2"]
    found = flagged(loaded, "duplicate", same=["Amount"], near_date="Date", within_days="3")
    assert set(found) == {"2", "3", "4"}  # the two 19,800s are 29 days apart
    found = flagged(loaded, "duplicate", same=["Amount"], near_date="Date", within_days="30")
    assert set(found) == {"1", "2", "3", "4", "6"}


def test_sequence_gap(loaded):
    found = flagged(loaded, "gap", number="Voucher")
    assert found == {"V-005": "Missing between V-004 and V-006"}


def test_missing_match_both_ways(loaded):
    found = flagged(loaded, "missing_match", other="Parties", match=[["Party", "Party name"]])
    assert set(found) == {"5"} and "Gamma" in found["5"]  # "beta " matches Beta loosely
    found = flagged(
        loaded,
        "missing_match",
        other="Parties",
        match=[["Party", "Party name"]],
        loose=False,
        both_ways=True,
    )
    assert set(found) == {"2", "3", "4", "5", "Parties: 2", "Parties: 3"}


def test_limit_just_below_and_splitting(loaded):
    cash = [{"column": "Mode", "op": "in", "a": "Cash", "b": ""}]
    found = flagged(loaded, "limit", value="Amount", limit="20,000", filters=cash)
    assert set(found) == {"1"} and "just below the limit 20,000" in found["1"]
    found = flagged(
        loaded,
        "limit",
        value="Amount",
        limit="20000",
        filters=cash,
        split_by="Party",
        split_date="Date",
    )
    assert set(found) == {"1", "2", "3", "4"}
    assert "3 amounts to Beta in the same day add up to 45,000" in found["2"]
    found = flagged(loaded, "limit", value="Amount", limit="20000", test="above")
    assert set(found) == {"5"}


def test_missing_value(loaded):
    found = flagged(loaded, "missing", columns=["GSTIN", "Approver"])
    assert found == {"3": "Blank: GSTIN, Approver"}


def test_date_checks(loaded):
    assert set(flagged(loaded, "date", date="Date")) == {"5"}  # 1 Mar 2026 is a Sunday
    found = flagged(loaded, "date", date="Date", test="period_end", days="2")
    assert set(found) == {"6"}
    found = flagged(
        loaded, "date", date="Date", test="outside", start="2026-03-02", end="2026-03-30"
    )
    assert set(found) == {"5", "6"}
    with pytest.raises(CheckProblem, match="type a date"):
        checks.build("date", form_for("date", date="Date", test="outside", start="soon"), loaded)


def test_wrong_kind_of_column_is_refused(loaded):
    with pytest.raises(CheckProblem, match="not a number column"):
        checks.build("limit", form_for("limit", value="Party", limit="5"), loaded)


def test_odd_column_names_are_quoted(client):
    upload(client, "Odd.csv", ('Bill "no",Amt $x', "B1,5", "B1,6"))
    workspace = store.get(client.session.get(SESSION_KEY))
    found = flagged(workspace, "duplicate", "Odd", same=['Bill "no"'])
    assert set(found) == {"1", "2"}


# ---------- the screens ----------

BUILD = reverse("my_insights:rule_check_build")
LIMIT_FORM = {
    "kind": "limit",
    "page": "check",
    "dataset": "Payments",
    "value": "Amount",
    "limit": "20,000",
    "test": "below",
    "within_pct": "5",
    "group": "Party",
    "filter_column": ["Mode"],
    "filter_op": ["in"],
    "filter_a": ["Cash"],
    "filter_b": [""],
}


def build_page(client, **changes):
    data = {**LIMIT_FORM, **changes}
    return html.unescape(client.post(BUILD, data, headers=HTMX).content.decode())


def draft_key(page: str) -> str:
    return page.split('id="check-draft" name="draft" value="')[1].split('"')[0]


def save(client, page, name="Cash just below limit"):
    url = reverse("my_insights:rule_save", args=[draft_key(page)])
    return client.post(
        url, {"name": name, "severity": "high", "active": "on", "page": "check"}, headers=HTMX
    )


def test_picker_and_every_form_open_without_ai(client, loaded):
    with insights_settings(ALLOW_AI=False):
        page = client.get(reverse("my_insights:rule_check_pick")).content.decode()
        assert all(check.title in page for check in checks.CHECKS.values())
        for kind in checks.CHECKS:
            response = client.get(reverse("my_insights:rule_check_form", args=[kind]))
            assert response.status_code == 200, kind
            assert "Show what it flags" in response.content.decode()


def test_every_check_sits_in_exactly_one_group(client, loaded):
    kinds = [kind for group in checks.CHECK_GROUPS for kind in group.kinds]
    assert sorted(kinds) == sorted(checks.CHECKS)  # none left out, none twice
    page = client.get(reverse("my_insights:rule_check_pick")).content.decode()
    assert "Search checks" in page and 'role="tablist"' in page
    for group in checks.CHECK_GROUPS:  # one tab per group, each opening its own panel
        assert f'id="tab-{group.key}" aria-controls="checks-{group.key}"' in page
        panel = page.split(f'id="checks-{group.key}"')[1].split("</section>")[0]
        assert all(checks.CHECKS[kind].title in panel for kind in group.kinds)


def test_changing_the_dataset_offers_its_columns(client, loaded):
    url = reverse("my_insights:rule_check_form", args=["missing"])
    page = client.get(url, {"refresh": "1", "dataset": "Sales", "kind": "missing"}).content
    page = page.decode()
    assert 'value="Customer"' in page and 'value="GSTIN"' not in page


def test_build_save_run_and_reopen_as_the_form(client, loaded):
    page = build_page(client)
    assert "Flagged" in page and "just below the limit 20,000" in page
    assert "Change it" not in page  # no AI refine box when AI isn't set up
    response = save(client, page)
    assert response.status_code == 204
    rule = Rule.objects.get()
    assert rule.check_kind == "limit" and rule.check_form["limit"] == "20,000"
    assert rule.settings == {"f1_1": "Cash", "limit": 20000, "within_pct": 5}
    assert Flag.objects.get().row_id == "1" and Flag.objects.get().group_value == "Acme"
    home = client.get(reverse("my_insights:exceptions")).content.decode()
    assert ">Form<" in home
    edit = html.unescape(
        client.get(reverse("my_insights:rule_edit", args=[rule.pk])).content.decode()
    )
    assert "Show what it flags" in edit and 'value="20,000"' in edit
    assert f'name="rule" value="{rule.pk}"' in edit
    # change a number: Save makes version 2 of the same rule
    page = build_page(client, limit="16,000", rule=str(rule.pk), draft=draft_key(edit))
    save(client, page, name=rule.name)
    rule.refresh_from_db()
    assert rule.version == 2 and rule.settings["limit"] == 16000
    assert Rule.objects.count() == 1


CUSTOM_FORM = {
    "kind": "custom",
    "page": "check",
    "dataset": "Payments",
    "filter_column": ["Amount"],
    "filter_op": ["gt"],
    "filter_a": ["19,000"],
    "filter_b": [""],
}


def test_custom_filter_saves_and_reopens_as_its_form(client, loaded):
    page = html.unescape(client.post(BUILD, CUSTOM_FORM, headers=HTMX).content.decode())
    assert "Flags each row where Amount > 19,000." in page
    save(client, page, name="Big payments")
    rule = Rule.objects.get()
    assert rule.check_kind == "custom" and Flag.objects.count() == 3
    edit = html.unescape(
        client.get(reverse("my_insights:rule_edit", args=[rule.pk])).content.decode()
    )
    assert "Flag rows where" in edit and "Show what it flags" in edit
    assert (
        '"column": "Amount"' in edit and "(optional)" not in edit.split("Flag rows where")[1][:300]
    )


def test_an_old_row_check_page_with_only_tests_builds_a_custom_filter(client, loaded):
    old_page = {**CUSTOM_FORM, "kind": "row", "format": "", "format_column": ""}
    page = html.unescape(client.post(BUILD, old_page, headers=HTMX).content.decode())
    assert "Format:" not in page
    save(client, page, name="Big payments")
    assert Rule.objects.get().check_kind == "custom"


def test_leaving_the_form_names_the_check_by_its_title(loaded):
    built = checks.build("row", form_for("row", format_column="GSTIN", format="gstin"), loaded)
    draft = rules.RuleDraft("t", built.datasets, sql=built.sql, settings=built.settings)
    rules.from_check(draft, "row", form_for("row"), built)
    rules.leave_form(draft)
    assert draft.history[0][0].startswith("A rule made from the “Wrong format” form")


def test_a_form_problem_is_shown(client, loaded):
    page = build_page(client, limit="")
    assert "Limit: pick a company limit or type the limit." in page and not Rule.objects.exists()


def test_editing_the_sql_makes_it_an_sql_rule(client, loaded):
    page = build_page(client)
    key = draft_key(page)
    draft = loaded.rule_drafts[key]
    sql = draft.sql.replace("__v < $limit", "__v < $limit + 1")
    url = reverse("my_insights:rule_sql", args=[key])
    page = html.unescape(
        client.post(url, {"sql": sql, "page": "check"}, headers=HTMX).content.decode()
    )
    assert "This rule is now plain SQL" in page and not draft.check_kind
    bad = client.post(url, {"sql": sql.replace("$limit", "$nope")}, headers=HTMX)
    assert "no setting called nope" in html.unescape(bad.content.decode())
    save(client, page)
    assert Rule.objects.get().check_kind == ""


def test_refining_with_ai_makes_it_an_sql_rule(client, loaded, monkeypatch):
    from my_insights import ai_assist

    seen = {}

    def fake_ask(settings, messages):
        seen["messages"] = messages
        return '{"sql": "SELECT _row_key AS row_id, \'\' AS group_value, Amount AS amount, \'x\' AS message, \'\' AS details FROM Payments WHERE Amount > $limit", "settings": {"limit": 40000}, "explanation": "Big ones"}'

    monkeypatch.setattr(ai_assist, "ask", fake_ask)
    loaded.ai_settings = ai_assist.AiSettings("https://api.example.com/v1", "k", "m")
    page = build_page(client)
    assert "Refining with the AI turns this into a plain SQL rule" in page
    key = draft_key(page)
    client.post(
        reverse("my_insights:rule_ask"),
        {"draft": key, "text": "only above 40,000", "page": "check"},
        headers=HTMX,
    )
    draft = loaded.rule_drafts[key]
    assert not draft.check_kind and draft.settings == {"limit": 40000}
    assert "made from the “Limit” form" in seen["messages"][1]["content"]


def test_open_as_an_sql_query(client, loaded):
    page = build_page(client)
    url = reverse("my_insights:rule_open_query", args=[draft_key(page)])
    response = client.post(url, headers=HTMX)
    target = response.headers["HX-Redirect"]
    assert target.startswith(reverse("my_insights:query_sql"))
    shown = html.unescape(client.get(target).content.decode())
    sql = shown.split('id="sql-box"')[1].split(">", 1)[1].split("</textarea>")[0]
    assert "just below the limit 20,000" in shown and "$" not in sql and "'Cash'" in sql


def test_missing_column_needs_attention_on_the_next_run(client, loaded):
    page = build_page(client)
    save(client, page)
    rule = Rule.objects.get()
    _, other = store.create()
    from my_insights.loading import load_file

    load_file(other, "Payments.csv", csv_bytes("Voucher,Mode,Party", "V-1,Cash,Acme"))
    run = rules.run_rule(other, rule, "test")
    assert run.status == Rule.NEEDS_ATTENTION and "Amount" in run.message


# ---------- review fixes ----------


@pytest.mark.parametrize("reply", ["boom", '{"question": "Which amount column?"}'])
def test_a_failed_or_questioning_ai_keeps_the_form(client, loaded, monkeypatch, reply):
    from my_insights import ai_assist

    def fake_ask(settings, messages):
        if reply == "boom":
            raise ai_assist.AiError("The AI service did not answer.")
        return reply

    monkeypatch.setattr(ai_assist, "ask", fake_ask)
    loaded.ai_settings = ai_assist.AiSettings("https://api.example.com/v1", "k", "m")
    key = draft_key(build_page(client))
    page = client.post(
        reverse("my_insights:rule_ask"),
        {"draft": key, "text": "only big ones", "page": "check"},
        headers=HTMX,
    ).content.decode()
    draft = loaded.rule_drafts[key]
    assert draft.check_kind == "limit" and draft.check_form["limit"] == "20,000"
    assert "now plain SQL" not in page


def test_a_column_name_with_a_dollar_word_is_refused(client):
    upload(client, "Fx.csv", ("Bill,Amount $USD", "B1,5"))
    workspace = store.get(client.session.get(SESSION_KEY))
    form = form_for("limit", "Fx", value="Amount $USD", limit="10")
    with pytest.raises(CheckProblem, match=r"has a \$ followed by letters"):
        checks.build("limit", form, workspace)


def test_a_rule_whose_data_is_not_loaded_is_not_moved(client, loaded):
    save(client, build_page(client))
    rule = Rule.objects.get()
    loaded.remove_dataset(
        next(d.dataset_id for d in loaded.datasets.values() if d.name == "Payments")
    )
    edit = html.unescape(
        client.get(reverse("my_insights:rule_edit", args=[rule.pk])).content.decode()
    )
    assert "Load “Payments” first" in edit
    page = build_page(client, dataset="Sales", value="Price", rule=str(rule.pk))
    assert "Load “Payments” first" in page
    rule.refresh_from_db()
    assert rule.datasets == ["Payments"] and rule.version == 1


def test_no_question_mark_percent_when_the_usual_value_is_zero(client):
    upload(client, "Z.csv", ("Item,Date,Price", "A,2026-01-10,0", "A,2026-02-10,5"))
    workspace = store.get(client.session.get(SESSION_KEY))
    found = flagged(
        workspace, "compare", "Z", value="Price", date="Date", per="Item", direction="above"
    )
    assert found == {"2": "Price 5 vs average 0"}


def test_filter_lines_on_columns_of_other_data_are_dropped(client, loaded):
    url = reverse("my_insights:rule_check_form", args=["missing"])
    page = client.get(
        url,
        {
            "refresh": "1",
            "kind": "missing",
            "dataset": "Sales",
            "filter_column": "Mode",
            "filter_op": "in",
            "filter_a": "Cash",
            "filter_b": "",
        },
    ).content.decode()
    config = page.split('id="check-filter-config"')[1].split("</script>")[0]
    assert '"rows": []' in config


def test_values_with_a_comma_go_in_quotes(loaded):
    assert checks.typed_values('Pune, "Mumbai, West" ,') == ["Pune", "Mumbai, West"]
    with pytest.raises(CheckProblem, match="separated by commas"):
        checks.build(
            "missing",
            form_for(
                "missing",
                columns=["GSTIN"],
                filters=[{"column": "Mode", "op": "in", "a": " ", "b": ""}],
            ),
            loaded,
        )

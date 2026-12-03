"""Phase 12b: company lists (holidays, limits, keywords) and the checks Round amount, Ratio,
Ageing, Keyword, Top N / share, Outlier and Trend, plus holidays in the Date check and a
company limit in the Limit check."""

import html

import pytest
from django.urls import reverse

from my_insights import checks, company_lists, rules
from my_insights.checks import CheckProblem
from my_insights.models import AuditEntry, CompanyList, Rule
from my_insights.workspace import SESSION_KEY, store
from tests.test_checks import (
    BUILD,
    HTMX,
    PARTIES,
    PAYMENTS,
    PRICES,
    SALES,
    draft_key,
    flagged,
    form_for,
    save,
    upload,
)

pytestmark = pytest.mark.django_db

BILLS = (
    "Bill,Date,Vendor,Amount,Discount,Narration,Paid",
    "B1,2026-01-05,Acme,1000,50,Cash adjustment,2026-01-10",
    "B2,2026-02-05,Acme,1000,300,Regular purchase,",
    "B3,2026-03-05,Beta,2000,0,Cashew sample,",
    "B4,2026-04-05,Beta,0,10,Write off balance,",
    "B5,2026-05-20,Acme,1000,20,,",
)
RATES = ("Item,Rate", *["A,100"] * 6, "A,140", "B,500", "B,510", "B,490", "B,9999")
MONTHLY = (
    "Date,Item,Sales,Cost",
    "2025-01-15,A,100,60",
    "2025-02-15,A,120,70",
    "2026-01-15,A,90,60",
    "2026-02-10,A,80,60",
    "2026-03-10,A,70,60",
    "2026-03-12,B,50,10",
)
BUDGET = ("Item,Month,Budget", "A,2026-03-01,100", "B,2026-03-01,40")


@pytest.fixture
def loaded(client):
    for name, lines in (
        ("Payments.csv", PAYMENTS),
        ("Parties.csv", PARTIES),
        ("Sales.csv", SALES),
        ("Prices.csv", PRICES),
        ("Bills.csv", BILLS),
        ("Rates.csv", RATES),
        ("Monthly.csv", MONTHLY),
        ("Budget.csv", BUDGET),
    ):
        upload(client, name, lines)
    return store.get(client.session.get(SESSION_KEY))


def make_list(name, kind, text):
    return company_lists.save(CompanyList(), name, kind, text, "tester")


# ---------- company lists ----------


def test_lists_are_read_one_item_per_line():
    items, problems = company_lists.parse(
        "holidays", "2026-08-15, Independence Day\n02/10/2026\tGandhi"
    )
    assert not problems and items[1][1] == "Gandhi" and str(items[1][0]) == "2026-10-02"
    items, problems = company_lists.parse("limits", "Cash limit, 20,000\nOops")
    assert items == [("Cash limit", 20000.0)] and "Line 2" in problems[0]
    _, problems = company_lists.parse("limits", "Cash, 1\ncash, 2")
    assert "twice" in problems[0]
    with pytest.raises(company_lists.ListProblem, match="not a date"):
        make_list("Holidays", "holidays", "soon, Diwali")
    with pytest.raises(company_lists.ListProblem, match="Name"):
        make_list("Bad $name", "keywords", "x")


def test_the_lists_page_makes_changes_and_deletes(client):
    page = client.get(reverse("my_insights:company_lists"))
    assert page.status_code == 200 and "New list" in page.content.decode()
    save_url = reverse("my_insights:company_list_save")
    response = client.post(save_url, {"name": "Limits", "kind": "limits", "text": "Cash, x"})
    assert response.status_code == 422 and "Line 1" in response.content.decode()
    response = client.post(save_url, {"name": "Limits", "kind": "limits", "text": "Cash, 20000"})
    assert response.status_code == 302
    limits = CompanyList.objects.get()
    assert "Saved" in client.get(reverse("my_insights:company_lists")).content.decode()
    client.post(save_url, {"id": limits.pk, "name": "Limits", "text": "Cash, 15000"})
    limits.refresh_from_db()
    assert limits.text == "Cash, 15000" and AuditEntry.objects.filter(action="changed").exists()
    client.post(reverse("my_insights:company_list_delete", args=[limits.pk]))
    assert not CompanyList.objects.exists()
    exceptions = client.get(reverse("my_insights:exceptions")).content.decode()
    assert "Company lists" in exceptions


def test_a_list_a_rule_uses_cannot_be_deleted_renamed_or_lose_its_limit(client, loaded):
    limits = make_list("Limits", "limits", "Cash limit, 20000\nBank limit, 1")
    data = {
        "kind": "limit",
        "page": "check",
        "dataset": "Payments",
        "value": "Amount",
        "limit_from": "Limits\tCash limit",
        "test": "above",
    }
    page = html.unescape(client.post(BUILD, data, headers=HTMX).content.decode())
    assert "above the limit 20,000" in page
    save(client, page, name="Above cash limit")
    assert [rule.name for rule in company_lists.used_by(limits)] == ["Above cash limit"]
    with pytest.raises(company_lists.ListProblem, match="used by"):
        company_lists.delete(limits)
    with pytest.raises(company_lists.ListProblem, match="renamed"):
        company_lists.save(limits, "Limits 2", "limits", limits.text, "tester")
    with pytest.raises(company_lists.ListProblem, match="Cash limit"):
        company_lists.save(limits, "Limits", "limits", "Bank limit, 1", "tester")
    company_lists.save(limits, "Limits", "limits", "Cash limit, 20000", "tester")  # Bank: unused
    response = client.post(reverse("my_insights:company_list_delete", args=[limits.pk]))
    assert response.status_code == 422 and CompanyList.objects.exists()


# ---------- holidays and company limits in the 12a checks ----------


def test_holidays_in_the_date_check(loaded):
    make_list("Holidays", "holidays", "02/03/2026, Holi")
    found = flagged(loaded, "date", date="Date", test="holiday", holidays="Holidays")
    assert set(found) == {"1", "2", "3", "4"} and "is a holiday (Holi)" in found["1"]
    found = flagged(loaded, "date", date="Date", holidays="Holidays")  # weekend or holiday
    assert set(found) == {"1", "2", "3", "4", "5"} and "Sunday" in found["5"]
    with pytest.raises(CheckProblem, match="Holidays list"):
        checks.build("date", form_for("date", date="Date", test="holiday"), loaded)


def test_a_company_limit_is_read_on_every_run(loaded):
    limits = make_list("Limits", "limits", "Cash limit, 20000")
    built = checks.build(
        "limit",
        form_for("limit", value="Amount", limit_from="Limits\tCash limit", test="above"),
        loaded,
    )
    assert "List: Limits" in built.sql and "limit" not in built.settings
    draft = rules.RuleDraft("t", built.datasets, sql=built.sql, settings=built.settings)
    assert {row[0] for row in rules.preview(loaded, draft).rows} == {"5"}
    company_lists.save(limits, "Limits", "limits", "Cash limit, 19000", "tester")
    assert {row[0] for row in rules.preview(loaded, draft).rows} == {"1", "5", "6"}
    limits.text = "Other, 1"  # gone behind the form's back (e.g. an SQL rule): a clear failure
    limits.save()
    assert "no longer in the list" in rules.preview(loaded, draft).problem
    for_query = checks.build(
        "limit",
        form_for("limit", value="Amount", limit_from="Limits\tOther", test="above"),
        loaded,
        for_query=True,
    )
    assert "List:" not in for_query.sql and " > 1" in for_query.sql


def test_compare_with_the_most_common_value(loaded):
    found = flagged(loaded, "compare", "Sales", value="Price", date="Date", stat="mode", months="6")
    assert set(found) == {"4", "5"} and "most common value 100" in found["4"]


# ---------- the new checks ----------


def test_round_amount(loaded):
    assert set(flagged(loaded, "round", value="Amount", multiple="10,000")) == {"5"}
    found = flagged(loaded, "round", value="Amount", multiple="1000", at_least="20000")
    assert set(found) == {"5"} and "is a multiple of 1,000" in found["5"]
    assert set(flagged(loaded, "round", value="Amount", multiple="1000")) == {"2", "3", "4", "5"}


def test_ratio_per_row_and_per_group(loaded):
    found = flagged(loaded, "ratio", "Bills", top="Discount", bottom="Amount", high="10")
    assert set(found) == {"2"} and "Discount ÷ Amount = 30%" in found["2"]  # B4: Amount 0
    found = flagged(
        loaded, "ratio", "Bills", top="Discount", bottom="Amount", per="Vendor", high="10"
    )
    assert set(found) == {"Acme"}
    found = flagged(
        loaded,
        "ratio",
        "Bills",
        top="Discount",
        bottom="Amount",
        test="outside",
        low="1",
        high="20",
    )
    assert set(found) == {"2", "3"}
    with pytest.raises(CheckProblem, match="Above"):
        checks.build("ratio", form_for("ratio", "Bills", top="Discount", bottom="Amount"), loaded)


def test_ageing(loaded):
    found = flagged(loaded, "ageing", "Bills", date="Date", days="90")
    assert set(found) == {"1", "2"} and "135 days old (as on 20 May 2026)" in found["1"]
    unpaid = [{"column": "Paid", "op": "blank", "a": "", "b": ""}]
    assert set(flagged(loaded, "ageing", "Bills", date="Date", days="90", filters=unpaid)) == {"2"}
    found = flagged(loaded, "ageing", "Bills", date="Date", days="30", as_on="2026-03-10")
    assert set(found) == {"1", "2"}


def test_keyword(loaded):
    found = flagged(loaded, "keyword", "Bills", columns=["Narration"], words="cash, write off")
    assert set(found) == {"1", "4"} and "Found: cash in Narration" in found["1"]
    found = flagged(
        loaded, "keyword", "Bills", columns=["Narration"], words="cash, write off", part=True
    )
    assert set(found) == {"1", "3", "4"}
    make_list("Watch words", "keywords", "Sample")
    found = flagged(loaded, "keyword", "Bills", columns=["Narration"], words_list="Watch words")
    assert set(found) == {"3"}
    with pytest.raises(CheckProblem, match="Keywords list or type"):
        checks.build("keyword", form_for("keyword", "Bills", columns=["Narration"]), loaded)


def test_top_n_and_share(loaded):
    found = flagged(loaded, "top", by="Party", measure_a="Amount", share="35")
    assert set(found) == {"Gamma"}
    assert "Gamma: 37.10% of the total (50,000 of 134,600)" in found["Gamma"]
    assert set(flagged(loaded, "top", by="Party", measure_a="Amount", mode="top", n="2")) == {
        "Gamma",
        "Beta",
    }
    found = flagged(loaded, "top", by="Party", measure_a="Amount", mode="top", n="2", together="80")
    assert found == {}
    assert set(flagged(loaded, "top", by="Party", measure="count", share="40")) == {"Beta"}


def test_outlier(loaded):
    found = flagged(loaded, "outlier", "Rates", value="Rate", per="Item")
    assert set(found) == {"7"} and "for A (median 100)" in found["7"]  # B has only 4 rows
    assert flagged(loaded, "outlier", "Rates", value="Rate", per="Item", direction="below") == {}


def test_trend_against_the_period_before_last_year_and_runs(loaded):
    base = {"by": "Item", "date": "Date", "measure_a": "Sales"}
    found = flagged(loaded, "trend", "Monthly", **base, pct="20")
    assert set(found) == {"A · Mar 2025"} and "(-100%)" in found["A · Mar 2025"]  # no rows = 0
    found = flagged(loaded, "trend", "Monthly", **base, compare="last_year", pct="10")
    assert set(found) == {"A · Feb 2026"}
    found = flagged(loaded, "trend", "Monthly", **base, compare="runs", runs="2")
    assert set(found) == {"A · Mar 2026"} and "90 → 80 → 70" in found["A · Mar 2026"]
    found = flagged(
        loaded,
        "trend",
        "Monthly",
        **base,
        measure="margin",
        measure_b="Cost",
        compare="runs",
        runs="2",
    )
    assert set(found) == {"A · Mar 2026"}
    with pytest.raises(CheckProblem, match="Periods in a row"):
        checks.build(
            "trend", form_for("trend", "Monthly", **base, compare="runs", runs="1"), loaded
        )


def test_trend_against_a_budget(loaded):
    base = {
        "by": "Item",
        "date": "Date",
        "measure_a": "Sales",
        "compare": "budget",
        "other": "Budget",
        "budget_group": "Item",
        "budget_date": "Month",
        "budget_value": "Budget",
    }
    found = flagged(loaded, "trend", "Monthly", **base, pct="20")
    assert set(found) == {"A · Mar 2026"} and "70 vs budget 100 (-30%)" in found["A · Mar 2026"]
    found = flagged(loaded, "trend", "Monthly", **base, direction="above", pct="20")
    assert set(found) == {"B · Mar 2026"}
    with pytest.raises(CheckProblem, match="group column"):
        checks.build("trend", form_for("trend", "Monthly", **{**base, "budget_group": ""}), loaded)


def test_every_new_form_saves_and_reopens(client, loaded):
    make_list("Watch words", "keywords", "sample")
    data = {
        "kind": "keyword",
        "page": "check",
        "dataset": "Bills",
        "columns": ["Narration"],
        "words_list": "Watch words",
    }
    page = html.unescape(client.post(BUILD, data, headers=HTMX).content.decode())
    assert "Flagged" in page and "Found: sample" in page
    save(client, page, name="Watch words")
    rule = Rule.objects.get()
    assert rule.check_kind == "keyword"
    edit = client.get(reverse("my_insights:rule_edit", args=[rule.pk])).content.decode()
    assert 'value="Watch words" selected' in edit and draft_key(edit)
    for kind in ("round", "ratio", "ageing", "keyword", "top", "outlier", "trend"):
        response = client.get(reverse("my_insights:rule_check_form", args=[kind]))
        assert response.status_code == 200, kind


# ---------- review fixes ----------


def test_a_limit_that_is_not_a_number_is_refused():
    _, problems = company_lists.parse("limits", "Cash, nan\nBank, inf")
    assert len(problems) == 2 and "not an amount" in problems[0]


def test_trend_with_a_wrong_far_off_date_stops_with_a_message(client, loaded):
    upload(client, "Odd.csv", ("Date,Sales", "1900-01-15,5", "2026-01-15,5"))
    built = checks.build("trend", form_for("trend", "Odd", date="Date", measure_a="Sales"), loaded)
    draft = rules.RuleDraft("t", built.datasets, sql=built.sql, settings=built.settings)
    assert "span more than 20 years" in rules.preview(loaded, draft).problem


def test_review_fixes_for_keywords_and_round_amounts(client, loaded):
    upload(client, "Notes.csv", ("Note,Amount", "-,0.3", "fine,0.25"))
    assert flagged(loaded, "keyword", "Notes", columns=["Note"], words="-") == {}
    assert set(flagged(loaded, "round", "Notes", value="Amount", multiple="0.1")) == {"1"}


def test_the_lists_page_keeps_a_typed_name_and_a_safe_kind(client, loaded):
    save_url = reverse("my_insights:company_list_save")
    response = client.post(save_url, {"name": "X", "kind": "holidays'+alert(1)+'", "text": ""})
    page = response.content.decode()
    assert response.status_code == 422 and "alert(1)" not in page
    limits = make_list("Limits", "limits", "Cash limit, 20000")
    Rule.objects.create(name="Uses it", sql='SELECT * FROM "List: Limits"', datasets=["Payments"])
    response = client.post(save_url, {"id": limits.pk, "name": "Limits 2026", "text": limits.text})
    assert response.status_code == 422 and 'value="Limits 2026"' in response.content.decode()

"""Phase E1: Exceptions screen upgrades. Pick a check as tabs (in test_checks), the AI model
box on the New rule page, select all filtered flagged rows, and filter lines in "All of these
must match" / "Any one of these"."""

import html
from urllib.parse import urlencode

import pytest
from django.http import QueryDict
from django.urls import reverse

from my_insights import checks
from my_insights.models import Flag, Rule, Task
from tests.test_ai_assist import (
    FakeAi,
    ready,  # noqa: F401 (a fixture)
    workspace_of,
)
from tests.test_checks import flagged, loaded  # noqa: F401 (a fixture)

pytestmark = pytest.mark.django_db

HTMX = {"HX-Request": "true"}
MODEL = reverse("my_insights:ai_model")


# ---------- the AI model box on the New rule page ----------


def test_the_new_rule_page_shows_the_model_box(ready):  # noqa: F811
    page = ready.get(reverse("my_insights:rule_new")).content.decode()
    assert 'id="ai-model-picker"' in page and 'value="gpt-test"' in page


def test_changing_the_model_keeps_address_and_key(ready):  # noqa: F811
    before = workspace_of(ready).ai_settings
    page = ready.post(MODEL, {"model": "  big   model "}, headers=HTMX).content.decode()
    after = workspace_of(ready).ai_settings
    assert (after.address, after.key, after.model) == (before.address, before.key, "big model")
    assert "Saved: Ask AI now uses big model" in page


def test_an_empty_model_is_refused(ready):  # noqa: F811
    page = ready.post(MODEL, {"model": " "}, headers=HTMX).content.decode()
    assert "Pick or type a model" in page
    assert workspace_of(ready).ai_settings.model == "gpt-test"


def test_no_model_box_without_the_ai_service(client, loaded):  # noqa: F811
    page = client.get(reverse("my_insights:rule_new")).content.decode()
    assert 'id="ai-model-picker"' not in page and "Set up the AI service first" in page
    page = client.post(MODEL, {"model": "m"}, headers=HTMX).content.decode()
    assert "Set up the AI service first" in page and workspace_of(client).ai_settings is None


def test_load_models_uses_the_saved_service(ready, monkeypatch):  # noqa: F811
    fake = FakeAi(monkeypatch, reply={"data": [{"id": "m-one"}]})
    page = ready.post(reverse("my_insights:ai_models"), {"model": ""}).content.decode()
    assert "m-one" in page
    assert fake.requests[-1].full_url == "https://api.example.com/v1/models"


# ---------- select all filtered flagged rows ----------


@pytest.fixture
def flag_rule(db):
    rule = Rule.objects.create(name="Blank phone", severity="high", datasets=["Vendors"])
    for number in range(1, 31):  # 30 rows: more than one page of 25
        Flag.objects.create(
            rule=rule,
            version=1,
            dataset_name="Vendors",
            row_id=f"V{number:03}",
            message="Pune" if number % 2 else "Delhi",
            status=Flag.WAIVED if number == 1 else Flag.OPEN,
        )
    return rule


def test_the_header_box_counts_every_filtered_open_row(client, flag_rule):
    page = client.get(reverse("my_insights:rule_detail", args=[flag_rule.pk])).content.decode()
    assert 'name="select_all"' in page and 'data-count="29"' in page  # 30 minus 1 waived
    page = client.get(
        reverse("my_insights:rule_detail", args=[flag_rule.pk]) + "?q=Pune",
        headers={**HTMX, "HX-Target": "rule-flags"},
    ).content.decode()
    assert 'data-count="14"' in page  # odd numbers 3…29 (V001 is waived)
    assert 'name="filter_query" value="q=Pune"' in page


def test_select_all_waives_only_the_filtered_open_rows(client, flag_rule):
    url = reverse("my_insights:rule_waive", args=[flag_rule.pk])
    client.post(
        url, {"select_all": "1", "select_count": "14", "filter_query": "q=Pune", "reason": "Known"}
    )
    waived = set(
        Flag.objects.filter(rule=flag_rule, status=Flag.WAIVED).values_list("row_id", flat=True)
    )
    pune = {f"V{number:03}" for number in range(1, 31, 2)}
    assert waived == pune  # every Pune row (V001 was already), no Delhi row


def test_select_all_makes_a_task_with_the_same_rows(client, flag_rule):
    url = reverse("my_insights:task_make", args=[flag_rule.pk])
    client.post(
        url,
        {"select_all": "1", "select_count": "15", "filter_query": "q=Delhi", "title": "Call them"},
    )
    task = Task.objects.get()
    assert task.items.count() == 15  # V002 … V030


def test_select_all_does_nothing_when_the_rows_changed_meanwhile(client, flag_rule):
    Flag.objects.create(
        rule=flag_rule, version=1, dataset_name="Vendors", row_id="V031", message="Pune"
    )  # a run added a row after the page was drawn with 14
    url = reverse("my_insights:rule_waive", args=[flag_rule.pk])
    client.post(
        url, {"select_all": "1", "select_count": "14", "filter_query": "q=Pune", "reason": "Known"}
    )
    assert Flag.objects.filter(rule=flag_rule, status=Flag.WAIVED).count() == 1  # only V001
    page = client.get(reverse("my_insights:rule_detail", args=[flag_rule.pk])).content.decode()
    assert "The rows changed since the page loaded: 15 now match, not 14" in page
    client.post(
        reverse("my_insights:task_make", args=[flag_rule.pk]),
        {"select_all": "1", "select_count": "14", "filter_query": "q=Pune", "title": "T"},
    )
    assert not Task.objects.exists()


def test_without_select_all_only_ticked_rows_count(client, flag_rule):
    ticked = Flag.objects.get(rule=flag_rule, row_id="V002")
    url = reverse("my_insights:rule_waive", args=[flag_rule.pk])
    client.post(url, {"flag": [ticked.pk], "filter_query": "q=Delhi", "reason": "Fine"})
    assert Flag.objects.filter(rule=flag_rule, status=Flag.WAIVED).count() == 2  # + V001


# ---------- filters: "All of these must match" and "Any one of these" ----------

CASH = {"column": "Mode", "op": "in", "a": "Cash", "b": "", "any": False}
OVER = {"column": "Amount", "op": "gt", "a": "19,000", "b": "", "any": True}
NO_GSTIN = {"column": "GSTIN", "op": "blank", "a": "", "b": "", "any": True}


def test_all_and_any_lines_mix(loaded):  # noqa: F811
    # Cash, and (Amount > 19,000 or no GSTIN): V-001 (19,800) and V-003 (blank GSTIN)
    found = flagged(loaded, "custom", filters=[CASH, OVER, NO_GSTIN])
    assert set(found) == {"1", "3"}
    built = checks.build(
        "custom",
        {
            **checks.initial_form(checks.CHECKS["custom"], "Payments"),
            "filters": [CASH, OVER, NO_GSTIN],
        },
        loaded,
    )
    assert "Mode is one of Cash, and one of: Amount > 19,000, GSTIN is blank" in built.explanation


def test_only_any_lines_is_an_or(loaded):  # noqa: F811
    assert set(flagged(loaded, "custom", filters=[OVER, NO_GSTIN])) == {"1", "3", "5", "6"}


def test_an_old_rule_with_the_one_tick_still_flags_the_same(loaded):  # noqa: F811
    old_cash = {key: value for key, value in CASH.items() if key != "any"}
    old_over = {key: value for key, value in OVER.items() if key != "any"}
    assert set(flagged(loaded, "custom", filters=[old_cash, old_over], filter_any=True)) == {
        "1",
        "2",
        "3",
        "4",
        "5",
        "6",
    }
    assert set(flagged(loaded, "custom", filters=[old_cash, old_over])) == {"1"}


def test_the_form_reads_each_lines_box():
    data = QueryDict(
        urlencode(
            {
                "dataset": "Payments",
                "filter_column": ["Mode", "Amount"],
                "filter_op": ["in", "gt"],
                "filter_a": ["Cash", "100"],
                "filter_b": ["", ""],
                "filter_group": ["all", "any"],
            },
            doseq=True,
        )
    )
    form = checks.read_form(checks.CHECKS["custom"], data)
    assert [line["any"] for line in form["filters"]] == [False, True]
    assert form["filter_any"] is False


def test_a_page_opened_before_the_two_boxes_keeps_its_any_tick():
    data = QueryDict(
        urlencode(
            {
                "dataset": "Payments",
                "filter_column": ["Mode", "Amount"],
                "filter_op": ["in", "gt"],
                "filter_a": ["Cash", "100"],
                "filter_b": ["", ""],
                "filter_any": "on",
            },
            doseq=True,
        )
    )
    form = checks.read_form(checks.CHECKS["custom"], data)
    assert [line["any"] for line in form["filters"]] == [True, True]


def test_the_check_form_shows_both_boxes(client, loaded):  # noqa: F811
    page = html.unescape(
        client.get(reverse("my_insights:rule_check_form", args=["custom"])).content.decode()
    )
    assert "All of these must match" in page and "Any one of these" in page
    assert 'name="filter_group"' in page and 'name="filter_any"' not in page

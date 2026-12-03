"""Phase 14: numbered step tabs (Data → Link → Calculated fields → Query & Charts → Dashboards →
Exceptions), locked until data is loaded, with counts and a Next button."""

import html
import re

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from my_insights import dashboard as dash
from my_insights import querying
from my_insights.workspace import SESSION_KEY, QuerySpec, SavedQuery, store
from tests.conftest import csv_bytes, insights_settings

pytestmark = pytest.mark.django_db

HTMX = {"HX-Request": "true"}
SALES = ("Item,Amount", "A,10", "B,20")
ITEMS = ("Item,Name", "A,Apple", "B,Banana")
STEP_PAGES = ["home", "fields", "queries", "dashboards"]


def upload(client, name, lines, htmx=True):
    file = SimpleUploadedFile(name, csv_bytes(*lines), "text/csv")
    headers = HTMX if htmx else {}
    response = client.post(reverse("my_insights:upload"), {"files": [file]}, headers=headers)
    return response, store.get(client.session.get(SESSION_KEY))


def text(response) -> str:
    return html.unescape(response.content.decode())


def tab_html(page: str, label: str) -> str:
    """The markup of one step tab, found by its label."""
    nav = page.split('id="step-tabs"', 1)[1].split("</nav>", 1)[0]
    for chunk in nav.split('role="tab"')[1:]:
        if re.search(r"</span>\s*" + re.escape(label) + r"\s*(<|$)", chunk):
            return chunk
    raise AssertionError(f"no tab {label}")


def test_no_data_locks_steps_2_to_5_but_not_exceptions(client):
    page = text(client.get(reverse("my_insights:home")))
    for label in ["Link", "Calculated fields", "Query & Charts", "Dashboards"]:
        assert 'aria-disabled="true"' in tab_html(page, label), label
    assert 'href="' + reverse("my_insights:exceptions") in tab_html(page, "Exceptions")
    assert "Upload a file first" in page and "Next:" not in page


def test_step_pages_send_home_without_data(client):
    for name in ["fields", "queries", "dashboards"]:
        response = client.get(reverse(f"my_insights:{name}"))
        assert response.status_code == 302 and response.url == reverse("my_insights:home")


def test_upload_unlocks_tabs_and_sends_them_out_of_band(client):
    response, _ = upload(client, "Sales.csv", SALES)
    panel = text(response)
    assert 'id="step-tabs"' in panel and 'hx-swap-oob="true"' in panel
    assert 'href="' + reverse("my_insights:fields") in tab_html(panel, "Calculated fields")
    # one dataset: Link stays locked with its own reason, Next skips to Calculated fields
    assert "Load at least 2 datasets" in tab_html(panel, "Link")
    assert "Next: Calculated fields" in panel


def test_every_step_page_opens_and_marks_its_tab(client):
    upload(client, "Sales.csv", SALES)
    for name, label in zip(
        STEP_PAGES, ["Data", "Calculated fields", "Query & Charts", "Dashboards"], strict=True
    ):
        page = text(client.get(reverse(f"my_insights:{name}")))
        assert "tab-active" in tab_html(page, label), name


def test_pages_with_their_own_steps_still_show_the_tabs(client):
    """The link builder and the playbook use "steps" for their own lists."""
    upload(client, "Sales.csv", SALES)
    upload(client, "Items.csv", ITEMS)
    page = text(client.get(reverse("my_insights:link")))
    assert "tab-active" in tab_html(page, "Link")
    assert "Next: Calculated fields" in page


def test_counts_and_next_step(client):
    _, workspace = upload(client, "Sales.csv", SALES)
    upload(client, "Items.csv", ITEMS)
    sales = next(d for d in workspace.datasets.values() if d.name == "Sales")
    assert querying.save_formula(workspace, sales, "Double", "[Amount] * 2") == ""
    dash.create(workspace, "Monthly review")
    page = text(client.get(reverse("my_insights:home")))
    assert "(2)" in tab_html(page, "Data")
    assert "(1)" in tab_html(page, "Calculated fields") and "(1)" in tab_html(page, "Dashboards")
    assert "Next: Link" in page  # 2 datasets: Link is open now
    dashboards = text(client.get(reverse("my_insights:dashboards")))
    assert "Next: Exceptions" in dashboards and "Monthly review" in dashboards


def test_data_cards_keep_only_profile_refresh_remove(client):
    upload(client, "Sales.csv", SALES)
    page = text(client.get(reverse("my_insights:home")))
    assert "Open profile" in page
    for moved in ["New SQL query", "New chart", "ƒ Calculated fields"]:
        assert moved not in page, moved


def test_query_tab_lists_and_removing_returns_there(client):
    _, workspace = upload(client, "Sales.csv", SALES)
    page = text(client.get(reverse("my_insights:queries")))
    assert "New query" in page and "None yet" in page
    dash.create(workspace, "Board")
    board = next(iter(workspace.dashboards.values()))
    response = client.post(
        reverse("my_insights:dashboard_remove", args=[board.dashboard_id]),
        {"from": "dashboards"},
        headers=HTMX,
    )
    assert response.status_code == 204
    assert response.headers["HX-Redirect"] == reverse("my_insights:dashboards")


def test_refused_dashboard_name_shows_on_the_dashboards_tab(client):
    _, workspace = upload(client, "Sales.csv", SALES)
    dash.create(workspace, "Board")
    response = client.post(reverse("my_insights:dashboard_create"), {"name": "Board"})
    assert response.url == reverse("my_insights:dashboards")
    assert "alert-error" in text(client.get(response.url))


def test_exceptions_tab_hidden_when_switched_off(client):
    with insights_settings(ALLOW_EXCEPTIONS=False):
        page = text(client.get(reverse("my_insights:home")))
        assert 'href="' + reverse("my_insights:exceptions") not in page


# ---------- review fixes ----------


def test_query_and_chart_rows_name_their_data(client):
    _, workspace = upload(client, "Sales.csv", SALES)
    sales = next(iter(workspace.datasets.values()))
    workspace.queries[1] = SavedQuery(1, "All sales", QuerySpec(dataset_id=sales.dataset_id))
    page = text(client.get(reverse("my_insights:queries")))
    assert "All sales" in page and 'title="Reads the data: Sales"' in page


def test_dashboard_notice_is_its_own(client):
    """Another page's problem (the shared notice) never shows on the Dashboards tab."""
    _, workspace = upload(client, "Sales.csv", SALES)
    workspace.notice = "Tile not added: pick a chart."
    page = text(client.get(reverse("my_insights:dashboards")))
    assert "Tile not added" not in page and workspace.notice


def test_exceptions_badge_counts_tasks_in_words(client):
    from my_insights.models import Rule, Task

    rule = Rule.objects.create(name="Low price", datasets=["Sales"], sql="SELECT 1")
    Task.objects.create(rule=rule, title="Check prices")
    page = text(client.get(reverse("my_insights:home")))
    assert "1 task<" in tab_html(page, "Exceptions")


def test_fields_popup_tells_the_page_after_a_save(client):
    _, workspace = upload(client, "Sales.csv", SALES)
    sales = next(iter(workspace.datasets.values()))
    url = reverse("my_insights:dataset_fields", args=[sales.dataset_id])
    assert "HX-Trigger" not in client.get(url, headers=HTMX)
    saved = client.post(
        url,
        {"action": "save_formula", "formula_name": "Double", "formula_text": "[Amount] * 2"},
        headers=HTMX,
    )
    assert saved["HX-Trigger"] == "fields-changed"


# ---------- 14d: Flagged sub-tab ----------


def test_flagged_tab_lists_every_rule_most_severe_first(client):
    from my_insights.models import Flag, Rule

    low = Rule.objects.create(name="Small gap", severity="low", datasets=["Sales"], sql="SELECT 1")
    high = Rule.objects.create(name="Big gap", severity="high", datasets=["Items"], sql="SELECT 1")
    Flag.objects.create(rule=low, version=1, dataset_name="Sales", row_id="r1", message="low one")
    Flag.objects.create(rule=high, version=1, dataset_name="Items", row_id="r2", message="high one")
    Flag.objects.create(
        rule=high, version=1, dataset_name="Items", row_id="r3", status=Flag.CLEARED
    )
    page = text(client.get(reverse("my_insights:flagged")))
    assert page.index("high one") < page.index("low one")  # high first, no data loaded needed
    assert "r3" not in page  # cleared rows are gone
    assert "tab-active" in page.split('aria-label="Exceptions and tasks"')[1].split("Flagged")[0]
    rules_page = text(client.get(reverse("my_insights:exceptions")))
    assert reverse("my_insights:flagged") in rules_page and ">2</span>" in rules_page


def test_flagged_tab_hidden_when_switched_off(client):
    with insights_settings(ALLOW_EXCEPTIONS=False):
        assert client.get(reverse("my_insights:flagged")).status_code == 404

"""Exceptions & Flags (phase 11a): the SQL check, the rule editor with a fake AI, saving,
runs on load with no AI, clearing, waiving, needs attention, keys and the Flagged tab."""

import html
import json
import logging
import threading
from datetime import date, datetime
from types import SimpleNamespace

import duckdb
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from my_insights import rules, sql_check
from my_insights.models import AuditEntry, DatasetKey, Flag, Rule, RuleRun
from my_insights.sql_check import SqlRefused
from my_insights.views import row_data_cells, row_data_columns
from my_insights.workspace import SESSION_KEY, store
from tests.conftest import csv_bytes, insights_settings
from tests.test_ai_assist import KEY, FakeAi, chat_reply

pytestmark = pytest.mark.django_db

HTMX = {"HX-Request": "true"}
UPLOAD = reverse("my_insights:upload")
EXCEPTIONS = reverse("my_insights:exceptions")
ASK = reverse("my_insights:rule_ask")

SALES = (
    "Invoice no,Date,Item,Price,Customer",
    "INV-1,2026-01-10,A,100,Acme",
    "INV-2,2026-02-10,A,100,Acme",
    "INV-3,2026-03-10,A,100,Beta",
    "INV-4,2026-04-10,A,80,Beta",
    "INV-5,2026-04-12,A,95,Acme",
)
PRICE_SQL = """WITH h AS (
  SELECT s.*, (SELECT avg(p."Price") FROM "sales" p WHERE p."Item" = s."Item"
     AND p."Date" < s."Date" AND p."Date" >= s."Date" - to_months($months)) AS avg_price
  FROM "sales" s)
SELECT "_row_key" AS row_id, "Customer" AS group_value, "Price" AS amount,
  concat('Price ', "Price", ' vs 3-month average ', round(avg_price)) AS message,
  concat('expected at least ', round(avg_price * (1 - $pct / 100))) AS details, "Item" AS item
FROM h WHERE avg_price IS NOT NULL AND "Price" < avg_price * (1 - $pct / 100)"""
PRICE_ANSWER = {
    "sql": PRICE_SQL,
    "explanation": "Flags sales priced more than 15% below the item's 3-month average.",
    "settings": {"months": 3, "pct": 15},
    "columns": {"sales": ["Date", "item", "Price", "Customer"]},
}
CASH = ("Account,Type,Balance", "C1,cash,500", "C2,cash,-200", "B1,bank,-50")
CASH_ANSWER = {
    "sql": """SELECT "Account" AS row_id, "Account" AS group_value, "Balance" AS amount,
       concat('Balance ', "Balance") AS message, concat('Closing balance ', "Balance") AS details
       FROM "cash" WHERE "Type" = 'cash' AND "Balance" < $limit""",
    "explanation": "Cash accounts with a negative closing balance.",
    "settings": {"limit": 0},
    "columns": {"cash": ["Account", "Type", "Balance"]},
}


def upload(client, name, lines):
    file = SimpleUploadedFile(name, csv_bytes(*lines), "text/csv")
    return client.post(UPLOAD, {"files": [file]}, headers=HTMX)


def workspace_of(client):
    return store.get(client.session.get(SESSION_KEY))


def dataset_id(client, name):
    return next(d.dataset_id for d in workspace_of(client).datasets.values() if d.name == name)


@pytest.fixture
def fake(monkeypatch):
    return FakeAi(monkeypatch, reply=chat_reply(PRICE_ANSWER))


@pytest.fixture
def ready(client, fake):
    """sales.csv loaded and the AI service saved."""
    upload(client, "sales.csv", SALES)
    client.post(
        reverse("my_insights:ai_settings"),
        {"address": "https://api.example.com/v1", "key": KEY, "model": "m1"},
        headers=HTMX,
    )
    return client


def ask(client, text="Flag prices more than 15% below the 3-month average", **extra):
    data = {"main": str(dataset_id(client, "sales")), "text": text, **extra}
    return client.post(ASK, data, headers=HTMX)


def page(response) -> str:
    return html.unescape(response.content.decode())


def draft_key(client) -> str:
    return next(iter(workspace_of(client).rule_drafts))


def save(client, name="Price below average", severity="high", active="on"):
    url = reverse("my_insights:rule_save", args=[draft_key(client)])
    data = {"name": name, "scope": "Sales", "severity": severity}
    if active:
        data["active"] = active
    return client.post(url, data, headers=HTMX)


def make_rule(client):
    ask(client)
    save(client)
    return Rule.objects.get()


# ---------- the SQL check ----------


@pytest.fixture
def connection():
    connection = duckdb.connect()
    connection.execute("CREATE TABLE ds_1 AS SELECT range AS v FROM range(5)")
    yield connection
    connection.close()


@pytest.mark.parametrize(
    ("sql", "says"),
    [
        ("DELETE FROM sales", "Only a SELECT"),
        ("DROP TABLE sales", "Only a SELECT"),
        ("SELECT 1; SELECT 2", "one SELECT"),
        ("SELECT * FROM read_csv('/etc/passwd')", "read_csv"),
        ("SELECT * FROM 'secret.csv'", "secret.csv"),
        ("SELECT * FROM ds_1", "ds_1"),
        ("SELECT * FROM main.sales", "main.sales"),
        ("SELECT * FROM duckdb_settings()", "duckdb_settings"),
        ("SELECT getenv('HOME')", "getenv"),
        ("SELECT * FROM sales WHERE v IN (SELECT 1 FROM glob('*'))", "glob"),
        ("SELEC 1", "mistake"),
        ("", "no SQL"),
    ],
)
def test_sql_check_refuses(connection, sql, says):
    with pytest.raises(SqlRefused, match=says):
        sql_check.check(connection, sql, ["sales"])


def test_sql_check_allows_datasets_and_own_with_blocks(connection):
    sql_check.check(connection, 'WITH x AS (SELECT * FROM "Sales") SELECT * FROM x', ["sales"])


def test_sql_runs_with_settings_bound(connection):
    found = sql_check.run(
        connection,
        'SELECT v * $times AS w FROM "nums" WHERE v < $below',
        {"nums": "SELECT * FROM ds_1"},
        {"times": 10, "below": 2, "unused": 1},
        5,
    )
    assert found.columns == ["w"]
    assert found.rows == [(0,), (10,)]


def test_sql_missing_setting(connection):
    with pytest.raises(SqlRefused, match=r"\$cap"):
        sql_check.run(connection, 'SELECT * FROM "n" WHERE v < $cap', {"n": "SELECT 1 AS v"}, {}, 5)


def test_slow_sql_is_stopped(connection):
    connection.execute("CREATE TABLE big AS SELECT range AS v FROM range(3000000)")
    slow = 'SELECT count(*) AS n FROM "b" x, "b" y WHERE (x.v + y.v) % 7 = 3'
    with pytest.raises(SqlRefused, match="longer than"):
        sql_check.run(connection, slow, {"b": "SELECT * FROM big"}, {}, 0.3)
    assert connection.execute("SELECT 1").fetchall() == [(1,)]  # still usable


# ---------- the editor ----------


def test_tab_and_pages(ready):
    home = ready.get(reverse("my_insights:home"))
    assert EXCEPTIONS in home.content.decode()  # the Exceptions step tab
    response = ready.get(EXCEPTIONS)
    assert response.status_code == 200
    assert "No rules yet" in page(response)
    assert ready.get(reverse("my_insights:rule_new")).status_code == 200


def test_switched_off(ready):
    with insights_settings(ALLOW_EXCEPTIONS=False):
        assert ready.get(EXCEPTIONS).status_code == 404
        assert (
            "Exceptions &amp; Flags" not in ready.get(reverse("my_insights:home")).content.decode()
        )
        assert (
            ready.get(reverse("my_insights:dataset", args=[1]) + "?view=flagged").status_code == 200
        )


def test_ask_previews_the_rule(ready, fake):
    text = page(ask(ready))
    assert "Rows checked" in text
    assert "Price 80 vs 3-month average 100" in text
    preview = workspace_of(ready).rule_drafts[draft_key(ready)].preview
    assert (preview.rows_checked, preview.flagged, preview.problem) == (5, 1, "")
    assert preview.other_rows  # rows not flagged, to compare
    assert "Save rule" in text
    sent = json.dumps(fake.sent())
    assert '\\"Price\\" (integer)' in sent
    assert "Acme" not in sent and "INV-1" not in sent  # no values without the tick


def test_samples_only_when_ticked_and_hidden_columns_left_out(ready, fake):
    ask(ready, samples="on", hidden=["Customer"])
    sent = fake.sent()["messages"][0]["content"]
    assert "INV-1" in sent
    assert "Acme" not in sent


def test_refine_sends_earlier_rule_and_keeps_draft(ready, fake):
    ask(ready)
    key = draft_key(ready)
    fake.reply = chat_reply({**PRICE_ANSWER, "settings": {"months": 3, "pct": 50}})
    text = page(ready.post(ASK, {"draft": key, "text": "only big drops"}, headers=HTMX))
    messages = fake.sent()["messages"]
    assert messages[-1]["content"] == "only big drops"
    assert "to_months" in messages[-2]["content"]  # the AI's earlier SQL
    draft = workspace_of(ready).rule_drafts[key]
    assert draft.preview.flagged == 0 and "then: only big drops" in draft.prompt.lower()
    assert "Nothing is flagged" in text


def test_ai_question_is_shown(ready, fake):
    fake.reply = chat_reply({"question": "Which column is the selling price?"})
    text = page(ask(ready))
    assert "The AI asks:" in text and "Which column is the selling price?" in text
    assert "Save rule" not in text


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        ({**PRICE_ANSWER, "sql": "DROP TABLE sales"}, "Only a SELECT"),
        ({**PRICE_ANSWER, "settings": {}}, "$months"),
        ({**PRICE_ANSWER, "columns": {"sales": ["Discount"]}}, "Discount"),
        ({**PRICE_ANSWER, "sql": 'SELECT "Item" AS row_id FROM "sales"'}, "missing: group_value"),
        ({"error": "No price column"}, "No price column"),
    ],
)
def test_bad_answers_are_not_saved(ready, fake, answer, says):
    fake.reply = chat_reply(answer)
    text = page(ask(ready))
    assert says in text
    assert "Save rule" not in text
    response = save(ready)
    assert "Fix the rule first" in page(response)
    assert not Rule.objects.exists()


def test_settings_change_runs_again_without_ai(ready, fake):
    ask(ready)
    calls = len(fake.requests)
    url = reverse("my_insights:rule_settings", args=[draft_key(ready)])
    text = page(ready.post(url, {"months": "3", "pct": "25"}, headers=HTMX))
    assert len(fake.requests) == calls
    draft = workspace_of(ready).rule_drafts[draft_key(ready)]
    assert draft.settings == {"months": 3, "pct": 25}
    assert draft.preview.flagged == 0
    assert "Nothing is flagged" in text
    bad = page(ready.post(url, {"months": "three", "pct": "25"}, headers=HTMX))
    assert "must be a number" in bad


def test_no_ai_settings(client, fake):
    upload(client, "sales.csv", SALES)
    text = page(ask(client))
    assert "Save the AI service" in text


# ---------- saving and running ----------


def test_save_runs_and_stores_flags(ready, fake):
    ask(ready)
    response = save(ready)
    rule = Rule.objects.get()
    assert response.headers["HX-Redirect"] == reverse("my_insights:rule_detail", args=[rule.pk])
    assert (rule.version, rule.severity, rule.scope, rule.datasets) == (
        1,
        "high",
        "Sales",
        ["sales"],
    )
    assert rule.settings == {"months": 3, "pct": 15}
    assert rule.required_columns == {"sales": ["Date", "Item", "Price", "Customer"]}
    assert rule.created_by == "anonymous" and rule.last_status == Rule.OK
    flag = Flag.objects.get()
    assert (flag.row_id, flag.group_value, flag.amount, flag.status) == ("4", "Beta", 80.0, "open")
    assert flag.extra == {"item": "A"}
    assert AuditEntry.objects.filter(action="created").exists()
    assert rule.versions.count() == 1
    assert not workspace_of(ready).rule_drafts  # the draft is gone once saved
    detail = page(ready.get(reverse("my_insights:rule_detail", args=[rule.pk])))
    assert "Saved “Price below average”" in detail and "Price 80 vs 3-month average 100" in detail


def test_load_runs_rules_without_ai_and_clears_fixed_rows(ready, fake):
    rule = make_rule(ready)
    calls = len(fake.requests)
    other = Client()  # another session loads fixed data with the same name
    fixed = [line.replace("INV-4,2026-04-10,A,80", "INV-4,2026-04-10,A,99") for line in SALES]
    response = upload(other, "sales.csv", fixed)
    assert "1 exception rule(s) ran: 0 rows flagged." in page(response)
    assert len(fake.requests) == calls  # no AI
    assert Flag.objects.get().status == Flag.CLEARED
    assert RuleRun.objects.filter(rule=rule).count() == 2
    upload(Client(), "sales.csv", SALES)  # broken again → opens again
    assert Flag.objects.get().status == Flag.OPEN


def test_waived_rows_stay_waived(ready):
    rule = make_rule(ready)
    flag = Flag.objects.get()
    url = reverse("my_insights:rule_waive", args=[rule.pk])
    ready.post(url, {"flag": [flag.pk], "reason": ""})
    flag.refresh_from_db()
    assert flag.status == Flag.OPEN  # a reason is required
    ready.post(url, {"flag": [flag.pk], "reason": "Agreed discount"})
    flag.refresh_from_db()
    assert (flag.status, flag.waive_reason, flag.waived_by) == (
        "waived",
        "Agreed discount",
        "anonymous",
    )
    ready.post(reverse("my_insights:rule_run", args=[rule.pk]))
    flag.refresh_from_db()
    assert flag.status == Flag.WAIVED
    assert AuditEntry.objects.filter(action="waived", text__contains="Agreed discount").exists()


def test_missing_column_needs_attention_not_zero(ready):
    rule = make_rule(ready)
    other = Client()
    upload(other, "sales.csv", [line.rsplit(",", 1)[0] for line in SALES])  # no Customer
    rule.refresh_from_db()
    assert rule.last_status == Rule.NEEDS_ATTENTION
    assert "sales: Customer" in rule.last_message
    assert Flag.objects.get().status == Flag.OPEN  # earlier flags are not cleared
    text = page(ready.get(EXCEPTIONS))
    assert "Needs attention" in text


def test_failing_sql_shows_failed(ready):
    rule = make_rule(ready)
    rule.sql = rule.sql.replace('"Price"', '"Price" / "Customer"', 1)
    rule.save()
    ready.post(reverse("my_insights:rule_run", args=[rule.pk]))
    rule.refresh_from_db()
    assert rule.last_status == Rule.FAILED and "did not run" in rule.last_message


def test_edit_makes_a_new_version(ready, fake):
    rule = make_rule(ready)
    response = ready.get(reverse("my_insights:rule_edit", args=[rule.pk]))
    assert "Price below average" in page(response)  # name kept in the save form
    key = draft_key(ready)
    ready.post(
        reverse("my_insights:rule_settings", args=[key]), {"months": "6", "pct": "15"}, headers=HTMX
    )
    save(ready)
    rule.refresh_from_db()
    assert (rule.version, rule.settings["months"]) == (2, 6)
    assert Flag.objects.get().version == 2
    assert rule.versions.count() == 2
    ready.get(reverse("my_insights:rule_edit", args=[rule.pk]))
    save(ready)  # nothing changed → same version
    rule.refresh_from_db()
    assert rule.version == 2


def test_dataset_key_becomes_row_id(ready):
    ready.post(
        reverse("my_insights:dataset_key"),
        {"dataset": dataset_id(ready, "sales"), "columns": ["Invoice no", "Nope"]},
    )
    assert DatasetKey.objects.get().columns == ["Invoice no"]
    make_rule(ready)
    assert Flag.objects.get().row_id == "INV-4"


def test_second_dataset_rule_and_run_all(ready, fake):
    upload(ready, "cash.csv", CASH)
    fake.reply = chat_reply(CASH_ANSWER)
    ready.post(
        ASK,
        {"main": str(dataset_id(ready, "cash")), "text": "negative cash balance"},
        headers=HTMX,
    )
    save(ready, name="Negative cash")
    assert list(Flag.objects.values_list("row_id", "amount")) == [("C2", -200.0)]
    response = ready.post(reverse("my_insights:rules_run_all"))
    assert response.status_code == 302
    assert "Ran 1 rule(s): 1 rows flagged." in page(ready.get(EXCEPTIONS))


def test_rule_not_run_when_its_data_is_not_loaded(ready):
    rule = make_rule(ready)
    response = Client().post(reverse("my_insights:rule_run", args=[rule.pk]))
    assert response.status_code == 302
    assert rule.runs.count() == 1


def test_toggle_and_delete(ready):
    rule = make_rule(ready)
    ready.post(reverse("my_insights:rule_toggle", args=[rule.pk]))
    rule.refresh_from_db()
    assert not rule.active
    upload(Client(), "sales.csv", SALES)
    assert rule.runs.count() == 1  # off: not run on load
    ready.post(reverse("my_insights:rule_delete", args=[rule.pk]))
    assert not Rule.objects.exists() and not Flag.objects.exists()
    assert AuditEntry.objects.filter(action="deleted").exists()


def test_flagged_tab_and_coloured_preview(ready):
    make_rule(ready)
    url = reverse("my_insights:dataset", args=[dataset_id(ready, "sales")])
    flagged = page(ready.get(url + "?view=flagged"))
    assert "Price below average" in flagged and "Price 80 vs 3-month average 100" in flagged
    assert "bg-error/15" in flagged
    rows = page(ready.get(url + "?view=rows"))
    assert "🚩 Price below average: Price 80 vs 3-month average 100" in rows
    assert rows.count("bg-error/15") == 1


def test_key_never_logged(ready, caplog):
    caplog.set_level(logging.DEBUG)
    ask(ready)
    save(ready)
    assert KEY not in caplog.text


def test_logged_in_user_is_recorded(ready, django_user_model):
    user = django_user_model.objects.create_user("asha", password="x")
    ready.force_login(user)
    # logging in keeps the session (and its workspace) in the test client
    if workspace_of(ready) is None:
        pytest.skip("login replaced the session")
    ask(ready)
    save(ready)
    assert Rule.objects.get().created_by == "asha"


def test_rules_module_find_by_name_any_case(ready):
    workspace = workspace_of(ready)
    assert [d.name for d in rules.find_datasets(workspace, ["SALES", "nope"])] == ["sales"]


# ---------- review fixes ----------


def test_same_row_added_by_another_run_at_once(ready, monkeypatch):
    """Two loads of the same name together: the second insert of a row is skipped, no crash."""
    rule = make_rule(ready)
    real_filter = Flag.objects.filter

    def stale(**lookups):  # this run doesn't see the flag the other run just added
        return real_filter(pk=-1) if lookups == {"rule": rule} else real_filter(**lookups)

    monkeypatch.setattr(Flag.objects, "filter", stale)
    run = rules.run_rule(workspace_of(ready), rule, "anonymous")
    assert run.status == Rule.OK
    monkeypatch.undo()
    assert Flag.objects.count() == 1


def test_column_the_ai_did_not_list_needs_attention(ready, fake):
    fake.reply = chat_reply({**PRICE_ANSWER, "columns": {}})
    ask(ready)
    save(ready)
    rule = Rule.objects.get()
    assert rule.required_columns == {}
    upload(Client(), "sales.csv", [line.rsplit(",", 1)[0] for line in SALES])  # no Customer
    rule.refresh_from_db()
    assert rule.last_status == Rule.NEEDS_ATTENTION
    assert "Customer" in rule.last_message


def test_saving_an_edit_of_a_deleted_rule(ready):
    rule = make_rule(ready)
    ready.get(reverse("my_insights:rule_edit", args=[rule.pk]))
    Rule.objects.filter(pk=rule.pk).delete()
    response = save(ready)
    assert response.status_code == 200
    assert "Someone deleted this rule" in page(response)
    response = save(ready)  # again → kept as a new rule
    assert "HX-Redirect" in response.headers
    assert Rule.objects.count() == 1


def test_no_key_warning(ready):
    text = page(ask(ready))
    assert "has no row key" in text
    rule_url = reverse("my_insights:rule_detail", args=[make_rule(ready).pk])
    assert "has no row key" in page(ready.get(rule_url))
    ready.post(
        reverse("my_insights:dataset_key"),
        {"dataset": dataset_id(ready, "sales"), "columns": ["Invoice no"]},
    )
    assert "has no row key" not in page(ready.get(rule_url))
    assert "has no row key" not in page(ask(ready))


# ---------- small review fixes ----------


def set_key(client, *columns):
    return client.post(
        reverse("my_insights:dataset_key"),
        {"dataset": dataset_id(client, "sales"), "columns": list(columns)},
    )


def test_key_change_keeps_waivers(ready):
    rule = make_rule(ready)  # row id "4" (row number)
    flag = Flag.objects.get()
    ready.post(
        reverse("my_insights:rule_waive", args=[rule.pk]), {"flag": [flag.pk], "reason": "OK"}
    )
    set_key(ready, "Invoice no")
    flag.refresh_from_db()
    assert (flag.row_id, flag.status) == ("INV-4", Flag.WAIVED)
    assert "1 flagged row(s) were matched" in page(ready.get(EXCEPTIONS))
    ready.post(reverse("my_insights:rule_run", args=[rule.pk]))
    flag.refresh_from_db()
    assert flag.status == Flag.WAIVED and Flag.objects.count() == 1


def test_empty_row_ids_are_skipped_and_reported(ready, fake):
    blank = [SALES[0], *SALES[1:4], ",2026-04-10,A,80,Beta", SALES[5]]  # INV-4 has no number
    other = Client()
    upload(other, "sales.csv", blank)
    other.post(
        reverse("my_insights:dataset_key"),
        {"dataset": dataset_id(other, "sales"), "columns": ["Invoice no"]},
    )
    rule = make_rule(ready)  # its own run (keyed by Invoice no) flags INV-4
    assert Flag.objects.count() == 1
    other.post(reverse("my_insights:rule_run", args=[rule.pk]))
    rule.refresh_from_db()
    assert rule.last_status == Rule.NEEDS_ATTENTION
    assert "1 flagged row(s) had an empty row id" in rule.last_message
    assert not Flag.objects.filter(row_id="").exists()


def test_key_names_ignore_case(ready):
    DatasetKey.objects.create(dataset_name="SALES", columns=["Item"])
    set_key(ready, "Invoice no")
    assert list(DatasetKey.objects.values_list("dataset_name", "columns")) == [
        ("sales", ["Invoice no"])
    ]
    assert rules.key_columns("Sales") == ["Invoice no"]


def test_rules_list_is_a_datatable(ready):
    make_rule(ready)
    response = ready.get(EXCEPTIONS + "?q=below", headers={**HTMX, "HX-Target": "rules-list"})
    text = page(response)
    assert 'id="rules-list"' in text and "Price below average" in text
    assert "<html" not in text  # only the table
    csv = b"".join(ready.get(EXCEPTIONS + "?export=csv").streaming_content).decode()
    assert "Price below average" in csv


def test_preview_table_pages_and_sorts(ready):
    text = page(ask(ready))
    key = draft_key(ready)
    assert f"?draft={key}&amp;which=flagged&amp;sort=" in html.escape(text)  # sort links
    url = reverse("my_insights:rule_new") + f"?draft={key}&which=flagged&sort=-c2"
    response = ready.get(url, headers={**HTMX, "HX-Target": "rule-preview-flagged"})
    assert response.status_code == 200
    assert "Price 80 vs 3-month average 100" in page(response)
    assert "<html" not in page(response)
    csv = ready.get(reverse("my_insights:rule_new") + f"?draft={key}&which=flagged&export=csv")
    assert "Price 80" in b"".join(csv.streaming_content).decode()
    gone = ready.get(reverse("my_insights:rule_new") + "?draft=nope&which=flagged")
    assert gone.status_code == 404


def test_problems_and_notices_are_logged(ready, caplog):
    caplog.set_level(logging.INFO)
    rule = make_rule(ready)
    ready.post(reverse("my_insights:rule_waive", args=[rule.pk]), {"reason": "x"})
    assert "Exceptions notice: Tick the rows to waive first." in caplog.text
    url = reverse("my_insights:rule_settings", args=["gone"])
    ready.post(url, {"months": "3"}, headers=HTMX)
    assert "Rule editor problem: This draft is no longer in memory" in caplog.text


# ---------- 12d: a flag keeps its whole row; flagged tables show every column ----------


def test_flag_keeps_a_copy_of_the_whole_row(ready):
    make_rule(ready)
    flag = Flag.objects.get()
    assert list(flag.row_data) == ["Invoice no", "Date", "Item", "Price", "Customer"]
    assert flag.row_data["Invoice no"] == "INV-4" and flag.row_data["Customer"] == "Beta"
    assert flag.row_data["Price"] == 80  # a number stays a number, so it sorts as one
    assert flag.row_data["Date"] == "2026-04-10"  # ISO, so it sorts as a date


def test_both_tables_show_the_row_and_only_from_the_copy(ready):
    rule = make_rule(ready)
    detail_url = reverse("my_insights:rule_detail", args=[rule.pk])
    flagged_url = (
        reverse("my_insights:dataset", args=[dataset_id(ready, "sales")]) + "?view=flagged"
    )
    for url in (detail_url, flagged_url):
        shown = page(ready.get(url))
        assert "INV-4" in shown and "10-04-2026" in shown  # the date shows as dd-mm-yyyy
    Flag.objects.update(row_data={})  # a flag made before 12d: no copy, still shows
    for url in (detail_url, flagged_url):
        shown = page(ready.get(url))
        assert "Price 80 vs 3-month average 100" in shown
        assert "INV-4" not in shown and "10-04-2026" not in shown


def test_copy_is_kept_as_flagged_not_refreshed(ready):
    make_rule(ready)
    changed = [
        line.replace("INV-4,2026-04-10,A,80,Beta", "INV-4,2026-04-10,A,80,Gamma") for line in SALES
    ]
    upload(Client(), "sales.csv", changed)  # still flagged, but a value changed
    assert Flag.objects.get().row_data["Customer"] == "Beta"
    fixed = [
        line.replace("INV-4,2026-04-10,A,80,Beta", "INV-4,2026-04-10,A,99,Beta") for line in SALES
    ]
    upload(Client(), "sales.csv", fixed)  # cleared …
    upload(Client(), "sales.csv", changed)  # … and flagged again: a fresh copy
    flag = Flag.objects.get()
    assert flag.status == Flag.OPEN and flag.row_data["Customer"] == "Gamma"


def test_old_flag_gets_its_copy_on_the_next_run(ready):
    rule = make_rule(ready)
    Flag.objects.update(row_data={})
    rules.run_rule(workspace_of(ready), rule, "anonymous")
    assert Flag.objects.get().row_data["Invoice no"] == "INV-4"


def test_copy_that_cant_be_read_still_saves_flags(ready, monkeypatch):
    rule = make_rule(ready)
    Flag.objects.all().delete()
    monkeypatch.setattr(rules, "row_copies", lambda *args: {})
    rules.run_rule(workspace_of(ready), rule, "anonymous")
    flag = Flag.objects.get()
    assert flag.status == Flag.OPEN and flag.row_data == {}


def test_preview_shows_the_whole_row(ready, fake):
    shown = page(ask(ready))
    assert "INV-4" in shown and "Beta" in shown and "10-04-2026" in shown
    preview = workspace_of(ready).rule_drafts[draft_key(ready)].preview
    assert preview.shown_columns[:3] == ["row_id", "message", "Invoice no"]
    assert "Invoice no" not in preview.columns  # the rule's own output is unchanged
    save(ready)
    assert "Invoice no" not in Rule.objects.get().output_columns
    upload(ready, "cash.csv", CASH)
    fake.reply = chat_reply(CASH_ANSWER)  # a group rule: only its own columns
    ready.post(ASK, {"main": str(dataset_id(ready, "cash")), "text": "negative cash"}, headers=HTMX)
    preview = list(workspace_of(ready).rule_drafts.values())[-1].preview
    assert preview.flagged and preview.shown_columns == preview.columns


def test_group_rule_gets_no_row_copy(ready, fake):
    upload(ready, "cash.csv", CASH)
    fake.reply = chat_reply(CASH_ANSWER)  # row_id is the account, not "_row_key"
    ready.post(ASK, {"main": str(dataset_id(ready, "cash")), "text": "negative cash"}, headers=HTMX)
    save(ready, name="Negative cash")
    assert Flag.objects.get().row_data == {}


@pytest.mark.parametrize(
    ("sql", "rows"),
    [
        (PRICE_SQL, True),
        ('SELECT s._row_key AS row_id FROM "sales" s', True),
        ('SELECT "_row_key" as "row_id" FROM "sales"', True),
        (CASH_ANSWER["sql"], False),
        ("SELECT __k AS row_id FROM __t", False),
        ("SELECT _row_key AS row_id_old, __k AS row_id FROM __t", False),
    ],
)
def test_flags_single_rows(sql, rows):
    assert rules.flags_single_rows(sql) is rows


def test_row_copies_of_a_combined_dataset():
    connection = duckdb.connect()
    connection.execute(
        "CREATE VIEW joined AS SELECT * FROM (VALUES ('a', 1), ('b', 2)) t(Name, Qty)"
    )
    dataset = SimpleNamespace(
        name="joined",
        table_name="joined",
        link=object(),  # a combined dataset: its key is a row number
        columns=[SimpleNamespace(name="Name"), SimpleNamespace(name="Qty")],
    )
    workspace = SimpleNamespace(lock=threading.RLock(), connection=connection)
    copies = rules.row_copies(workspace, dataset, ["1", "2"])
    assert sorted(copy["Name"] for copy in copies.values()) == ["a", "b"]


def test_columns_kinds_and_clashing_names():
    flags = [
        SimpleNamespace(row_data={"status": "paid", "Amount": 10, "On": "2026-03-02"}),
        SimpleNamespace(
            row_data={
                "status": "due",
                "Amount": None,
                "On": "2026-01-15",
                "At": "2026-01-15T09:30:00",
            }
        ),
    ]
    columns = row_data_columns(flags)
    assert columns == [
        ("data_0", "status", "text"),
        ("data_1", "Amount", "number"),
        ("data_2", "On", "date"),
        ("data_3", "At", "datetime"),
    ]
    assert row_data_cells(flags[0], columns) == {
        "data_0": "paid",
        "data_1": 10,
        "data_2": date(2026, 3, 2),
        "data_3": None,
    }
    assert row_data_cells(flags[1], columns)["data_3"] == datetime(2026, 1, 15, 9, 30)

"""Phase C: `@` mentions in the AI boxes. No real AI: the opener is replaced."""

import html
import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from my_insights import mentions, querying
from tests.conftest import csv_bytes
from tests.test_ai_assist import DRAFT, HTMX, SQL, ask, fake, ready, workspace_of  # noqa: F401
from tests.test_playbook import AI_PLAYBOOK, ledger, with_ai  # noqa: F401
from tests.test_playbook import make_rule as make_ledger_rule
from tests.test_rules import ASK as RULE_ASK
from tests.test_rules import PRICE_ANSWER
from tests.test_rules import upload as upload_rows

pytestmark = pytest.mark.django_db


def upload(client, name, *lines):
    file = SimpleUploadedFile(name, csv_bytes(*lines), "text/csv")
    client.post(reverse("my_insights:upload"), {"files": [file]}, headers=HTMX)


def dataset_of(client, name):
    return next(d for d in workspace_of(client).datasets.values() if d.name == name)


def sent_text(fake) -> str:  # noqa: F811
    return "\n".join(message["content"] for message in fake.sent()["messages"])


def page(response) -> str:
    return html.unescape(response.content.decode())


@pytest.fixture
def two(ready):  # noqa: F811
    """sales plus a second dataset, "staff list" (a name with a space)."""
    upload(ready, "staff list.csv", "Name,Dept,Net Amt", "A,IT,5")
    return ready


# ---------- finding mentions ----------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("@sales", [("sales", None)]),
        ("Total @sales.Amount by @sales.Branch.", [("sales", "Amount"), ("sales", "Branch")]),
        ('@"sales 2024"."Net Amt"', [("sales 2024", "Net Amt")]),
        ('(@"a ""b"""), @x', [('a "b"', None), ("x", None)]),
        ("mail me at a@b.com", []),
        ("@orders.customer.city now", [("orders", "customer.city")]),
    ],
)
def test_find_mentions(text, expected):
    assert [(m.dataset, m.field) for m in mentions.find(text)] == expected


def test_token_quotes_only_when_needed():
    assert mentions.token("sales", "Amount") == "@sales.Amount"
    assert mentions.token("sales 2024", "Net Amt") == '@"sales 2024"."Net Amt"'
    assert mentions.token("orders", "customer.city") == '@orders."customer.city"'


def test_matching_ignores_case_and_finds_dotted_fields(ready):  # noqa: F811
    workspace = workspace_of(ready)
    resolved = mentions.resolve(workspace, '@SALES.amount and @sales."Item no"')
    assert not resolved.problems
    assert resolved.fields == [("sales", "Amount"), ("sales", "Item no")]


# ---------- typos ----------


def test_typos_say_why_with_a_guess(ready):  # noqa: F811
    workspace = workspace_of(ready)
    assert 'No dataset "sale". Did you mean @sales?' in mentions.resolve(workspace, "@sale").problem
    problem = mentions.resolve(workspace, "@sales.Amout").problem
    assert 'No field "Amout" in sales. Did you mean @sales.Amount?' in problem
    assert "Type @ to pick" in mentions.resolve(workspace, '@"zzz"').problem


def test_a_typo_is_not_sent_to_the_ai(ready, fake):  # noqa: F811
    response = ask(ready, "total @sales.Amout by branch")
    text = page(response)
    assert response.status_code == 200 and "Did you mean @sales.Amount?" in text
    assert "total @sales.Amout by branch" in text  # kept, to fix
    assert fake.requests == []


def test_a_typo_in_notes_is_refused(ready, fake):  # noqa: F811
    text = page(ask(ready, "total by branch", notes="Item code = @sales.Itm"))
    assert "Notes for AI" in text and "Did you mean" in text
    assert fake.requests == []


# ---------- the Ask AI page ----------


def test_only_mentioned_datasets_and_the_exact_line_are_sent(two, fake):  # noqa: F811
    assert ask(two, 'Sum of @"staff list"."Net Amt"').status_code == 204
    text = sent_text(fake)
    assert 'Dataset "staff list"' in text and 'Dataset "sales"' not in text
    assert 'The user means these exact columns: "staff list"."Net Amt"' in text
    assert "@dataset or @dataset.field" in text  # the AI is told what @ means


def test_no_mention_sends_every_dataset(two, fake):  # noqa: F811
    ask(two, "monthly sales")
    text = sent_text(fake)
    assert 'Dataset "sales"' in text and 'Dataset "staff list"' in text
    assert "exact columns" not in text


def test_a_calculated_field_can_be_mentioned(ready, fake):  # noqa: F811
    workspace = workspace_of(ready)
    assert (
        querying.save_formula(workspace, dataset_of(ready, "sales"), "Double", "[Amount] * 2") == ""
    )
    ask(ready, "total @sales.Double")
    assert '"sales"."Double"' in sent_text(fake)


def test_a_total_formula_is_not_offered_or_matched(ready):  # noqa: F811
    workspace = workspace_of(ready)
    sales = dataset_of(ready, "sales")
    assert querying.save_formula(workspace, sales, "Share", "SUM([Amount]) / 100") == ""
    names = [f["name"] for f in mentions.list_data(workspace)[0]["fields"]]
    assert "Amount" in names and "Share" not in names
    assert "No field" in mentions.resolve(workspace, "@sales.Share").problem


def test_page_has_the_list_without_ticks_or_values(two):
    sales = dataset_of(two, "sales")
    text = page(two.get(reverse("my_insights:ai"), {"dataset": sales.dataset_id}))
    assert 'id="mention-data"' in text and "mentionBox()" in text
    assert 'name="tables"' not in text  # the dataset ticks are gone
    data = json.loads(text.split('id="mention-data"', 1)[1].split(">", 1)[1].split("</script>")[0])
    assert {"name": "Amount", "kind": "number", "calc": False} in data[0]["fields"]
    assert "Pune" not in json.dumps(data) and "X-77" not in json.dumps(data)  # names only
    assert ">@sales </textarea>" in text  # coming from a dataset fills the question


# ---------- the SQL screen follow-up ----------


def test_follow_up_keeps_sql_tables_and_adds_a_mentioned_one(two, fake):  # noqa: F811
    tables = json.dumps({"sales": dataset_of(two, "sales").dataset_id})
    data = {"from": "query", "sql": SQL, "tables": tables}
    ask(two, "only Pune", **data)
    assert 'Dataset "staff list"' not in sent_text(fake)
    ask(two, 'also show @"staff list"', **data)
    text = sent_text(fake)
    assert 'Dataset "sales"' in text and 'Dataset "staff list"' in text


def test_sql_screen_has_the_at_box(ready):  # noqa: F811
    text = page(ready.get(reverse("my_insights:query_sql")))
    assert 'id="mention-data"' in text and 'x-data="mentionBox()"' in text


# ---------- rules ----------


@pytest.fixture
def rule_ready(client, monkeypatch):
    from tests.test_ai_assist import FakeAi, chat_reply

    fake_ai = FakeAi(monkeypatch, reply=chat_reply(PRICE_ANSWER))
    upload_rows(
        client, "sales.csv", ("Invoice no,Date,Item,Price,Customer", "I1,2026-01-10,A,100,Acme")
    )
    upload_rows(client, "price_list.csv", ("Item,Rate", "A,90"))
    upload_rows(client, "other.csv", ("Code", "x"))
    client.post(
        reverse("my_insights:ai_settings"),
        {"address": "https://api.example.com/v1", "key": "k", "model": "m1"},
        headers=HTMX,
    )
    return client, fake_ai


def test_rule_reads_main_plus_mentioned_datasets(rule_ready):
    client, fake_ai = rule_ready
    main = str(dataset_of(client, "sales").dataset_id)
    client.post(RULE_ASK, {"main": main, "text": "price below @price_list.Rate"}, headers=HTMX)
    text = sent_text(fake_ai)
    assert 'Dataset "sales"' in text and 'Dataset "price_list"' in text
    assert 'Dataset "other"' not in text
    assert '"price_list"."Rate"' in text
    draft = next(iter(workspace_of(client).rule_drafts.values()))
    assert draft.dataset_names == ["sales", "price_list"]
    assert "exact columns" not in draft.prompt  # the saved prompt is the user's words only


def test_rule_refine_adds_a_mentioned_dataset_and_refuses_typos(rule_ready):
    client, fake_ai = rule_ready
    main = str(dataset_of(client, "sales").dataset_id)
    client.post(RULE_ASK, {"main": main, "text": "price below 90"}, headers=HTMX)
    key = next(iter(workspace_of(client).rule_drafts))
    count = len(fake_ai.requests)
    text = page(client.post(RULE_ASK, {"draft": key, "text": "use @price_lst"}, headers=HTMX))
    assert "Did you mean @price_list?" in text and len(fake_ai.requests) == count
    client.post(RULE_ASK, {"draft": key, "text": "use @price_list.Rate"}, headers=HTMX)
    assert workspace_of(client).rule_drafts[key].dataset_names == ["sales", "price_list"]


def test_new_rule_page_has_no_also_ticks(rule_ready):
    client, _ = rule_ready
    text = page(client.get(reverse("my_insights:rule_new")))
    assert 'name="also"' not in text and 'id="mention-data"' in text


# ---------- playbook ----------


def test_playbook_checks_column_mentions(ledger, with_ai):  # noqa: F811
    rule = make_ledger_rule(ledger)
    url = reverse("my_insights:playbook_ask", args=[rule.pk])
    text = page(ledger.post(url, {"text": "per @group_valu", "playbook": "[]"}, headers=HTMX))
    assert "Did you mean @group_value?" in text and with_ai.requests == []
    text = page(
        ledger.post(
            url, {"text": "If @amount over 100: per customer", "playbook": "[]"}, headers=HTMX
        )
    )
    assert "The AI filled in the form" in text
    assert 'id="playbook-mentions"' in text and "mentionBox('playbook-mentions')" in text


# ---------- review fixes ----------


def test_plain_at_words_are_text_not_typos(ready, fake):  # noqa: F811
    workspace = workspace_of(ready)
    assert not mentions.resolve(workspace, "emails ending @gmail.com, sold @50 each").problems
    assert ask(ready, "customers with @gmail.com mail").status_code == 204
    assert "Type @ to pick" in mentions.resolve(workspace, '@"gmail"').problem  # quoted: meant


def test_a_dash_after_a_name_is_not_part_of_it(ready):  # noqa: F811
    found = [(m.dataset, m.field) for m in mentions.find("@sales.Amount-@sales.Branch @x-y-")]
    assert found == [("sales", "Amount"), ("sales", "Branch"), ("x-y", None)]
    assert mentions.token("x-", None) == '@"x-"'


def test_quoted_names_keep_double_spaces(ready, fake):  # noqa: F811
    upload(ready, "two  spaces.csv", "A", "1")
    workspace = workspace_of(ready)
    name = next(d.name for d in workspace.datasets.values() if "  " in d.name)
    response = ask(ready, f"count {mentions.token(name)}")
    assert response.status_code == 204, page(response)
    assert f'Dataset "{name}"' in sent_text(fake)


def test_old_notes_do_not_block_a_follow_up(two, fake):  # noqa: F811
    workspace_of(two).ai_notes = "Sale value = @gone.Amount"
    tables = json.dumps({"sales": dataset_of(two, "sales").dataset_id})
    response = ask(two, "only Pune", **{"from": "query", "sql": SQL, "tables": tables})
    assert response.status_code == 204, page(response)


def test_a_failed_refine_does_not_keep_the_new_dataset(rule_ready):
    from my_insights.ai_assist import AiError

    client, fake_ai = rule_ready
    main = str(dataset_of(client, "sales").dataset_id)
    client.post(RULE_ASK, {"main": main, "text": "price below 90"}, headers=HTMX)
    key = next(iter(workspace_of(client).rule_drafts))
    fake_ai.reply = AiError("down")
    client.post(RULE_ASK, {"draft": key, "text": "use @price_list.Rate"}, headers=HTMX)
    assert workspace_of(client).rule_drafts[key].dataset_names == ["sales"]


def test_playbook_checks_the_whole_dotted_name():
    assert "No column" in mentions.check_columns(
        "if @amount.totl above 1", ["amount", "group_value"]
    )
    assert mentions.check_columns("if @amount. Then", ["amount"]) == ""

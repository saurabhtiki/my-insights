"""Playbooks and tasks (phase 11b): steps checked in order, tasks per group / all rows / row,
repeat runs, clearing, approval, waiving, tasks by hand, the AI filling the form, the lists."""

import json

import pytest
from django.urls import reverse

from my_insights import playbook
from my_insights.models import AuditEntry, Flag, Rule, Task, TaskItem
from my_insights.playbook import PlaybookError
from tests.test_ai_assist import KEY, FakeAi, chat_reply
from tests.test_rules import HTMX, page, upload

pytestmark = pytest.mark.django_db

LEDGER = (
    "Invoice,Customer,Department,Amount",
    "I1,Acme,A,150",
    "I2,Acme,B,50",
    "I3,Beta,C,200",
    "I4,Beta,D,20",
    "I5,Cara,A,30",
)
LEDGER_SQL = """SELECT "Invoice" AS row_id, "Customer" AS group_value, "Amount" AS amount,
  concat('Amount ', "Amount") AS message, '' AS details, "Department" AS department
  FROM "ledger" WHERE "Amount" > $min"""


def step(task="Review", otherwise=False, parts=(), join="and", **extra):
    return {
        "when": {"join": join, "parts": [dict(zip(("column", "op", "value"), p)) for p in parts]},
        "otherwise": otherwise,
        "task": task,
        **extra,
    }


@pytest.fixture
def ledger(client):
    upload(client, "ledger.csv", LEDGER)
    return client


def make_rule(client, minimum=0) -> Rule:
    rule = Rule.objects.create(
        name="Ledger check",
        datasets=["ledger"],
        sql=LEDGER_SQL,
        settings={"min": minimum},
        required_columns={"ledger": ["Invoice", "Customer", "Department", "Amount"]},
    )
    run(client, rule)
    return rule


def run(client, rule, minimum=None):
    if minimum is not None:
        Rule.objects.filter(pk=rule.pk).update(settings={"min": minimum})
    client.post(reverse("my_insights:rule_run", args=[rule.pk]))
    rule.refresh_from_db()


def save_playbook(client, rule, steps):
    url = reverse("my_insights:playbook_save", args=[rule.pk])
    return client.post(url, {"playbook": json.dumps(steps)}, headers=HTMX)


def rows_of(task) -> list[str]:
    return sorted(task.items.values_list("flag__row_id", flat=True))


def task_for(rule, group_key) -> Task:
    return Task.objects.get(rule=rule, group_key=group_key)


# ---------- the requirements' acceptance checks ----------


def test_one_task_per_customer(ledger):  # acceptance 4
    rule = make_rule(ledger)
    assert rule.output_columns[-1] == "department"
    response = save_playbook(
        ledger,
        rule,
        [
            step(
                "Follow up",
                otherwise=True,
                grouping="group",
                group_by="group_value",
                assign_to="Collections",
            )
        ],
    )
    assert response.status_code == 204
    assert Task.objects.count() == 3
    assert rows_of(task_for(rule, "Acme")) == ["I1", "I2"]
    assert rows_of(task_for(rule, "Beta")) == ["I3", "I4"]
    cara = task_for(rule, "Cara")
    assert cara.title == "Follow up: Cara"
    assert cara.assign_to == "Collections"
    assert cara.status == Task.OPEN


def test_one_task_for_all_rows(ledger):  # acceptance 5
    rule = make_rule(ledger)
    save_playbook(ledger, rule, [step("Review", otherwise=True, grouping="all")])
    task = Task.objects.get()
    assert task.title == "Review: all rows"
    assert rows_of(task) == ["I1", "I2", "I3", "I4", "I5"]


def test_fixed_rows_drop_out_and_task_closes(ledger):  # acceptance 6
    rule = make_rule(ledger)
    save_playbook(ledger, rule, [step(otherwise=True, grouping="group", group_by="group_value")])
    run(ledger, rule, minimum=40)  # I4 (20) and I5 (30) are fine now
    cara, beta = task_for(rule, "Cara"), task_for(rule, "Beta")
    assert cara.status == Task.CLOSED
    assert cara.items.get().status == TaskItem.CLEARED
    assert beta.status == Task.OPEN
    statuses = dict(beta.items.values_list("flag__row_id", "status"))
    assert statuses == {"I3": TaskItem.OPEN, "I4": TaskItem.CLEARED}


def test_approval_needed_before_work(ledger):  # acceptance 7
    rule = make_rule(ledger, minimum=100)
    save_playbook(ledger, rule, [step(otherwise=True, approval=True)])
    task = Task.objects.get()
    assert task.status == Task.WAITING
    items_url = reverse("my_insights:task_items", args=[task.pk])
    ids = list(task.items.values_list("pk", flat=True))
    ledger.post(items_url, {"item": ids, "do": "done"})
    assert not task.items.filter(status=TaskItem.DONE).exists()
    detail = page(ledger.get(reverse("my_insights:task_detail", args=[task.pk])))
    assert "Waiting for approval" in detail
    ledger.post(reverse("my_insights:task_approve", args=[task.pk]))
    task.refresh_from_db()
    assert (task.status, task.approved_by) == (Task.OPEN, "anonymous")
    ledger.post(items_url, {"item": ids, "do": "done"})
    task.refresh_from_db()
    assert task.status == Task.CLOSED
    assert AuditEntry.objects.filter(action="approved").exists()


def test_condition_and_otherwise_split(ledger):  # acceptance 9
    rule = make_rule(ledger)
    save_playbook(
        ledger,
        rule,
        [
            step(
                "Investigate",
                parts=[("amount", ">", "100")],
                grouping="group",
                group_by="group_value",
                assign_to="Senior",
            ),
            step("Review", otherwise=True, grouping="all", assign_to="Team"),
        ],
    )
    senior = Task.objects.filter(assign_to="Senior")
    assert sorted(senior.values_list("group_key", flat=True)) == ["Acme", "Beta"]
    assert rows_of(task_for(rule, "Acme")) == ["I1"]
    assert rows_of(Task.objects.get(assign_to="Team")) == ["I2", "I4", "I5"]


def test_in_list_without_otherwise_leaves_rows_untasked(ledger):  # acceptance 10
    rule = make_rule(ledger)
    save_playbook(ledger, rule, [step(parts=[("department", "in", "A, B, C")])])
    assert rows_of(Task.objects.get()) == ["I1", "I2", "I3", "I5"]
    i4 = Flag.objects.get(row_id="I4")
    assert i4.status == Flag.OPEN
    assert not i4.task_items.exists()


# ---------- repeat runs ----------


def test_new_rows_join_the_open_task_and_done_rows_stay_done(ledger):
    rule = make_rule(ledger, minimum=100)  # I1, I3
    save_playbook(ledger, rule, [step(otherwise=True)])
    task = Task.objects.get()
    item = task.items.get(flag__row_id="I1")
    ledger.post(
        reverse("my_insights:task_items", args=[task.pk]), {"item": [item.pk], "do": "done"}
    )
    run(ledger, rule, minimum=0)  # I2, I4, I5 are new; I1 is still flagged
    assert Task.objects.count() == 1
    assert rows_of(task) == ["I1", "I2", "I3", "I4", "I5"]
    assert task.items.get(flag__row_id="I1").status == TaskItem.DONE
    assert TaskItem.objects.filter(flag__row_id="I1").count() == 1  # not tasked again


def test_cleared_rows_that_come_back_get_a_new_task(ledger):
    rule = make_rule(ledger, minimum=100)
    save_playbook(ledger, rule, [step(otherwise=True)])
    run(ledger, rule, minimum=500)  # nothing flagged
    first = Task.objects.get()
    assert first.status == Task.CLOSED
    run(ledger, rule, minimum=100)  # I1 and I3 are back
    assert Task.objects.count() == 2
    second = Task.objects.exclude(pk=first.pk).get()
    assert second.status == Task.OPEN
    assert rows_of(second) == ["I1", "I3"]


def test_waived_rows_close_the_task(ledger):
    rule = make_rule(ledger, minimum=100)
    save_playbook(ledger, rule, [step(otherwise=True)])
    task = Task.objects.get()
    url = reverse("my_insights:task_items", args=[task.pk])
    ids = list(task.items.values_list("pk", flat=True))
    ledger.post(url, {"item": ids, "do": "waive"})  # no reason
    assert not Flag.objects.filter(status=Flag.WAIVED).exists()
    ledger.post(url, {"item": ids, "do": "waive", "reason": "Agreed"})
    task.refresh_from_db()
    assert task.status == Task.CLOSED
    assert set(Flag.objects.filter(row_id__in=["I1", "I3"]).values_list("status", flat=True)) == {
        Flag.WAIVED
    }


def test_waiving_on_the_rule_page_updates_the_task(ledger):
    rule = make_rule(ledger, minimum=100)
    save_playbook(ledger, rule, [step(otherwise=True)])
    flag = Flag.objects.get(row_id="I1")
    ledger.post(
        reverse("my_insights:rule_waive", args=[rule.pk]), {"flag": [flag.pk], "reason": "Fine"}
    )
    assert TaskItem.objects.get(flag=flag).status == TaskItem.WAIVED


# ---------- tasks by hand ----------


def test_task_by_hand_skips_rows_already_in_a_task(ledger):
    rule = make_rule(ledger)
    url = reverse("my_insights:task_make", args=[rule.pk])
    flags = {flag.row_id: flag.pk for flag in Flag.objects.all()}
    response = ledger.post(
        url,
        {
            "flag": [flags["I1"], flags["I2"]],
            "title": "Check Acme",
            "assign_to": "Ann",
            "due": "2026-12-01",
        },
    )
    task = Task.objects.get()
    assert response.url == reverse("my_insights:task_detail", args=[task.pk])
    assert (task.title, task.assign_to, str(task.due_date)) == ("Check Acme", "Ann", "2026-12-01")
    assert task.action is None
    response = ledger.post(
        url, {"flag": [flags["I2"], flags["I3"]], "title": "Second"}, follow=True
    )
    assert f"I2 (task #{task.pk})" in page(response)
    assert rows_of(Task.objects.get(title="Second")) == ["I3"]
    # The playbook leaves rows that are in a task alone.
    save_playbook(ledger, rule, [step(otherwise=True)])
    assert rows_of(Task.objects.get(title="Review: all rows")) == ["I4", "I5"]


def test_task_by_hand_needs_a_title(ledger):
    rule = make_rule(ledger)
    flag = Flag.objects.first()
    ledger.post(reverse("my_insights:task_make", args=[rule.pk]), {"flag": [flag.pk]})
    assert not Task.objects.exists()


# ---------- checking the playbook ----------


COLUMNS = ["row_id", "group_value", "amount", "message", "details", "department"]


@pytest.mark.parametrize(
    ("steps", "says"),
    [
        ([step(parts=[("colour", "=", "red")])], "“colour” is not a column"),
        ([step(parts=[("amount", ">", "lots")])], "needs a number"),
        ([step(parts=[("amount", "contains", "1")])], "for text"),
        ([step(parts=[("amount", "between", "1")])], "two values"),
        ([step(parts=[("amount", "~", "1")])], "not a comparison"),
        ([step(otherwise=True), step(parts=[("amount", ">", "1")])], "must be the last"),
        ([step()], "add a condition"),
        ([step(task="", otherwise=True)], "say what to do"),
        ([step(otherwise=True, grouping="group", group_by="colour")], "group by a column"),
        ([step(otherwise=True, due_days="soon")], "whole days"),
    ],
)
def test_check_refuses(steps, says):
    with pytest.raises(PlaybookError, match=says):
        playbook.check(steps, COLUMNS)


def test_check_tidies_values():
    clean = playbook.check(
        [
            step(parts=[("Amount", "between", "1000, 2000.5")]),
            step(
                parts=[("department", "not in", ["A", " B "]), ("message", "is null", "x")],
                join="or",
            ),
        ],
        COLUMNS,
    )
    assert clean[0]["when"]["parts"] == [
        {"column": "amount", "op": "between", "value": [1000, 2000.5]}
    ]
    assert clean[1]["when"] == {
        "join": "or",
        "parts": [
            {"column": "department", "op": "not in", "value": ["A", "B"]},
            {"column": "message", "op": "is null", "value": None},
        ],
    }


def test_preview_shows_the_split_and_saves_nothing(ledger):
    rule = make_rule(ledger)
    url = reverse("my_insights:playbook_preview", args=[rule.pk])
    steps = [
        step(
            "Investigate", parts=[("amount", ">=", "150")], grouping="group", group_by="group_value"
        ),
        step(parts=[("department", "=", "a")]),
    ]
    text = page(ledger.post(url, {"playbook": json.dumps(steps)}, headers=HTMX))
    assert "<b>2</b> row(s) → If amount >= 150: Investigate, one task per group_value" in text
    assert "(2 new tasks)" in text
    assert "<b>1</b> row(s) → If department = a" in text  # I5; I1 went to step 1
    assert "<b>2</b> row(s) match no step" in text
    assert not Task.objects.exists()
    bad = page(ledger.post(url, {"playbook": "not json"}, headers=HTMX))
    assert "not understood" in bad


def test_saving_keeps_the_rule_version_and_is_audited(ledger):
    rule = make_rule(ledger)
    save_playbook(ledger, rule, [step(otherwise=True, assign_to="Team")])
    rule.refresh_from_db()
    assert rule.version == 1
    entry = AuditEntry.objects.get(action="playbook")
    assert "Otherwise: Review, one task for all rows, for Team" in entry.text
    detail = page(ledger.get(reverse("my_insights:rule_detail", args=[rule.pk])))
    assert "Otherwise: Review, one task for all rows, for Team" in detail
    assert "1 open task (1 in all)" in detail


def test_changing_the_playbook_keeps_open_tasks(ledger):
    rule = make_rule(ledger, minimum=100)
    save_playbook(ledger, rule, [step(otherwise=True, assign_to="Sales Finance")])
    task = Task.objects.get()
    save_playbook(ledger, rule, [step(otherwise=True, assign_to="Sales Ops")])
    task.refresh_from_db()
    assert task.assign_to == "Sales Finance"
    run(ledger, rule, minimum=0)  # new rows join the open task of the same step
    assert Task.objects.count() == 1
    assert task.items.count() == 5


# ---------- the AI fills the form ----------


AI_PLAYBOOK = {
    "actions": [
        {
            "when": {"join": "and", "parts": [{"column": "amount", "op": ">", "value": 100}]},
            "task": "Investigate",
            "grouping": "group",
            "group_by": "group_value",
            "assign_to": "Sales Head",
            "due_days": 2,
            "approval": True,
        },
        {"otherwise": True, "task": "Review", "grouping": "all", "assign_to": "Sales Finance"},
    ]
}


@pytest.fixture
def with_ai(ledger, monkeypatch):
    fake = FakeAi(monkeypatch, reply=chat_reply(AI_PLAYBOOK))
    ledger.post(
        reverse("my_insights:ai_settings"),
        {"address": "https://api.example.com/v1", "key": KEY, "model": "m1"},
        headers=HTMX,
    )
    return fake


def test_ai_fills_the_form_only(ledger, with_ai):
    rule = make_rule(ledger)
    url = reverse("my_insights:playbook_ask", args=[rule.pk])
    text = page(
        ledger.post(
            url, {"text": "Over 100: per customer for Sales Head", "playbook": "[]"}, headers=HTMX
        )
    )
    assert "The AI filled in the form" in text
    assert '"assign_to": "Sales Head"' in text
    assert not rule.actions.exists()  # nothing saved
    sent = json.dumps(with_ai.sent())
    assert "department" in sent  # column names are sent …
    assert "Acme" not in sent  # … never data rows
    script = text.split('id="playbook-data"', 1)[1]
    steps = json.loads(script.split(">", 1)[1].split("</script>", 1)[0])
    save_playbook(ledger, rule, steps)  # the filled form saves as it is
    assert Task.objects.filter(status=Task.WAITING, assign_to="Sales Head").count() == 2


def test_ai_question_is_shown(ledger, with_ai):
    with_ai.reply = chat_reply({"question": "Which column holds the customer?"})
    rule = make_rule(ledger)
    url = reverse("my_insights:playbook_ask", args=[rule.pk])
    text = page(ledger.post(url, {"text": "per customer", "playbook": "[]"}, headers=HTMX))
    assert "The AI asks: Which column holds the customer?" in text


def test_without_ai_no_ai_call(ledger, monkeypatch):
    fake = FakeAi(monkeypatch)
    rule = make_rule(ledger)
    save_playbook(ledger, rule, [step(otherwise=True)])
    assert Task.objects.exists()
    assert fake.requests == []


# ---------- pages ----------


def test_message_template_is_filled(ledger):
    rule = make_rule(ledger)
    template = "Dear {group}, {count} rows, total {total}:\n{rows}\nDue {due}, {assignee}, {rule}"
    save_playbook(
        ledger,
        rule,
        [
            step(
                otherwise=True,
                grouping="group",
                group_by="group_value",
                assign_to="Ann",
                template=template,
            )
        ],
    )
    task = task_for(rule, "Acme")
    text = page(ledger.get(reverse("my_insights:task_detail", args=[task.pk])))
    assert "Dear Acme, 2 rows, total 200.00:" in text
    assert "- I1: Amount 150 (150)" in text
    assert "Ann, Ledger check" in text


def test_tasks_list_mine_and_filters(ledger, django_user_model):
    user = django_user_model.objects.create_user("alice", first_name="Alice", last_name="Smith")
    ledger.force_login(user)
    upload(ledger, "ledger.csv", LEDGER)  # a new session after login
    rule = make_rule(ledger)
    save_playbook(
        ledger,
        rule,
        [
            step(parts=[("amount", ">", "100")], assign_to="alice smith"),
            step(otherwise=True, assign_to="Bob"),
        ],
    )
    tasks = reverse("my_insights:tasks")
    everything = page(ledger.get(tasks))
    assert "Review: all rows" in everything
    assert "Mine" in everything
    mine = Task.objects.get(assign_to="alice smith")
    bob = Task.objects.get(assign_to="Bob")
    response = ledger.get(tasks + "?whose=me", headers={**HTMX, "HX-Target": "tasks-list"})
    text = page(response)
    assert f'href="{reverse("my_insights:task_detail", args=[mine.pk])}"' in text
    assert f'href="{reverse("my_insights:task_detail", args=[bob.pk])}"' not in text
    csv = ledger.get(tasks + "?export=csv")
    assert "alice smith" in b"".join(csv.streaming_content).decode()


def test_task_update_and_overdue(ledger):
    rule = make_rule(ledger, minimum=100)
    save_playbook(ledger, rule, [step(otherwise=True)])
    task = Task.objects.get()
    url = reverse("my_insights:task_update", args=[task.pk])
    ledger.post(url, {"title": "Chase Acme", "assign_to": "Ann", "due": "2020-01-01"})
    task.refresh_from_db()
    assert (task.title, task.assign_to, str(task.due_date)) == ("Chase Acme", "Ann", "2020-01-01")
    assert "Overdue" in page(ledger.get(reverse("my_insights:tasks")))
    ledger.post(url, {"title": "", "assign_to": "x"})
    task.refresh_from_db()
    assert task.title == "Chase Acme"


def test_deleting_a_rule_deletes_its_tasks(ledger):
    rule = make_rule(ledger)
    save_playbook(ledger, rule, [step(otherwise=True)])
    assert "and 1 tasks" in page(ledger.get(reverse("my_insights:rule_detail", args=[rule.pk])))
    ledger.post(reverse("my_insights:rule_delete", args=[rule.pk]))
    assert not Task.objects.exists()
    assert not TaskItem.objects.exists()
    assert "1 tasks" in AuditEntry.objects.get(action="deleted").text


def test_sub_tabs_show_open_tasks(ledger):
    rule = make_rule(ledger)
    save_playbook(ledger, rule, [step(otherwise=True)])
    text = page(ledger.get(reverse("my_insights:exceptions")))
    assert 'title="Open tasks">1<' in text


# ---------- review fixes ----------


@pytest.mark.parametrize(
    ("op", "value", "expected"),
    [
        (">", "31-01-2026", True),  # as the app shows dates
        (">", "2026-01-31", True),  # as typed
        ("<", "2026-01-31", False),
        ("between", ["01-02-2026", "2026-02-28"], True),
        ("=", "2026-02-05", True),
        (">", "soon", False),
    ],
)
def test_date_conditions_compare_dates(op, value, expected):
    flag = Flag(extra={"invoice_date": "05-02-2026"})
    condition = {"join": "and", "parts": [{"column": "invoice_date", "op": op, "value": value}]}
    assert playbook.matches(condition, flag) is expected


def test_lists_keep_thousands_separators():
    clean = playbook.check(
        [
            step(parts=[("amount", "between", "10,000, 50,000")]),
            step(parts=[("amount", "in", "1,500")]),
            step(parts=[("department", "in", "A,B;C")]),
        ],
        COLUMNS,
    )
    assert [c["when"]["parts"][0]["value"] for c in clean] == [
        [10000, 50000],
        [1500],
        ["A", "B", "C"],
    ]


def test_playbook_with_a_missing_column_needs_attention(ledger):
    rule = make_rule(ledger, minimum=100)
    save_playbook(
        ledger, rule, [step("Check", parts=[("department", "in", "A")]), step(otherwise=True)]
    )
    assert Task.objects.count() == 2
    Rule.objects.filter(pk=rule.pk).update(
        sql=LEDGER_SQL.replace(', "Department" AS department', "")
    )
    run(ledger, rule, minimum=0)
    assert rule.last_status == Rule.NEEDS_ATTENTION
    assert "Playbook not used" in rule.last_message
    assert "“department” is not a column" in rule.last_message
    assert Task.objects.count() == 2  # no rows quietly sent to the Otherwise task
    assert rows_of(Task.objects.get(title="Review: all rows")) == ["I3"]


def test_one_task_per_row_in_few_queries(ledger, django_assert_max_num_queries):
    rule = make_rule(ledger)
    playbook.save_playbook(
        rule, playbook.check([step(otherwise=True, grouping="row")], COLUMNS), "me"
    )
    assert sorted(Task.objects.values_list("title", flat=True)) == [
        f"Review: row I{n}" for n in range(1, 6)
    ]
    Task.objects.all().delete()
    with django_assert_max_num_queries(16):
        assert playbook.sync(rule, "me") == 5


def test_preview_says_when_rows_join_open_tasks(ledger):
    rule = make_rule(ledger)
    by_customer = {"grouping": "group", "group_by": "group_value"}
    save_playbook(ledger, rule, [step(parts=[("amount", ">", "100")], **by_customer)])  # Acme, Beta
    url = reverse("my_insights:playbook_preview", args=[rule.pk])
    wider = [step(parts=[("amount", ">", "10")], **by_customer)]
    text = page(ledger.post(url, {"playbook": json.dumps(wider)}, headers=HTMX))
    assert "(1 new task, joins 2 open tasks)" in text  # Cara new; I2 → Acme, I4 → Beta


def test_ai_answer_is_spelled_like_the_form(ledger, with_ai):
    with_ai.reply = chat_reply(
        {
            "actions": [
                {
                    "when": {"parts": [{"column": "Department", "op": "IN", "value": ["A"]}]},
                    "task": "Check",
                },
                {
                    "when": {"parts": [{"column": "Region", "op": "=", "value": "N"}]},
                    "task": "Other",
                },
            ]
        }
    )
    rule = make_rule(ledger)
    url = reverse("my_insights:playbook_ask", args=[rule.pk])
    text = page(ledger.post(url, {"text": "dept A", "playbook": "[]"}, headers=HTMX))
    assert '"column": "department", "op": "in"' in text
    assert "it needs a fix: Step 2: “Region” is not a column" in text


def test_message_shows_zero_amounts(ledger):
    rule = make_rule(ledger, minimum=100)
    save_playbook(ledger, rule, [step(otherwise=True, template="{rows}")])
    Flag.objects.filter(row_id="I1").update(amount=0)
    task = Task.objects.get()
    assert "- I1: Amount 150 (0)" in playbook.fill_template(task, task.items.select_related("flag"))

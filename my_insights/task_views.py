"""Playbooks and tasks (phase 11b): a rule's playbook (with AI or by hand, preview, save),
the Tasks list, one task (approve, done, waive, the filled message), and tasks made by hand."""

import json
import logging
from datetime import date

from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django_datatable import CHOICE, DATE, NUMBER, Column, RowsTable, table_response

from . import mentions, playbook, rules
from .ai_assist import AiError
from .models import AuditEntry, Flag, PlaybookAction, Rule, Task, TaskItem
from .playbook import PlaybookError
from .rule_views import NOTICE_KEY, _notice, _switched_on, ticked_flag_ids
from .views import page_context
from .workspace import current_workspace

logger = logging.getLogger(__name__)


def assignee_names() -> list[str]:
    """Names typed before in "Assign to", as suggestions."""
    names = set(Task.objects.exclude(assign_to="").values_list("assign_to", flat=True)[:200])
    names |= set(
        PlaybookAction.objects.exclude(assign_to="").values_list("assign_to", flat=True)[:200]
    )
    return sorted(names, key=str.casefold)[:100]


def _my_names(request) -> set[str]:
    """The login name and full name, to find "my" tasks (Assign to is free text)."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return set()
    names = {user.get_username(), user.get_full_name()}
    return {name.strip().casefold() for name in names if name and name.strip()}


# ---------- the playbook on the rule page ----------


def playbook_context(rule: Rule, workspace, steps=None, **extra) -> dict:
    """What the playbook editor needs; `steps` is form data (else the saved steps)."""
    actions = list(rule.actions.all())
    return {
        "rule": rule,
        "steps_saved": [playbook.describe(action) for action in actions],
        "playbook_form": steps if steps is not None else playbook.to_form(actions),
        "playbook_columns": playbook.columns_of(rule),
        "playbook_mentions": mentions.column_data(playbook.columns_of(rule)),
        "playbook_ops": playbook.OPS,
        "groupings": PlaybookAction.GROUPINGS,
        "assignees": assignee_names(),
        "ai_ready": workspace is not None and workspace.ai_settings is not None,
        "max_ask": playbook.MAX_ASK,
        **extra,
    }


def _posted_steps(request):
    """The form's steps (JSON in the field `playbook`), or None when it can't be read."""
    try:
        steps = json.loads(request.POST.get("playbook", ""))
    except json.JSONDecodeError:
        return None
    return steps if isinstance(steps, list) else None


@require_POST
def playbook_ask(request, rule_id: int):
    """✨ With AI: plain words → the form filled in (not saved)."""
    _switched_on()
    rule = get_object_or_404(Rule, pk=rule_id)
    workspace, _ = current_workspace(request)
    text = request.POST.get("text", "").strip()
    steps, problem, note = _posted_steps(request), "", ""
    if not text:
        problem = (
            "Describe the playbook, e.g. One follow-up task per customer for the Collections team."
        )
    elif len(text) > playbook.MAX_ASK:
        problem = f"Keep it under {playbook.MAX_ASK:,} characters."
    elif mention_problem := mentions.check_columns(text, playbook.columns_of(rule)):
        problem = f"Fix the @ name: {mention_problem}"
    else:
        try:
            steps = playbook.ask(workspace, rule, text)
            note = "The AI filled in the form below. Check it, press Preview, then Save."
            try:
                playbook.check(steps, playbook.columns_of(rule))
            except PlaybookError as error:  # shown so the user fixes it in the form
                logger.info("AI playbook for rule %s needs fixing: %s", rule.pk, error)
                note = f"The AI filled in the form below, but it needs a fix: {error}"
        except AiError as error:
            problem = str(error)
    if problem:
        logger.info("Playbook not filled by the AI: %s", problem)
    context = playbook_context(
        rule, workspace, steps, ask_text=text, ask_problem=problem, note=note, mode="ai"
    )
    if note:
        context["mode"] = "form"
    return render(request, "my_insights/partials/playbook_editor.html", context)


def _checked(request, rule):
    """(checked steps, problem)."""
    steps = _posted_steps(request)
    if steps is None:
        return None, "The playbook was not understood. Reload the page and try again."
    try:
        return playbook.check(steps, playbook.columns_of(rule)), ""
    except PlaybookError as error:
        logger.info("Playbook of rule %s refused: %s", rule.pk, error)
        return None, str(error)


@require_POST
def playbook_preview(request, rule_id: int):
    """How today's open rows would split into tasks. Nothing is saved."""
    _switched_on()
    rule = get_object_or_404(Rule, pk=rule_id)
    clean, problem = _checked(request, rule)
    split = playbook.split(rule, playbook.to_actions(rule, clean)) if clean is not None else None
    return render(
        request,
        "my_insights/partials/playbook_split.html",
        {"split": split, "problem": problem},
    )


@require_POST
def playbook_save(request, rule_id: int):
    _switched_on()
    rule = get_object_or_404(Rule, pk=rule_id)
    clean, problem = _checked(request, rule)
    if problem:
        return render(request, "my_insights/partials/playbook_split.html", {"problem": problem})
    added = playbook.save_playbook(rule, clean, rules.who(request))
    text = f"Playbook saved ({len(clean)} step(s))."
    if added:
        text += f" {added:,} flagged row(s) were put in tasks."
    _notice(request, text)
    # A full reload of the rule page (a redirect to the same address + #playbook only scrolls).
    return HttpResponse(status=204, headers={"HX-Refresh": "true"})


def _due(text: str) -> date | None:
    try:
        return date.fromisoformat(text.strip()) if text.strip() else None
    except ValueError:
        return None


@require_POST
def task_make(request, rule_id: int):
    """A task by hand from the ticked flagged rows."""
    _switched_on()
    rule = get_object_or_404(Rule, pk=rule_id)
    ids, problem = ticked_flag_ids(request, rule)
    title = " ".join(request.POST.get("title", "").split())[:300]
    if problem:
        _notice(request, problem)
        return redirect("my_insights:rule_detail", rule_id=rule.pk)
    if not ids:
        _notice(request, "Tick the rows for the task first.")
        return redirect("my_insights:rule_detail", rule_id=rule.pk)
    if not title:
        _notice(request, "Give the task a title, e.g. Check prices with Beta.")
        return redirect("my_insights:rule_detail", rule_id=rule.pk)
    due_text = request.POST.get("due", "")
    due = _due(due_text)
    if due_text.strip() and due is None:
        _notice(request, "Pick the due date from the calendar.")
        return redirect("my_insights:rule_detail", rule_id=rule.pk)
    task, skipped = playbook.make_task(
        rule,
        ids,
        title,
        " ".join(request.POST.get("assign_to", "").split())[:150],
        due,
        rules.who(request),
    )
    text = ""
    if skipped:
        shown = ", ".join(f"{row_id} (task #{task_id})" for row_id, task_id in skipped[:10])
        text = f"{len(skipped)} row(s) skipped: already in an open task: {shown}."
    if task is None:
        _notice(request, text or "None of the ticked rows is open.")
        return redirect("my_insights:rule_detail", rule_id=rule.pk)
    _notice(request, f"Made task #{task.pk} “{task.title}”. {text}".strip())
    return redirect("my_insights:task_detail", task_id=task.pk)


# ---------- the Tasks list ----------


def _status_of(task: Task, today: date) -> str:
    if task.status == Task.OPEN and task.due_date and task.due_date < today:
        return "overdue"
    return task.status


STATUS_NAMES = {**dict(Task.STATUSES), "overdue": "Overdue"}


def _tasks_table(request) -> RowsTable:
    today = timezone.localdate()
    mine = _my_names(request)
    tasks = Task.objects.select_related("rule").annotate(
        row_count=Count("items"),
        open_count=Count("items", filter=Q(items__status=TaskItem.OPEN)),
        open_amount=Sum("items__flag__amount", filter=Q(items__status=TaskItem.OPEN)),
    )
    rows = [
        {
            "id": task.pk,
            "title": task.title,
            "rule": task.rule.name,
            "rule_id": task.rule_id,
            "assign_to": task.assign_to,
            "status": _status_of(task, today),
            "due": task.due_date,
            "open": task.open_count,
            "rows": task.row_count,
            "amount": task.open_amount,
            "whose": "me" if task.assign_to.strip().casefold() in mine else "other",
        }
        for task in tasks
    ]
    shortcuts = [("All", "whose", "", "Everyone's tasks")]
    if mine:
        shortcuts.append(("Mine", "whose", "me", "Tasks assigned to your login or full name"))
    return RowsTable(
        request.GET,
        rows,
        [
            Column("title", "Task"),
            Column("rule", "Rule", type=CHOICE),
            Column("assign_to", "Assign to", type=CHOICE),
            Column("status", "Status", type=CHOICE, choices=STATUS_NAMES),
            Column("due", "Due", type=DATE),
            Column("open", "Open rows", type=NUMBER),
            Column("rows", "All rows", type=NUMBER),
            Column("amount", "Open amount", type=NUMBER),
            Column("whose", "Mine", type=CHOICE, choices={"me": "Yes", "other": "No"}),
        ],
        table_id="tasks-list",
        base_url=request.path,
        search_fields=("title", "rule", "assign_to"),
        search_placeholder="Find a task, rule or person",
        noun="tasks",
        shortcuts=shortcuts,
        default_per_page=25,
        page_sizes=(25, 50, 100),
    )


def open_task_count() -> int:
    return Task.objects.exclude(status=Task.CLOSED).count()


@require_GET
def tasks_page(request):
    _switched_on()
    workspace, expired = current_workspace(request)
    table = _tasks_table(request)
    context = page_context(
        request,
        workspace,
        expired,
        section="exceptions",
        sub="tasks",
        open_flags=Flag.objects.filter(status=Flag.OPEN).count(),
        table=table,
        has_tasks=Task.objects.exists(),
        open_tasks=open_task_count(),
        done=request.session.pop(NOTICE_KEY, ""),
    )
    return table_response(
        request, table, "my_insights/tasks.html", "my_insights/partials/tasks_table.html", context
    )


# ---------- one task ----------


def _items_table(request, task: Task) -> RowsTable:
    items = list(task.items.select_related("flag"))
    rows = [
        {
            "id": item.pk,
            "row_id": item.flag.row_id,
            "group_value": item.flag.group_value,
            "amount": item.flag.amount,
            "message": item.flag.message,
            "details": item.flag.details,
            "status": item.status,
            "status_name": item.get_status_display(),
            "open": item.status == TaskItem.OPEN,
            "note": (
                f"{item.done_by}, {timezone.localtime(item.done_at):%d-%m-%Y %H:%M}"
                if item.done_at
                else (
                    f"{item.flag.waive_reason} ({item.flag.waived_by})"
                    if item.flag.waive_reason
                    else ""
                )
            ),
        }
        for item in items
    ]
    return RowsTable(
        request.GET,
        rows,
        [
            Column("row_id", "Row id"),
            Column("group_value", "Group"),
            Column("amount", "Amount", type=NUMBER),
            Column("message", "Reason", sortable=False),
            Column("details", "Details", sortable=False),
            Column("status", "Status", type=CHOICE, choices=dict(TaskItem.STATUSES)),
            Column("note", "Done / waived by", sortable=False, filterable=False),
        ],
        table_id="task-items",
        base_url=request.path,
        search_fields=("row_id", "group_value", "message"),
        search_placeholder="Find a row, group or reason",
        noun="rows",
        default_per_page=25,
        page_sizes=(25, 50, 100),
    )


@require_GET
def task_detail(request, task_id: int):
    _switched_on()
    task = get_object_or_404(Task.objects.select_related("rule"), pk=task_id)
    workspace, expired = current_workspace(request)
    table = _items_table(request, task)
    items = list(task.items.select_related("flag"))
    today = timezone.localdate()
    context = page_context(
        request,
        workspace,
        expired,
        section="exceptions",
        task=task,
        table=table,
        status=_status_of(task, today),
        status_name=STATUS_NAMES[_status_of(task, today)],
        counts={
            status: sum(item.status == status for item in items) for status, _ in TaskItem.STATUSES
        },
        message=playbook.fill_template(task, items),
        assignees=assignee_names(),
        done=request.session.pop(NOTICE_KEY, ""),
    )
    return table_response(
        request,
        table,
        "my_insights/task_detail.html",
        "my_insights/partials/task_items.html",
        context,
    )


@require_POST
def task_approve(request, task_id: int):
    _switched_on()
    task = get_object_or_404(Task.objects.select_related("rule"), pk=task_id)
    if playbook.approve(task, rules.who(request)):
        _notice(request, "Approved. The task's rows can be worked now.")
    else:
        _notice(request, "This task is not waiting for approval.")
    return redirect("my_insights:task_detail", task_id=task.pk)


@require_POST
def task_update(request, task_id: int):
    """Rename the task, or change who it's for and when it's due."""
    _switched_on()
    task = get_object_or_404(Task.objects.select_related("rule"), pk=task_id)
    title = " ".join(request.POST.get("title", "").split())[:300]
    if not title:
        _notice(request, "A task needs a title.")
        return redirect("my_insights:task_detail", task_id=task.pk)
    due_text = request.POST.get("due", "")
    due = _due(due_text)
    if due_text.strip() and due is None:
        _notice(request, "Pick the due date from the calendar.")
        return redirect("my_insights:task_detail", task_id=task.pk)
    task.title = title
    task.assign_to = " ".join(request.POST.get("assign_to", "").split())[:150]
    task.due_date = due
    task.save(update_fields=["title", "assign_to", "due_date"])
    by = rules.who(request)
    AuditEntry.objects.create(
        who=by,
        action="task changed",
        rule=task.rule,
        text=f"#{task.pk} {task.title}: for {task.assign_to or 'no one'}, due {due or 'none'}",
    )
    _notice(request, "Task saved.")
    return redirect("my_insights:task_detail", task_id=task.pk)


@require_POST
def task_items(request, task_id: int):
    """Mark the ticked rows done, or waive them with a reason."""
    _switched_on()
    task = get_object_or_404(Task.objects.select_related("rule"), pk=task_id)
    ids = [int(value) for value in request.POST.getlist("item") if value.isdigit()]
    by = rules.who(request)
    if not ids:
        _notice(request, "Tick the rows first.")
    elif request.POST.get("do") == "waive":
        reason = " ".join(request.POST.get("reason", "").split())[:1000]
        if not reason:
            _notice(request, "Give a reason for waiving, e.g. Agreed discount for this customer.")
        else:
            _notice(request, f"Waived {playbook.waive_items(task, ids, reason, by)} row(s).")
    elif task.status == Task.WAITING:
        _notice(request, "This task needs approval before its rows can be marked done.")
    else:
        count = playbook.mark_done(task, ids, by)
        task.refresh_from_db()
        closed = (
            " All rows are handled, so the task is closed." if task.status == Task.CLOSED else ""
        )
        _notice(request, f"Marked {count} row(s) done.{closed}")
    return redirect("my_insights:task_detail", task_id=task.pk)

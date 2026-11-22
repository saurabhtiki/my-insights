"""The Exceptions & Flags tab: saved rules, the rule editor (AI → SQL → preview → save),
one rule's flags with Waive, dataset keys, and Run all."""

import logging
from types import SimpleNamespace

from django.db.models import Count, Q, Sum
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django_datatable import CHOICE, DATE, NUMBER, Column, RowsTable, table_response

from . import conf, rules
from .ai_assist import MAX_NOTES, AiError
from .models import SEVERITIES, AuditEntry, DatasetKey, Flag, Rule, Task
from .rules import MAX_PROMPT, RuleDraft
from .views import home_after_expiry, page_context, rows_table
from .workspace import current_workspace

logger = logging.getLogger(__name__)

NOTICE_KEY = "my_insights_rules_notice"
SEVERITY_NAMES = dict(SEVERITIES)


def _switched_on() -> None:
    if not conf.get("ALLOW_EXCEPTIONS"):
        raise Http404("Exceptions & Flags is switched off on this server.")


def _notice(request, text: str) -> None:
    """A message for the next page (after a redirect), logged first."""
    logger.info("Exceptions notice: %s", text)
    request.session[NOTICE_KEY] = text


def _loaded_names(workspace) -> set[str]:
    return {d.name.casefold() for d in workspace.datasets.values()} if workspace else set()


def _rules_table(request, workspace) -> RowsTable:
    """Every rule with its open flags, amount at risk and whether its data is loaded."""
    loaded = _loaded_names(workspace)
    counted = Rule.objects.annotate(
        open_count=Count("flags", filter=Q(flags__status=Flag.OPEN)),
        at_risk=Sum("flags__amount", filter=Q(flags__status=Flag.OPEN)),
    )
    rows = [
        {
            "id": rule.pk,
            "name": rule.name,
            "active": rule.active,
            "scope": rule.scope,
            "severity": rule.get_severity_display(),
            "severity_key": rule.severity,
            "datasets": ", ".join(rule.datasets),
            "loaded": all(name.casefold() in loaded for name in rule.datasets),
            "status": rule.get_last_status_display(),
            "last_status": rule.last_status,
            "last_message": rule.last_message,
            "open": rule.open_count,
            "at_risk": rule.at_risk,
            "last_run": timezone.localdate(rule.last_run_at) if rule.last_run_at else None,
            "last_run_at": rule.last_run_at,
        }
        for rule in counted
    ]
    return RowsTable(
        request.GET,
        rows,
        [
            Column("name", "Rule"),
            Column("scope", "Scope", type=CHOICE),
            Column("severity", "Severity", type=CHOICE),
            Column("datasets", "Dataset"),
            Column("status", "Status", type=CHOICE),
            Column("open", "Open", type=NUMBER),
            Column("at_risk", "Amount at risk", type=NUMBER),
            Column("last_run", "Last run", type=DATE),
        ],
        table_id="rules-list",
        base_url=request.path,
        search_fields=("name", "scope", "datasets"),
        search_placeholder="Find a rule",
        noun="rules",
        default_per_page=25,
        page_sizes=(25, 50, 100),
    )


@require_GET
def exceptions_page(request):
    _switched_on()
    workspace, expired = current_workspace(request)
    datasets = list(workspace.datasets.values()) if workspace else []
    keys = {key.dataset_name.casefold(): key.columns for key in DatasetKey.objects.order_by("pk")}
    table = _rules_table(request, workspace)
    context = page_context(
        request,
        workspace,
        expired,
        section="exceptions",
        sub="rules",
        open_tasks=Task.objects.exclude(status=Task.CLOSED).count(),
        table=table,
        has_rules=Rule.objects.exists(),
        key_rows=[(d, keys.get(d.name.casefold(), [])) for d in datasets],
        done=request.session.pop(NOTICE_KEY, ""),
        audit=AuditEntry.objects.select_related("rule")[:15],
    )
    return table_response(
        request,
        table,
        "my_insights/exceptions.html",
        "my_insights/partials/rules_table.html",
        context,
    )


def _workspace_with_data(request):
    """(workspace, response): the response sends the user home when nothing is loaded."""
    _switched_on()
    workspace, expired = current_workspace(request)
    if workspace is not None and workspace.datasets:
        return workspace, None
    target = home_after_expiry() if expired else redirect("my_insights:home")
    if request.headers.get("HX-Request") == "true":
        return None, HttpResponse(status=204, headers={"HX-Redirect": target.url})
    return None, target


def _editor_context(request, workspace, draft: RuleDraft | None, **extra) -> dict:
    if "rule" not in extra:  # editing a saved rule: its name, scope and severity
        extra["rule"] = (
            Rule.objects.filter(pk=draft.rule_id).first() if draft and draft.rule_id else None
        )
    return page_context(
        request,
        workspace,
        False,
        section="exceptions",
        draft=draft,
        ai_ready=workspace.ai_settings is not None,
        ai_notes=workspace.ai_notes,
        max_notes=MAX_NOTES,
        max_prompt=MAX_PROMPT,
        severities=SEVERITIES,
        sample_rows=conf.get("AI_SAMPLE_ROWS"),
        no_key=bool(
            draft and draft.dataset_names and not rules.key_columns(draft.dataset_names[0])
        ),
        **_preview_tables(request, draft),
        **extra,
    )


PREVIEW_TABLES = {"flagged": "rule-preview-flagged", "other": "rule-preview-other"}


def _preview_table(request, draft: RuleDraft, which: str) -> RowsTable:
    """The preview's flagged rows ("flagged") or rows not flagged ("other") as a table.
    Its sort / page / search / CSV links go to the editor page with ?draft=…&which=…
    (the table's links are relative to the page), which answers them: see _preview_click."""
    preview = draft.preview
    if which == "flagged":
        columns, records = preview.columns, preview.rows
    else:
        columns, records = preview.other_columns, preview.other_rows
    profiles = [SimpleNamespace(name=name, kind="text") for name in columns]
    params = request.GET.copy()
    params["draft"], params["which"] = draft.key, which
    page = (
        reverse("my_insights:rule_edit", args=[draft.rule_id])
        if draft.rule_id
        else reverse("my_insights:rule_new")
    )
    return rows_table(
        SimpleNamespace(GET=params),
        records,
        profiles,
        PREVIEW_TABLES[which],
        page,
        push_url=False,
        keep=("draft", "which"),
    )


def _preview_tables(request, draft) -> dict:
    if draft is None or draft.preview is None or draft.preview.problem:
        return {}
    other = _preview_table(request, draft, "other") if draft.preview.other_rows else None
    return {"flagged_table": _preview_table(request, draft, "flagged"), "other_table": other}


def _preview_click(request, workspace):
    """A preview table's sort / page / search / CSV click (?draft=…&which=…), or None."""
    which = request.GET.get("which", "")
    if which not in PREVIEW_TABLES or "draft" not in request.GET:
        return None
    with workspace.lock:
        draft = workspace.rule_drafts.get(request.GET["draft"])
    if draft is None or draft.preview is None or draft.preview.problem:
        logger.info("Rule preview %s is no longer in memory", request.GET["draft"])
        raise Http404("This preview is no longer in memory. Ask again.")
    table = _preview_table(request, draft, which)
    template = "my_insights/partials/preview_table.html"
    return table_response(request, table, template, template, {"table": table})


@require_GET
def rule_new(request):
    workspace, response = _workspace_with_data(request)
    if response:
        return response
    if clicked := _preview_click(request, workspace):
        return clicked
    wanted = request.GET.get("dataset", "")
    main = workspace.datasets.get(int(wanted)) if wanted.isdigit() else None
    context = _editor_context(request, workspace, None, main=main, rule=None)
    return render(request, "my_insights/rule_edit.html", context)


@require_GET
def rule_edit(request, rule_id: int):
    workspace, response = _workspace_with_data(request)
    if response:
        return response
    if clicked := _preview_click(request, workspace):
        return clicked
    rule = get_object_or_404(Rule, pk=rule_id)
    draft = rules.new_draft(list(rule.datasets), rule)
    draft.preview = rules.preview(workspace, draft)
    with workspace.lock:
        rules.keep_draft(workspace, draft)
    context = _editor_context(request, workspace, draft, rule=rule, main=None)
    return render(request, "my_insights/rule_edit.html", context)


def _result(request, workspace, draft, problem: str = "", status: int = 200):
    if problem:
        logger.info("Rule editor problem: %s", problem)
    context = _editor_context(request, workspace, draft, problem=problem)
    return render(request, "my_insights/partials/rule_result.html", context, status=status)


def _start_draft(workspace, post) -> tuple[RuleDraft | None, str]:
    """A new draft from the setup form: (draft, problem)."""
    main_id = post.get("main", "")
    main = workspace.datasets.get(int(main_id)) if main_id.isdigit() else None
    if main is None:
        return None, "Pick the main dataset the rule checks."
    names = [main.name]
    for value in post.getlist("also"):
        other = workspace.datasets.get(int(value)) if value.isdigit() else None
        if other is not None and other.name not in names:
            names.append(other.name)
    draft = rules.new_draft(names)
    draft.send_samples = post.get("samples") == "on"
    draft.hidden_columns = post.getlist("hidden")[:300]
    return draft, ""


@require_POST
def rule_ask(request):
    """Ask the AI for a new rule, or refine the draft (field `draft`)."""
    workspace, response = _workspace_with_data(request)
    if response:
        return response
    text = request.POST.get("text", "").strip()
    with workspace.lock:
        if "notes" in request.POST:
            workspace.ai_notes = request.POST["notes"].strip()[:MAX_NOTES]
        draft = workspace.rule_drafts.get(request.POST.get("draft", ""))
    problem = ""
    if draft is None:
        draft, problem = _start_draft(workspace, request.POST)
    if not problem and not text:
        problem = "Describe the exception, e.g. Sale price more than 15% below the item's 3-month average."
    elif not problem and len(text) > MAX_PROMPT:
        problem = f"Keep it under {MAX_PROMPT:,} characters."
    if problem:
        return _result(request, workspace, draft, problem, status=200)
    datasets = rules.find_datasets(workspace, draft.dataset_names)
    try:
        rules.ask(workspace, draft, text, datasets)  # no lock: the AI may take a while
    except AiError as error:
        logger.info("Rule not drafted: %s", error)
        problem = str(error)
    if not problem and not draft.question:
        draft.preview = rules.preview(workspace, draft)
    with workspace.lock:
        rules.keep_draft(workspace, draft)
    return _result(request, workspace, draft, problem)


def _draft_or_gone(request, workspace, key: str):
    with workspace.lock:
        draft = workspace.rule_drafts.get(key)
    if draft is None:
        return None, _result(
            request, workspace, None, "This draft is no longer in memory. Start again."
        )
    return draft, None


@require_POST
def rule_settings(request, key: str):
    """Change the named settings (3 → 6 months) and run the preview again. No AI."""
    workspace, response = _workspace_with_data(request)
    if response:
        return response
    draft, response = _draft_or_gone(request, workspace, key)
    if response:
        return response
    try:
        rules.change_settings(draft, request.POST)
    except AiError as error:
        return _result(request, workspace, draft, str(error))
    draft.preview = rules.preview(workspace, draft)
    return _result(request, workspace, draft)


@require_POST
def rule_save(request, key: str):
    workspace, response = _workspace_with_data(request)
    if response:
        return response
    draft, response = _draft_or_gone(request, workspace, key)
    if response:
        return response
    name = " ".join(request.POST.get("name", "").split())[:200]
    scope = " ".join(request.POST.get("scope", "").split())[:100]
    severity = request.POST.get("severity", "")
    problem = ""
    if not draft.sql or draft.preview is None or draft.preview.problem:
        problem = "Fix the rule first: it must run without a problem before it is saved."
    elif not name:
        problem = "Give the rule a name, e.g. Price below 3-month average."
    elif severity not in SEVERITY_NAMES:
        problem = "Pick a severity: high, medium or low."
    if problem:
        return _result(request, workspace, draft, problem)
    by = rules.who(request)
    try:
        rule = rules.save_rule(draft, name, scope, severity, request.POST.get("active") == "on", by)
    except rules.RuleGone as error:
        return _result(request, workspace, draft, str(error))
    run = rules.run_rule(workspace, rule, by) if rule.active else None
    with workspace.lock:
        workspace.rule_drafts.pop(key, None)
    text = f"Saved “{rule.name}” (version {rule.version})."
    if run is not None:
        text += (
            f" It ran: {run.rows_flagged:,} rows flagged."
            if run.status == Rule.OK
            else f" It ran: {run.message}"
        )
    _notice(request, text)
    url = reverse("my_insights:rule_detail", args=[rule.pk])
    return HttpResponse(status=204, headers={"HX-Redirect": url})


# ---------- one rule ----------


def _flags_table(request, rule) -> RowsTable:
    rows = [
        {
            "id": flag.pk,
            "row_id": flag.row_id,
            "group_value": flag.group_value,
            "amount": flag.amount,
            "message": flag.message,
            "details": flag.details,
            "status": flag.get_status_display(),
            "open": flag.status == Flag.OPEN,
            "waive_note": f"{flag.waive_reason} ({flag.waived_by})" if flag.waive_reason else "",
            "version": flag.version,
        }
        for flag in rule.flags.all()
    ]
    return RowsTable(
        request.GET,
        rows,
        [
            Column("row_id", "Row id"),
            Column("group_value", "Group"),
            Column("amount", "Amount", type=NUMBER),
            Column("message", "Reason", sortable=False),
            Column("status", "Status", type=CHOICE),
            Column("version", "Version", type=NUMBER),
        ],
        table_id="rule-flags",
        base_url=request.path,
        search_fields=("row_id", "group_value", "message"),
        search_placeholder="Find a row, group or reason",
        noun="flagged rows",
        default_per_page=25,
        page_sizes=(25, 50, 100),
    )


@require_GET
def rule_detail(request, rule_id: int):
    from .task_views import playbook_context  # it imports this module

    _switched_on()
    rule = get_object_or_404(Rule, pk=rule_id)
    workspace, expired = current_workspace(request)
    table = _flags_table(request, rule)
    loaded = _loaded_names(workspace)
    context = page_context(
        request,
        workspace,
        expired,
        section="exceptions",
        **playbook_context(rule, workspace),
        task_count=rule.tasks.count(),
        open_task_count=rule.tasks.exclude(status=Task.CLOSED).count(),
        table=table,
        loaded=all(name.casefold() in loaded for name in rule.datasets),
        no_key=not rules.key_columns(rule.main_dataset),
        runs=rule.runs.all()[:10],
        versions=rule.versions.all()[:10],
        done=request.session.pop(NOTICE_KEY, ""),
        counts={
            status: rule.flags.filter(status=status).count()
            for status in (Flag.OPEN, Flag.WAIVED, Flag.CLEARED)
        },
    )
    return table_response(
        request,
        table,
        "my_insights/rule_detail.html",
        "my_insights/partials/rule_flags.html",
        context,
    )


@require_POST
def rule_run(request, rule_id: int):
    _switched_on()
    rule = get_object_or_404(Rule, pk=rule_id)
    workspace, _ = current_workspace(request)
    run = rules.run_rule(workspace, rule, rules.who(request)) if workspace else None
    if run is None:
        _notice(
            request, "Load " + ", ".join(rule.datasets) + " first: the rule runs on loaded data."
        )
    elif run.status == Rule.OK:
        _notice(request, f"Run done: {run.rows_flagged:,} rows flagged.")
    else:
        _notice(request, f"{run.get_status_display()}: {run.message}")
    return redirect("my_insights:rule_detail", rule_id=rule.pk)


@require_POST
def run_all(request):
    _switched_on()
    workspace, _ = current_workspace(request)
    by = rules.who(request)
    runs = []
    if workspace is not None:
        runs = [
            r
            for rule in Rule.objects.filter(active=True)
            if (r := rules.run_rule(workspace, rule, by))
        ]
    if not runs:
        _notice(request, "No active rule has its data loaded, so nothing ran.")
    else:
        flagged = sum(run.rows_flagged for run in runs if run.status == Rule.OK)
        bad = sum(run.status != Rule.OK for run in runs)
        text = f"Ran {len(runs)} rule(s): {flagged:,} rows flagged."
        if bad:
            text += f" {bad} failed or need attention."
        _notice(request, text)
    return redirect("my_insights:exceptions")


@require_POST
def rule_toggle(request, rule_id: int):
    _switched_on()
    rule = get_object_or_404(Rule, pk=rule_id)
    rule.active = not rule.active
    rule.save(update_fields=["active", "updated_at"])
    by = rules.who(request)
    AuditEntry.objects.create(
        who=by, action="turned on" if rule.active else "turned off", rule=rule, text=rule.name
    )
    _notice(request, f"“{rule.name}” is {'on' if rule.active else 'off'}.")
    return redirect("my_insights:rule_detail", rule_id=rule.pk)


@require_POST
def rule_delete(request, rule_id: int):
    _switched_on()
    rule = get_object_or_404(Rule, pk=rule_id)
    AuditEntry.objects.create(
        who=rules.who(request),
        action="deleted",
        text=f"{rule.name}, its {rule.flags.count()} flagged rows and {rule.tasks.count()} tasks",
    )
    logger.info("Rule %s deleted", rule.pk)
    rule.delete()
    _notice(request, f"Deleted “{rule.name}”.")
    return redirect("my_insights:exceptions")


@require_POST
def rule_waive(request, rule_id: int):
    _switched_on()
    rule = get_object_or_404(Rule, pk=rule_id)
    reason = " ".join(request.POST.get("reason", "").split())[:1000]
    ids = [int(value) for value in request.POST.getlist("flag") if value.isdigit()]
    if not ids:
        _notice(request, "Tick the rows to waive first.")
    elif not reason:
        _notice(request, "Give a reason for waiving, e.g. Agreed discount for this customer.")
    else:
        count = rules.waive(rule, ids, reason, rules.who(request))
        _notice(request, f"Waived {count} row(s).")
    return redirect("my_insights:rule_detail", rule_id=rule.pk)


@require_POST
def dataset_key(request):
    """Set the key columns that identify a dataset's rows (its row_id)."""
    _switched_on()
    workspace, _ = current_workspace(request)
    dataset_id = request.POST.get("dataset", "")
    dataset = (
        workspace.datasets.get(int(dataset_id)) if workspace and dataset_id.isdigit() else None
    )
    if dataset is None:
        raise Http404("This dataset is not loaded.")
    names = {column.name for column in dataset.columns}
    columns = [name for name in request.POST.getlist("columns") if name in names][:5]
    renamed = rules.set_key(workspace, dataset, columns, rules.who(request))
    text = f"Rows of “{dataset.name}” are now known by {' + '.join(columns) or 'their row number'}."
    if renamed:
        text += f" {renamed:,} flagged row(s) were matched to the new key; waivers are kept."
    _notice(request, text)
    return redirect("my_insights:exceptions")

"""The Exceptions & Flags tab: saved rules, the rule editor (AI → SQL → preview → save),
one rule's flags with Waive, dataset keys, and Run all."""

import logging
from types import SimpleNamespace

from django.db.models import Count, Q, Sum
from django.http import Http404, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django_datatable import CHOICE, DATE, NUMBER, Column, RowsTable, table_response

from . import checks, conf, mentions, rules
from .ai_assist import MAX_NOTES, AiError
from .checks import check_title
from .models import SEVERITIES, AuditEntry, DatasetKey, Flag, Rule, Task
from .rules import MAX_PROMPT, RuleDraft
from .views import (
    flagged_table,
    home_after_expiry,
    page_context,
    row_data_cells,
    row_data_columns,
    row_data_table_columns,
    rows_table,
)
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
            "check_title": check_title(rule.check_kind),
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
        open_flags=Flag.objects.filter(status=Flag.OPEN).count(),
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
    page = request.POST.get("page") or request.GET.get("page")
    extra.setdefault("check_page", page == "check")
    with workspace.lock:
        extra.setdefault("mention_data", mentions.list_data(workspace))
    return page_context(
        request,
        workspace,
        False,
        section="exceptions",
        draft=draft,
        ai_ready=workspace.ai_settings is not None,
        ai_settings=workspace.ai_settings,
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
        columns, records, kinds = preview.shown_columns, preview.shown_rows, preview.shown_kinds
    else:
        columns, records, kinds = preview.other_columns, preview.other_rows, preview.other_kinds
    profiles = [SimpleNamespace(name=name, kind=kind) for name, kind in zip(columns, kinds)]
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
    if check_title(rule.check_kind):
        from .check_views import rule_edit_check  # it imports this module

        return rule_edit_check(request, workspace, rule)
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


def _start_draft(workspace, post, mentioned) -> tuple[RuleDraft | None, str]:
    """A new draft from the setup form: (draft, problem). The main dataset comes first; the
    other @-mentioned datasets are the ones it may also read."""
    main_id = post.get("main", "")
    main = workspace.datasets.get(int(main_id)) if main_id.isdigit() else None
    if main is None:
        return None, "Pick the main dataset the rule checks."
    names = [main.name]
    names += [other.name for other in mentioned if other.name not in names]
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
        resolved = mentions.resolve(workspace, text)
        # Notes are checked only where they can be fixed (the setup form sends them).
        notes_problem = (
            mentions.resolve(workspace, workspace.ai_notes).problem
            if "notes" in request.POST
            else ""
        )
    problem = ""
    if draft is None:
        draft, problem = _start_draft(workspace, request.POST, resolved.datasets)
    # A refinement may bring in another dataset: kept only once the AI has answered.
    names = draft.dataset_names if draft else []
    names = names + [d.name for d in resolved.datasets if d.name not in names]
    if not problem and resolved.problems:
        problem = f"Fix the @ name: {resolved.problem}"
    elif not problem and notes_problem:
        problem = f"Fix the @ name in the notes: {notes_problem}"
    elif not problem and not text:
        problem = "Describe the exception, e.g. Sale price more than 15% below the item's 3-month average."
    elif not problem and len(text) > MAX_PROMPT:
        problem = f"Keep it under {MAX_PROMPT:,} characters."
    if problem:
        return _result(request, workspace, draft, problem, status=200)
    datasets = rules.find_datasets(workspace, names)
    # A check refined by the AI becomes an SQL rule, but only once the AI sends new SQL:
    # a failure or a question back leaves it as its form.
    kept_form = (draft.check_kind, draft.check_form)
    rules.leave_form(draft)
    try:
        exact = mentions.exact_line(resolved.fields)
        rules.ask(workspace, draft, text, datasets, exact)  # no lock: the AI may take a while
        draft.dataset_names = names
    except AiError as error:
        logger.info("Rule not drafted: %s", error)
        problem = str(error)
    if problem or draft.question:
        draft.check_kind, draft.check_form = kept_form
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
    # Wrong calculation: "Also save as a calculated field" adds the formula to the dataset once;
    # the rule keeps its form unticked, so a later edit never clashes with or re-adds the field
    field_note = checks.save_calc_field(workspace, draft.check_kind, draft.check_form or {})
    if draft.check_kind == "calculation":
        draft.check_form = {**draft.check_form, "save_field": False, "save_name": ""}
    try:
        rule = rules.save_rule(draft, name, scope, severity, request.POST.get("active") == "on", by)
    except rules.RuleGone as error:
        return _result(request, workspace, draft, str(error))
    run = rules.run_rule(workspace, rule, by) if rule.active else None
    with workspace.lock:
        workspace.rule_drafts.pop(key, None)
    text = f"Saved “{rule.name}” (version {rule.version}).{field_note}"
    if run is not None:
        text += (
            f" It ran: {run.rows_flagged:,} rows flagged."
            if run.status == Rule.OK
            else f" It ran: {run.message}"
        )
    _notice(request, text)
    url = reverse("my_insights:rule_detail", args=[rule.pk])
    return HttpResponse(status=204, headers={"HX-Redirect": url})


@require_GET
def flagged_page(request):
    """The Flagged sub-tab: open and waived rows from every rule, most severe first."""
    from .task_views import open_task_count  # it imports this module

    _switched_on()
    workspace, expired = current_workspace(request)
    table = flagged_table(request)
    context = page_context(
        request,
        workspace,
        expired,
        section="exceptions",
        sub="flagged",
        table=table,
        open_tasks=open_task_count(),
        open_flags=Flag.objects.filter(status=Flag.OPEN).count(),
    )
    return table_response(
        request,
        table,
        "my_insights/flagged.html",
        "my_insights/partials/all_flagged_table.html",
        context,
    )


# ---------- one rule ----------


def _flags_table(request, rule, params=None) -> RowsTable:
    """The rule's flagged rows. `params` = the table's search and filters (default: the
    address). table.open_filtered = the open rows passing them, on all pages."""
    flags = list(rule.flags.all())
    data_columns = row_data_columns(flags)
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
            **row_data_cells(flag, data_columns),
        }
        for flag in flags
    ]
    table = RowsTable(
        request.GET if params is None else params,
        rows,
        [
            Column("row_id", "Row id"),
            Column("message", "Reason", sortable=False),
            Column("status", "Status", type=CHOICE),
            *row_data_table_columns(data_columns),
            Column("group_value", "Group"),
            Column("amount", "Amount", type=NUMBER),
            Column("version", "Version", type=NUMBER),
        ],
        table_id="rule-flags",
        freeze_first_column=True,
        base_url=request.path,
        search_fields=("row_id", "group_value", "message", *(key for key, _, _ in data_columns)),
        search_placeholder="Find a row, group or reason",
        noun="flagged rows",
        default_per_page=25,
        page_sizes=(25, 50, 100),
    )
    table.open_filtered = sum(1 for row in table.filtered if row["open"])
    return table


def ticked_flag_ids(request, rule) -> tuple[list[int], str]:
    """(flag ids, problem) for the Waive / Make task form: the ticked boxes, or with select_all
    every open row passing the table's search and filters (filter_query), on all pages. If that
    is no longer the number the user saw and confirmed (select_count), e.g. a run added rows
    meanwhile, nothing is picked and the problem says so."""
    if request.POST.get("select_all") != "1":
        return [int(value) for value in request.POST.getlist("flag") if value.isdigit()], ""
    params = QueryDict(request.POST.get("filter_query", ""))
    ids = [row["id"] for row in _flags_table(request, rule, params).filtered if row["open"]]
    seen = request.POST.get("select_count", "")
    if seen != str(len(ids)):
        problem = (
            f"The rows changed since the page loaded: {len(ids):,} now match, not {seen or '?'}. "
            "Nothing was done. Look at the list again, then tick the header box again."
        )
        logger.info("Rule %s select all refused: %s", rule.pk, problem)
        return [], problem
    return ids, ""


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
    ids, problem = ticked_flag_ids(request, rule)
    if problem:
        _notice(request, problem)
    elif not ids:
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

"""Ready-made checks (phase 12): pick a check, fill in its form, see what it flags, save it as a
rule. No AI is needed. The preview, saving and the rule's page are the rule editor's own
(rule_views); this module only adds the picker, the form and the form-only actions."""

import json
import logging

from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from . import ai_assist, checks, company_lists, rules
from .ai_assist import AiError
from .checks import CHECKS, CheckProblem, grouped_checks
from .models import Rule
from .querying import KIND_WORDS, FieldInfo, kind_class
from .rule_views import (
    _draft_or_gone,
    _editor_context,
    _preview_click,
    _result,
    _workspace_with_data,
)
from .workspace import SqlSpec

logger = logging.getLogger(__name__)


def _dataset_named(workspace, name: str):
    found = rules.find_datasets(workspace, [name]) if name else []
    return found[0] if found else None


def _columns(dataset, wanted: str, calcs: dict | None = None) -> list[str]:
    """The columns a picker offers, then (main dataset) its per-row calculated fields."""
    if dataset is None:
        return []
    kinds = [(column.name, column.kind) for column in dataset.columns]
    kinds += [(calc.name, calc.kind) for calc in (calcs or {}).values()]
    return [name for name, kind in kinds if wanted == "any" or kind_class(kind) == wanted]


def _calcs(main, form: dict) -> dict:
    """The main dataset's calculated fields a check can pick (the rule's own copies win)."""
    if main is None:
        return {}
    return checks.calc_columns(main, checks.read_copies(form.get("calculated") or {}))


def _formula_changes(main, form: dict) -> list[dict]:
    """Fields the rule keeps its own copy of that now differ in the dataset (or are gone)."""
    if main is None:
        return []
    now = {calc.name: calc.formula for calc in main.calculated}
    return [
        {"name": name, "copy": copy, "now": now.get(name)}
        for name, copy in checks.read_copies(form.get("calculated") or {}).items()
        if now.get(name) != copy
    ]


def _fields(workspace, check, form: dict, main, other) -> tuple[list[dict], dict]:
    """Each form box ready for the template, and the Alpine state of the choice boxes
    (show_if hides boxes that don't apply)."""
    calcs = _calcs(main, form)
    state = {}
    every = checks.form_fields(check)
    # a column box that other boxes depend on (show_kind): its value and every column's kind
    tracked = {item.show_kind[0] for item in every if item.show_kind}
    for item in every:
        if item.kind == "choice":
            values = [value for value, _ in item.choices]
            picked = form.get(item.name)
            state[item.name] = picked if picked in values else item.default
        elif item.kind == "tick":
            state[item.name] = bool(form.get(item.name, item.default))
        elif item.name in tracked:
            state[item.name] = str(form.get(item.name) or "")
    if tracked:
        columns = [(c.name, c.kind) for c in (main.columns if main else [])]
        columns += [(calc.name, calc.kind) for calc in calcs.values()]
        state["_kinds"] = {name: kind_class(kind) for name, kind in columns}
    shown = []
    for item in every:
        value = form.get(item.name, item.default)
        view = {"f": item, "value": value, "show": "", "model": item.name in tracked}
        tests = []
        if item.show_if:
            other_name, values = item.show_if
            tests.append(json.dumps(list(values)) + f".includes(v.{other_name})")
        if item.show_kind:
            other_name, kinds = item.show_kind
            tests.append(
                json.dumps(list(kinds)) + f'.includes(v._kinds[v.{other_name}] || "number")'
            )
        view["show"] = " && ".join(tests)
        if item.kind in ("column", "columns"):
            view["options"] = (
                _columns(other, item.columns)
                if item.source == "other"
                else _columns(main, item.columns, calcs)
            )
        elif item.kind == "other_dataset":
            view["options"] = [
                d.name for d in workspace.datasets.values() if main is None or d.name != main.name
            ]
        elif item.kind == "pairs":
            pairs = [p for p in (value or []) if len(p) == 2]
            view["rows"] = (pairs + [["", ""]] * checks.MAX_PAIRS)[: checks.MAX_PAIRS]
            view["left"] = _columns(main, "any", calcs)
            view["right"] = _columns(other, "any")
        elif item.kind == "company_list":
            view["options"] = company_lists.lists_of(item.list_kind)
        elif item.kind == "limit_item":
            view["options"] = company_lists.limit_options()
        elif item.kind == "choice":
            view["value"] = state[item.name]
        elif item.kind == "formula":
            view["saved"] = [(calc.name, calc.formula) for calc in calcs.values()]
        shown.append(view)
    return shown, state


def _filter_config(main, form: dict) -> dict:
    columns = (
        [{"name": column.name, "kind": kind_class(column.kind)} for column in main.columns]
        if main
        else []
    )
    columns += [
        {"name": calc.name, "kind": kind_class(calc.kind), "calc": True}
        for calc in _calcs(main, form).values()
    ]
    names = {column["name"] for column in columns}
    return {
        "columns": columns,
        "ops": {kind: [list(pair) for pair in ops] for kind, ops in checks.filter_ops().items()},
        # a line on a column the dataset doesn't have (it was changed) is dropped
        "rows": [
            row | {"any": checks.is_any_filter(form, row)}
            for row in form.get("filters") or []
            if row.get("column") in names
        ],
    }


def _formula_tools(main, form: dict) -> dict:
    """What the formula box's chips and builders need (as on the query screen): the main
    dataset's columns and per-row calculated fields."""
    from .query_views import KIND_ICONS, _formula_context  # query_views imports many views

    infos = [FieldInfo(c.name, c.kind) for c in (main.columns if main else [])]
    infos += [
        FieldInfo(calc.name, calc.kind, calculated=True, formula=calc.formula)
        for calc in _calcs(main, form).values()
    ]
    rows = [
        {
            "info": info,
            "icon": "ƒ" if info.calculated else KIND_ICONS[info.kind][0],
            "kind_label": KIND_ICONS[info.kind][1],
            "values_only": False,
        }
        for info in infos
    ]
    tools = _formula_context(rows)
    return {"formula_" + key if key == "fields" else key: value for key, value in tools.items()}


def _not_loaded(workspace, rule) -> str:
    """Why a saved rule can't be changed now: its data isn't loaded (else "")."""
    if rule is None or _dataset_named(workspace, rule.main_dataset) is not None:
        return ""
    return f"Load “{rule.main_dataset}” first: the form needs its columns."


def _check_context(request, workspace, check, form, draft=None, rule=None, problem=""):
    blocked = _not_loaded(workspace, rule)
    main = _dataset_named(workspace, str(form.get("dataset", "")))
    if main is None:
        main = next(iter(workspace.datasets.values()))
        if not blocked:  # editing: never move the rule to other data by itself
            form["dataset"] = main.name
    other_field = next((f for f in check.fields if f.kind == "other_dataset"), None)
    other = _dataset_named(workspace, str(form.get(other_field.name, ""))) if other_field else None
    fields, state = _fields(workspace, check, form, main, other)
    tools = _formula_tools(main, form) if any(f.kind == "formula" for f in check.fields) else {}
    return _editor_context(
        request,
        workspace,
        draft,
        rule=rule,
        check=check,
        form=form,
        fields=fields,
        alpine_state=json.dumps(state),
        filter_config=_filter_config(main, form),
        calc_names=set(_calcs(main, form)),
        calculated_json=json.dumps(checks.read_copies(form.get("calculated") or {})),
        formula_changes=_formula_changes(main, form),
        main=main,
        blocked=blocked,
        check_page=True,
        problem=problem,
        **tools,
    )


@require_GET
def rule_check_pick(request):
    """New rule: the ready-made checks (and a way to the AI)."""
    workspace, response = _workspace_with_data(request)
    if response:
        return response
    wanted = request.GET.get("dataset", "")
    main = workspace.datasets.get(int(wanted)) if wanted.isdigit() else None
    context = _editor_context(
        request, workspace, None, rule=None, main=main, check_groups=grouped_checks()
    )
    return render(request, "my_insights/rule_check_pick.html", context)


@require_GET
def rule_check_form(request, kind: str):
    """A check's form. With ?refresh=1 it is drawn again from the values sent (after a
    dataset is changed, so the column boxes offer that dataset's columns)."""
    workspace, response = _workspace_with_data(request)
    if response:
        return response
    if clicked := _preview_click(request, workspace):
        return clicked
    check = CHECKS.get(kind)
    if check is None:
        raise Http404("There is no such check.")
    if request.GET.get("refresh"):
        form = checks.read_form(check, request.GET)
    else:
        wanted = request.GET.get("dataset", "")
        main = workspace.datasets.get(int(wanted)) if wanted.isdigit() else None
        main = main or next(iter(workspace.datasets.values()))
        form = checks.initial_form(check, main.name)
    rule = None
    if request.GET.get("rule", "").isdigit():
        rule = Rule.objects.filter(pk=int(request.GET["rule"])).first()
    context = _check_context(request, workspace, check, form, rule=rule)
    return render(request, "my_insights/rule_check.html", context)


def rule_edit_check(request, workspace, rule: Rule):
    """A saved rule made from a check opens as its form (from rule_views.rule_edit)."""
    check = CHECKS[rule.check_kind]
    draft = rules.new_draft(list(rule.datasets), rule)
    draft.suggested_name = rule.name
    problem = _not_loaded(workspace, rule)
    if not problem:
        draft.preview = rules.preview(workspace, draft)
        with workspace.lock:
            rules.keep_draft(workspace, draft)
    form = dict(rule.check_form)
    form["dataset"] = rule.main_dataset
    context = _check_context(request, workspace, check, form, draft, rule, problem)
    return render(request, "my_insights/rule_check.html", context)


@require_POST
def rule_check_build(request):
    """Write the check's SQL from the form and run it on the loaded data (nothing saved)."""
    workspace, response = _workspace_with_data(request)
    if response:
        return response
    check = CHECKS.get(request.POST.get("kind", ""))
    if check is None:
        return _result(request, workspace, None, "Pick a check from the list.")
    form = checks.read_form(check, request.POST)
    if check.kind == "row" and not form.get("format") and form["filters"]:
        # a page opened before phase 13a: a Row check with only tests is now a Custom filter
        logger.info("Old Row check form with tests only, built as a Custom filter")
        check = CHECKS["custom"]
        form = checks.read_form(check, request.POST)
    rule_id = request.POST.get("rule", "")
    rule = Rule.objects.filter(pk=int(rule_id)).first() if rule_id.isdigit() else None
    if blocked := _not_loaded(workspace, rule):
        return _result(request, workspace, None, blocked)
    with workspace.lock:
        draft = workspace.rule_drafts.get(request.POST.get("draft", ""))
    if draft is None:
        draft = rules.new_draft([])
        if rule is not None:
            draft.rule_id = rule.pk  # editing a saved rule: Save makes a new version
    try:
        built = checks.build(check.kind, form, workspace)
    except CheckProblem as error:
        logger.info("Check %s not built: %s", check.kind, error)
        if not draft.sql:  # nothing to show yet: it is still this check's draft
            draft.check_kind, draft.check_form = check.kind, form
        with workspace.lock:
            rules.keep_draft(workspace, draft)
        return _result(request, workspace, draft, str(error))
    rules.from_check(draft, check.kind, form, built)
    draft.preview = rules.preview(workspace, draft)
    with workspace.lock:
        rules.keep_draft(workspace, draft)
    return _result(request, workspace, draft)


@require_POST
def rule_check_formula(request):
    """The live ✓ / ✗ line under a check's formula box (Wrong calculation): does the formula
    work on each row, and does it give the same kind of value as the column to check?"""
    workspace, response = _workspace_with_data(request)
    if response:
        return response
    check = CHECKS.get(request.POST.get("kind", ""))
    if check is None or not any(f.kind == "formula" for f in check.fields):
        return HttpResponse("")
    form = checks.read_form(check, request.POST)
    if not str(form.get("expected") or "").strip():
        return HttpResponse("")
    try:
        with workspace.lock:
            result = checks.try_expected(workspace, check, form)
    except CheckProblem as error:
        logger.info("Check formula box: %s", error)
        result = {"ok": False, "message": str(error)}
    if result.get("ok"):
        result["kind_word"] = KIND_WORDS.get(result["kind"], result["kind"])
    return render(request, "my_insights/partials/formula_check.html", {"check": result})


@require_POST
def rule_sql(request, key: str):
    """Change the draft's SQL by hand. A check's draft becomes an SQL rule for good."""
    workspace, response = _workspace_with_data(request)
    if response:
        return response
    draft, response = _draft_or_gone(request, workspace, key)
    if response:
        return response
    try:
        rules.set_sql(draft, request.POST.get("sql", ""))
    except AiError as error:
        return _result(request, workspace, draft, str(error))
    draft.preview = rules.preview(workspace, draft)
    return _result(request, workspace, draft)


@require_POST
def rule_open_query(request, key: str):
    """Open a check's result on the SQL query screen, to chart, export or put on a dashboard.
    The SQL is written again with its values in place; nothing is saved."""
    workspace, response = _workspace_with_data(request)
    if response:
        return response
    draft, response = _draft_or_gone(request, workspace, key)
    if response:
        return response
    if not draft.check_kind:
        return _result(request, workspace, draft, "Only a ready-made check opens as a query.")
    try:
        built = checks.build(draft.check_kind, draft.check_form, workspace, for_query=True)
    except CheckProblem as error:
        logger.info("Check not opened as a query: %s", error)
        return _result(request, workspace, draft, str(error))
    tables = {
        name: dataset.dataset_id
        for name in built.datasets
        if (dataset := _dataset_named(workspace, name)) is not None
    }
    spec = SqlSpec(built.sql, tables, built.explanation[:600])
    ai_draft = ai_assist.AiDraft(spec, "", "", built.explanation[:600], built.name)
    with workspace.lock:
        ai_key = ai_assist.keep_draft(workspace, ai_draft)
    url = reverse("my_insights:query_sql") + f"?ai={ai_key}"
    return HttpResponse(status=204, headers={"HX-Redirect": url})

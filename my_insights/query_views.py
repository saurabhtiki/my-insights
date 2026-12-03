"""The query screen: fields → Group by / Values / Filters / Sort boxes → live result table.

Like the link screen, the whole form is posted on every change (htmx) and drawn again by
the server, so the result always matches what the boxes show. A box's + Add menu posts
"add_group:Amount" etc.; ↑ ↓ post "move_up:<key>" / "move_down:<key>".
"""

import copy
import logging
import re
import secrets

import duckdb
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_datatable import CHOICE, DATE, NUMBER, TEXT, YES_NO, Column, RowsTable, table_response

from . import chart_views, charting, conf, query_dataset, querying, sql_query
from .formula import AGGREGATES, FORMULA_KIND, FUNCTIONS
from .query_dataset import QueryDatasetFailed
from .querying import (
    BLANK,
    DATE_PARTS,
    DEFAULT_OP,
    FILTER_OPS,
    NUMBER_FORMATS,
    QueryFailed,
)
from .views import home_after_expiry, page_context, removed_response
from .workspace import (
    FilterItem,
    GroupItem,
    QuerySpec,
    SavedQuery,
    SortItem,
    ValueItem,
    current_workspace,
    is_sql,
)

logger = logging.getLogger(__name__)

MAX_ITEMS = 30  # per box
MAX_DRAFTS = 5  # query screens remembered per user (browser tabs)
MAX_TICK_CHOICES = 100  # a result column with more values gets a text filter instead
RESULT_TABLE_ID = "insights-query-result"
KEY_PATTERN = re.compile(r"[a-z0-9]{1,16}")
KIND_ICONS = {
    "integer": ("#", "Whole number"),
    "number": ("#", "Number"),
    "date": ("📅", "Date"),
    "datetime": ("📅", "Date & time"),
    "boolean": ("✓", "Yes / No"),
    "text": ("Aa", "Text"),
}
SIGNS = [
    ("+", "Add (a date + 30 = 30 days later)"),
    ("-", "Subtract (a date - 7 = 7 days earlier)"),
    ("*", "Multiply"),
    ("/", "Divide (÷ by 0 gives a blank)"),
    ("(", "Open bracket"),
    (")", "Close bracket"),
    ("&", 'Join text, e.g. [City] & " - " & [Branch]'),
    ("=", "Equal"),
    ("<>", "Not equal"),
    (">", "Greater than"),
    ("<", "Less than"),
    (">=", "At least"),
    ("<=", "At most"),
    ("AND", "Both must be true"),
    ("OR", "Either can be true"),
    ("NOT", "The opposite"),
]
GROUP_SIGNS = {"+", "-", "*", "/", "(", ")"}  # the only signs shown for "Per group"
BOTH_FUNCTIONS = {"ROUND", "ABS"}  # shown for "Per row" and "Per group"


def _new_key() -> str:
    return secrets.token_hex(3)


def _number(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------- the screen ----------


@require_http_methods(["GET", "POST"])
def query(request):
    if request.method == "GET" and request.GET.get("draft"):  # a click inside the result table
        return query_table(request, request.GET["draft"])
    if request.method == "GET" and _opens_sql(request):  # SQL queries have their own screen
        return redirect(reverse("my_insights:query_sql") + "?" + request.GET.urlencode())
    workspace, expired = current_workspace(request)
    is_htmx = request.headers.get("HX-Request") == "true"
    if workspace is None or not workspace.datasets:
        target = home_after_expiry() if expired else redirect("my_insights:home")
        if is_htmx:
            return HttpResponse(status=204, headers={"HX-Redirect": target.url})
        return target
    draft_id = (request.POST.get("draft") or "").strip()
    if not KEY_PATTERN.fullmatch(draft_id):
        draft_id = secrets.token_hex(8)

    with workspace.lock:
        formula = {"open": False, "problem": "", "name": "", "text": "", "original": "", "mode": ""}
        name_problem = ""
        chart_problem = ""
        notice = ""
        params = request.POST if request.method == "POST" else request.GET
        tab = "chart" if params.get("tab") == "chart" else "table"
        chart_id = _number(params.get("chart_id") or params.get("chart")) or None
        chart_name = " ".join(params.get("chart_name", "").split())
        if request.method == "POST":
            spec, name, query_id, action = _read_form(request.POST, workspace)
            chart = chart_views.read_chart_form(request.POST)
            dataset = workspace.datasets[spec.dataset_id]
            if action == "save_formula":
                formula = _formula_form(request.POST)
                problem = querying.save_formula(
                    workspace,
                    dataset,
                    formula["name"],
                    formula["text"],
                    formula["original"],
                    formula["mode"],
                )
                if problem:
                    formula |= {"open": True, "problem": problem}
                else:
                    notice = f"Saved calculated field “{formula['name']}”." + _rules_note(
                        dataset, formula["original"] or formula["name"]
                    )
                    if formula["original"] and formula["original"] != formula["name"]:
                        querying.rename_in_spec(spec, formula["original"], formula["name"])
            elif action.startswith("remove_formula:"):
                removed = action.partition(":")[2]
                dataset.calculated = [c for c in dataset.calculated if c.name != removed]
                notice = f"Removed calculated field “{removed}”."
        else:
            spec, name, query_id = _start_spec(request.GET, workspace)
            chart = None
            opened = workspace.charts.get(chart_id) if chart_id else None
            if opened is not None and workspace.chart_query(opened) is not None:
                chart_spec = workspace.chart_query(opened)
                if chart_spec.dataset_id in workspace.datasets:
                    spec, chart = copy.deepcopy(chart_spec), copy.deepcopy(opened.spec)
                    query_id, chart_name, tab = opened.query_id, opened.name, "chart"
                    saved_query = workspace.queries.get(query_id) if query_id else None
                    name = saved_query.name if saved_query else ""
            elif chart_id:
                chart_id = None  # removed meanwhile: a new chart
            dataset = workspace.datasets[spec.dataset_id]
            action = ""

        if action in ("tab:chart", "tab:table"):
            tab = action.partition(":")[2]
        catalog = querying.field_catalog(dataset)  # built once per request: it reads formulas
        if action and not action.startswith(("save_formula", "remove_formula:", "tab:")):
            _apply_action(spec, action, catalog)
        plan = querying.plan_query(spec, dataset, catalog=catalog)
        _remember_draft(workspace, draft_id, spec)
        result, table = None, None
        if plan.ok:
            try:
                result = querying.run_query(workspace.connection, plan, spec.top_n)
            except QueryFailed as error:
                plan.problems.append(str(error))
            else:
                plan.notes += result.notes
                rows = table_rows(result)
                workspace.query_result_cache = (draft_id, copy.deepcopy(spec), result.columns, rows)
                table = _result_table(request, result.columns, rows, draft_id)
        suggested_name = querying.default_name(spec, dataset, catalog)

        # The chart draws the plain answer: an Across field is one more group (its colours).
        # Its rows are the cells already fetched for the table (same Top N and total filters).
        chart_spec, chart_plan = spec, plan
        chart_rows = result.rows if result is not None else []
        if plan.across is not None:
            chart_spec = querying.long_spec(spec)
            chart_plan = querying.plan_query(chart_spec, dataset, catalog=catalog)  # columns
            chart_rows = result.long_rows if result is not None else []
        if chart is None:  # the Chart tab not used yet: pick fields from the query
            chart = charting.default_chart(chart_spec, chart_plan)
        built = None
        if result is not None and (tab == "chart" or action == "save_chart"):
            built = charting.build_chart(chart, chart_spec, chart_plan, chart_rows)
            if result.truncated:
                built.notes.insert(
                    0,
                    f"The answer has more than {querying.row_cap():,} rows, so the chart uses "
                    "only the first ones and its totals may be short. Add a filter or group by "
                    "fewer fields.",
                )
            if built.problems:
                logger.info("Chart problems shown: %s", built.problems)
        elif tab == "chart":
            built = charting.ChartResult()
        suggested_chart = chart_views.suggested_chart_name(chart, name or suggested_name)

        if action == "save_chart":
            final_name = chart_name or suggested_chart
            ignore = chart_id if chart_id in workspace.charts else None
            chart_problem = chart_views.chart_name_error(workspace, final_name, ignore_id=ignore)
            if not chart_problem and (plan.problems or built is None or built.problems):
                chart_problem = "Fix the problems shown before saving the chart."
            if not chart_problem:
                saved_chart, note = chart_views.save_chart(
                    workspace,
                    chart_id,
                    query_id,
                    final_name,
                    chart,
                    spec,
                    charting.names_of(chart_spec, chart_plan),
                )
                url = reverse("my_insights:query") + f"?chart={saved_chart.chart_id}&saved=chart"
                if note:
                    url += "&own=1"
                if is_htmx:
                    return HttpResponse(
                        status=204, headers={"HX-Redirect": url, "HX-Trigger": "query-saved"}
                    )
                return redirect(url)
            logger.info("Chart not saved: %s", chart_problem)
            tab = "chart"

        if action == "save":
            final_name = name or suggested_name
            saved = workspace.queries.get(query_id) if query_id else None
            name_problem = querying.query_name_error(
                workspace, final_name, ignore_id=saved.query_id if saved else None
            )
            if not name_problem and plan.problems:
                name_problem = "Fix the problems above before saving."
            if (
                not name_problem
                and saved is not None
                and spec.dataset_id in workspace.built_on_query(saved.query_id)
            ):
                name_problem = (
                    f"“{dataset.name}” is made from this query, so the query can't ask about "
                    "it. Pick another dataset."
                )
            if not name_problem:
                if saved is None:
                    saved = SavedQuery(workspace.new_query_id(), final_name, copy.deepcopy(spec))
                    workspace.queries[saved.query_id] = saved
                else:
                    saved.name, saved.spec = final_name, copy.deepcopy(spec)
                logger.info("Query %s saved", saved.query_id)
                stale = query_dataset.refresh_from_query(workspace, saved.query_id)
                for problem in stale:
                    logger.warning("Query %s saved; %s", saved.query_id, problem)
                open_chart = workspace.charts.get(chart_id) if chart_id else None
                if open_chart is not None and open_chart.query_id in (None, saved.query_id):
                    # The chart on screen now follows the query just saved (and its boxes).
                    open_chart.query_id, open_chart.own_query = saved.query_id, None
                url = reverse("my_insights:query") + f"?open={saved.query_id}&saved=1"
                if chart_id in workspace.charts:
                    url = reverse("my_insights:query") + f"?chart={chart_id}&saved=1"
                if stale:
                    url += "&stale=1"
                if is_htmx:
                    return HttpResponse(
                        status=204, headers={"HX-Redirect": url, "HX-Trigger": "query-saved"}
                    )
                return redirect(url)
            logger.info("Query name refused: %s", name_problem)
        if plan.problems:
            logger.info("Query problems shown: %s", plan.problems)
        saved = workspace.queries.get(query_id) if query_id else None
        # Not saved = differs from the saved copy. Just switching tabs or sorting changes nothing.
        dirty = request.method == "POST" and (
            saved is None or spec != saved.spec or bool(name and name != saved.name)
        )

        context = page_context(
            request,
            workspace,
            False,
            step="query",
            **_screen_context(workspace, dataset, spec, catalog, plan, result, table, query_id),
            **chart_views.chart_context(
                workspace, chart, chart_spec, chart_plan, built, chart_id, chart_name, query_id
            ),
            tab=tab,
            # Until a chart setting is changed (or the chart saved), it keeps following the
            # query: e.g. a 2nd Group by field becomes the colours.
            chart_touched=request.POST.get("chart_touched") == "1" or chart_id in workspace.charts,
            chart_problem=chart_problem,
            suggested_chart=suggested_chart,
            draft_id=draft_id,
            query_id=query_id,
            saved=saved,
            name=name,
            suggested_name=suggested_name,
            name_problem=name_problem,
            notice=notice or _saved_notice(request.GET),
            problem_notice=_take_notice(workspace),
            dirty=dirty,
            formula=formula,
        )
    if is_htmx:
        return render(request, "my_insights/partials/query_screen.html", context)
    return render(request, "my_insights/query.html", context)


def _opens_sql(request) -> bool:
    """Does this address open an SQL query, an SQL chart or an AI draft (always SQL)?"""
    if request.GET.get("ai") or request.GET.get("sql"):
        return True
    workspace, _ = current_workspace(request)
    if workspace is None:
        return False
    with workspace.lock:
        saved = workspace.queries.get(_number(request.GET.get("open")))
        chart = workspace.charts.get(_number(request.GET.get("chart")))
        spec = saved.spec if saved else workspace.chart_query(chart) if chart else None
        return is_sql(spec)


def _take_notice(workspace) -> str:
    """A problem from the last request that redirected here (shown once)."""
    text, workspace.notice = workspace.notice, ""
    return text


def _saved_notice(params) -> str:
    if params.get("saved") == "chart":
        if params.get("own") == "1":
            return (
                "Chart saved. The query had changes that were not saved, so this chart keeps "
                "its own copy of them."
            )
        return "Chart saved."
    if params.get("stale") == "1":
        return (
            "Saved. The dataset made from this query could not be updated (e.g. the answer "
            "now has too many rows), so it still has the old answer."
        )
    if params.get("made") == "1":
        return (
            "Made a dataset from this query's answer. It is updated each time you save the query."
        )
    return "Saved." if params.get("saved") == "1" else ""


def _start_spec(params, workspace) -> tuple[QuerySpec, str, int | None]:
    saved = workspace.queries.get(_number(params.get("open")))
    if saved is not None and saved.spec.dataset_id in workspace.datasets:
        return copy.deepcopy(saved.spec), saved.name, saved.query_id
    dataset_id = _number(params.get("dataset"))
    if dataset_id not in workspace.datasets:
        dataset_id = next(iter(workspace.datasets))
    return QuerySpec(dataset_id=dataset_id), "", None


def _keys(data, name: str) -> list[str]:
    seen = []
    for key in data.getlist(name)[:MAX_ITEMS]:
        if KEY_PATTERN.fullmatch(key) and key not in seen:
            seen.append(key)
    return seen


def _read_form(data, workspace) -> tuple[QuerySpec, str, int | None, str]:
    """The posted form → a QuerySpec, with the clicked button's change still to apply."""
    dataset_id = _number(data.get("dataset"))
    if dataset_id not in workspace.datasets:
        dataset_id = next(iter(workspace.datasets))
    spec = QuerySpec(dataset_id=dataset_id)
    query_id = _number(data.get("query_id")) or None
    if dataset_id != _number(data.get("previous_dataset"), dataset_id):
        name = " ".join(data.get("name", "").split())
        return spec, name, query_id, ""  # another dataset: start with empty boxes
    for key in _keys(data, "groups"):
        spec.groups.append(
            GroupItem(key, data.get(f"{key}_column", ""), data.get(f"{key}_part", ""))
        )
    for key in _keys(data, "values"):
        spec.values.append(
            ValueItem(
                key,
                data.get(f"{key}_column", ""),
                data.get(f"{key}_agg", ""),
                " ".join(data.get(f"{key}_label", "").split())[:100],
                data.get(f"{key}_format", ""),
            )
        )
    for key in _keys(data, "filters"):
        op = data.get(f"{key}_op", "")
        if op in ("in", "not_in"):
            values = list(dict.fromkeys(data.getlist(f"{key}_values")))[: querying.MAX_TICK_VALUES]
        else:
            values = [data.get(f"{key}_a", ""), data.get(f"{key}_b", "")]
        spec.filters.append(
            FilterItem(
                key,
                data.get(f"{key}_column", ""),
                data.get(f"{key}_value_key", ""),
                op,
                [value[:200] for value in values],
                any_of=data.get(f"{key}_any") == "1",
            )
        )
    across = _keys(data, "across")[:1]
    if across:
        key = across[0]
        spec.across = GroupItem(key, data.get(f"{key}_column", ""), data.get(f"{key}_part", ""))
    for key in _keys(data, "sorts"):
        spec.sorts.append(
            SortItem(key, data.get(f"{key}_target", ""), data.get(f"{key}_desc") == "1")
        )
    top_n = _number(data.get("top_n"))
    spec.top_n = top_n if 0 < top_n <= querying.row_cap() else None
    name = " ".join(data.get("name", "").split())
    action = data.get("action") or ""
    return spec, name, query_id, action


def _function_mode(name: str) -> str:
    if name in BOTH_FUNCTIONS:
        return "both"
    return "group" if name in AGGREGATES else "row"


def _formula_form(data) -> dict:
    return {
        "name": " ".join(data.get("formula_name", "").split()),
        "text": data.get("formula_text", "").strip(),
        "original": data.get("formula_original", ""),
        "mode": mode if (mode := data.get("formula_mode", "")) in querying.FORMULA_MODES else "",
        "open": False,
        "problem": "",
    }


def _apply_action(spec: QuerySpec, action: str, catalog: dict) -> None:
    kind, _, target = action.partition(":")
    info = catalog.get(target)
    if kind == "add_group" and info and not info.is_total and len(spec.groups) < MAX_ITEMS:
        part = "month" if info.kind_class == "date" else ""
        if not any(g.column == target and g.date_part == part for g in spec.groups):
            spec.groups.append(GroupItem(_new_key(), target, part))
    elif kind == "add_value" and len(spec.values) < MAX_ITEMS:
        if target == "*":
            spec.values.append(ValueItem(_new_key(), "*", "rows"))
        elif info:
            spec.values.append(ValueItem(_new_key(), target, querying.default_aggregation(info)))
    elif kind == "add_across" and info and not info.is_total:
        part = "month" if info.kind_class == "date" else ""
        spec.across = GroupItem(_new_key(), target, part)  # only one: it replaces the last
    elif kind in ("add_filter", "add_any_filter") and info and not info.is_total:
        if len(spec.filters) < MAX_ITEMS:
            spec.filters.append(
                FilterItem(
                    _new_key(), target, "", DEFAULT_OP[info.kind_class], any_of=kind != "add_filter"
                )
            )
    elif kind in ("add_total_filter", "add_any_total_filter"):
        if any(v.key == target for v in spec.values) and len(spec.filters) < MAX_ITEMS:
            spec.filters.append(
                FilterItem(
                    _new_key(), "", target, DEFAULT_OP["total"], any_of=kind != "add_total_filter"
                )
            )
    elif kind == "move_filter":  # between "All of these" and "Any one of these"
        for item in spec.filters:
            if item.key == target:
                item.any_of = not item.any_of
    elif kind == "add_sort" and len(spec.sorts) < MAX_ITEMS:
        is_value = any(v.key == target for v in spec.values)
        known = is_value or any(g.key == target for g in spec.groups)
        if known and not any(s.target == target for s in spec.sorts):
            spec.sorts.append(SortItem(_new_key(), target, descending=is_value))
    elif kind == "remove":
        spec.groups = [g for g in spec.groups if g.key != target]
        spec.values = [v for v in spec.values if v.key != target]
        spec.filters = [f for f in spec.filters if f.key != target and f.value_key != target]
        spec.sorts = [s for s in spec.sorts if s.key != target and s.target != target]
        if spec.across is not None and spec.across.key == target:
            spec.across = None
    elif kind in ("move_up", "move_down"):
        _move(spec, target, -1 if kind == "move_up" else 1)
    elif kind == "clear_filter":  # keep the filter, empty what it tests (ticks, text, dates)
        for item in spec.filters:
            if item.key == target:
                item.values = []
    elif kind == "clear":
        spec.groups, spec.values, spec.filters, spec.sorts, spec.top_n = [], [], [], [], None
        spec.across = None


def _move(spec: QuerySpec, key: str, step: int) -> None:
    """Swap an item with its neighbour in its own box (↑ = -1, ↓ = +1). A filter moves
    only among the filters of its own box ("All of these" or "Any one of these")."""
    for items in (spec.groups, spec.values, spec.sorts):
        positions = [index for index, item in enumerate(items) if item.key == key]
        if positions:
            _swap(items, list(range(len(items))), positions[0], step)
            return
    found = next((item for item in spec.filters if item.key == key), None)
    if found is not None:
        same_box = [i for i, item in enumerate(spec.filters) if item.any_of == found.any_of]
        _swap(spec.filters, same_box, spec.filters.index(found), step)


def _swap(items: list, box: list[int], index: int, step: int) -> None:
    """Swap items[index] with the next (or previous) item whose index is in `box`."""
    place = box.index(index) + step
    if 0 <= place < len(box):
        other = box[place]
        items[index], items[other] = items[other], items[index]


def _remember_draft(workspace, draft_id: str, spec: QuerySpec) -> None:
    drafts = workspace.query_drafts
    drafts.pop(draft_id, None)
    drafts[draft_id] = copy.deepcopy(spec)  # newest last
    while len(drafts) > MAX_DRAFTS:
        drafts.pop(next(iter(drafts)))


# ---------- what the template shows ----------


def _field_rows(workspace, dataset, catalog) -> list[dict]:
    copies = _rule_copies(dataset) if any(i.calculated for i in catalog.values()) else {}
    return [
        {
            "info": info,
            "icon": "ƒ" if info.calculated else KIND_ICONS[info.kind][0],
            "kind_label": KIND_ICONS[info.kind][1],
            "values_only": info.is_total,
            "remove_confirm": _formula_remove_confirm(
                workspace, dataset, info.name, copies.get(info.name, [])
            )
            if info.calculated
            else "",
        }
        for info in catalog.values()
    ]


def _rule_copies(dataset) -> dict[str, list[str]]:
    """{calculated field: [rule names]}: rules that keep their own copy of a field."""
    if not conf.get("ALLOW_EXCEPTIONS"):
        return {}
    from .rules import rules_with_copies  # rules → ai_assist → … ; kept lazy

    return rules_with_copies(dataset.name)


def _rules_note(dataset, name: str) -> str:
    """Said after a field is changed: rules keep their own copy, so they don't change."""
    rule_names = _rule_copies(dataset).get(name, [])
    if not rule_names:
        return ""
    return (
        " These rules keep their own copy and won't change: "
        + ", ".join(f"“{rule}”" for rule in rule_names)
        + ". Open a rule and press “Use the new formula” to update it."
    )


def _formula_context(fields: list[dict]) -> dict:
    """What the calculated-field box (formula_box.html) needs besides the dataset."""
    return {
        "fields": fields,
        # (name, help, which switch shows it: "row", "group" or "both")
        "functions": [
            (name, help_text, _function_mode(name)) for name, help_text in FUNCTIONS.items()
        ],
        "signs": [(sign, help_text, sign in GROUP_SIGNS) for sign, help_text in SIGNS],
        # the IF builder offers tests that suit each field: "contains" for text, "before" for dates…
        "field_kinds": {
            f["info"].name: FORMULA_KIND.get(f["info"].kind, "text")
            for f in fields
            if not f["info"].error and not f["values_only"]
        },
    }


def _screen_context(workspace, dataset, spec, catalog, plan, result, table, query_id) -> dict:
    fields = _field_rows(workspace, dataset, catalog)
    group_targets = [(g.key, querying.group_label(g, catalog)) for g in spec.groups]
    value_targets = [(v.key, querying.value_label(v, catalog)) for v in spec.values]
    labels = dict(group_targets + value_targets)
    value_keys = {v.key for v in spec.values}

    groups = []
    for item in spec.groups:
        info = catalog.get(item.column)
        groups.append(
            {
                "item": item,
                "info": info,
                "parts": [(key, label) for key, (label, _) in DATE_PARTS.items()]
                if info and info.kind_class == "date"
                else [],
            }
        )
    values = []
    for item in spec.values:
        info = catalog.get(item.column)
        values.append(
            {
                "item": item,
                "info": info,
                "aggregations": querying.aggregations_for(info, item.agg)
                if info and not info.is_total
                else [],
                "default_label": querying.value_label(
                    ValueItem(item.key, item.column, item.agg), catalog
                ),
                "number_result": querying.kind_class(querying.value_kind(item, info)) == "number",
            }
        )
    filters = []
    for item in spec.filters:
        info = None if item.value_key else catalog.get(item.column)
        kind = "total" if item.value_key else (info.kind_class if info and not info.error else "")
        view = {
            "item": item,
            "info": info,
            "kind": kind,
            "ops": FILTER_OPS.get(kind, []),
            "label": labels.get(item.value_key, "") if item.value_key else item.column,
            "a": item.values[0] if item.values else "",
            "b": item.values[1] if len(item.values) > 1 else "",
        }
        if kind == "text" and item.op in ("in", "not_in"):
            # Only the ticked values here; the full list loads when the tick list is opened.
            view["choices"] = [
                (value, "(blank)" if value == BLANK else value, None, True) for value in item.values
            ]
            view["picked_count"] = len(item.values)
        filters.append(view)
    sorts = [
        {"item": s, "label": labels.get(s.target, "?"), "is_value": s.target in value_keys}
        for s in spec.sorts
    ]
    sorted_targets = {s.target for s in spec.sorts}
    totals = []
    if result and result.totals is not None:
        for column in result.columns:
            if column.is_value and column.key in result.totals:
                totals.append(
                    (column.label, querying.format_value(result.totals[column.key], column))
                )
    across = None
    if spec.across is not None:
        info = catalog.get(spec.across.column)
        across = {
            "item": spec.across,
            "info": info,
            "parts": [(key, label) for key, (label, _) in DATE_PARTS.items()]
            if info and info.kind_class == "date"
            else [],
        }
    hidden = workspace.built_on_query(query_id) if query_id else set()
    return _formula_context(fields) | {
        "dataset": dataset,
        "calculated_fields": [f for f in fields if f["info"].calculated],
        "spec": spec,
        "groups": groups,
        "across": across,
        "values": values,
        "filters": [f for f in filters if not f["item"].any_of],
        "any_filters": [f for f in filters if f["item"].any_of],
        "query_datasets": [
            d for d in workspace.datasets.values() if query_id and d.query_id == query_id
        ],
        "sorts": sorts,
        "sort_options": [t for t in group_targets + value_targets if t[0] not in sorted_targets],
        "value_targets": value_targets,
        "plan": plan,
        "result": result,
        "table": table,
        "totals": totals,
        "row_count": len(result.rows) if result else 0,
        "row_cap": querying.row_cap(),
        "number_formats": NUMBER_FORMATS,
        # not the datasets made from this query: it can't ask about its own answer
        "all_datasets": [d for d in workspace.datasets.values() if d.dataset_id not in hidden],
        "blank": BLANK,
    }


def _formula_remove_confirm(workspace, dataset, name: str, rule_names=()) -> str:
    text = f"Remove the calculated field “{name}”?"
    if rule_names:
        text += (
            " These rules keep their own copy and keep working: "
            + ", ".join(f"“{rule}”" for rule in rule_names)
            + "."
        )
    queries = querying.queries_using(workspace, dataset, name)
    if queries:
        text += (
            " Saved queries using it will show a problem: "
            + ", ".join(f"“{q.name}”" for q in queries)
            + "."
        )
    charts = [
        chart.name
        for chart in workspace.charts.values()
        if chart.own_query
        and chart.own_query.dataset_id == dataset.dataset_id
        and any(item.column == name for item in querying.spec_items(chart.own_query))
    ]
    if charts:
        text += " Charts using it will show a problem: " + ", ".join(f"“{c}”" for c in charts) + "."
    formulas = querying.formulas_using(dataset, name)
    if formulas:
        text += (
            " These fields use it and will stop working: "
            + ", ".join(f"“{f}”" for f in formulas)
            + "."
        )
    return text


def _tick_choices(workspace, dataset, column: str, picked: list[str], search: str = ""):
    """(value, label, rows, ticked) for an "is one of" list: ticked ones first."""
    try:
        options = querying.value_choices(workspace.connection, dataset, column, search)
    except duckdb.Error:
        logger.exception("Could not list the values of %s", column)
        options = []
    picked_set = set(picked)
    listed = {value for value, _, _ in options}
    extra = [
        (value, "(blank)" if value == BLANK else value, None, True)
        for value in picked
        if value not in listed
    ]
    ordered = [(v, label, rows, v in picked_set) for v, label, rows in options]
    ordered.sort(key=lambda option: not option[3])  # ticked first, else most common first
    return extra + ordered


def table_rows(result) -> list[dict]:
    """Result rows with each cell's shown text added ("t" + key), formatted once."""
    rows = []
    for record in result.rows:
        row = dict(record)
        for column in result.columns:
            row["t" + column.key] = querying.format_value(record[column.key], column)
        rows.append(row)
    return rows


def _result_table(request, result_columns, rows: list[dict], draft_id: str) -> RowsTable:
    # The package builds its sort / page links as "?sort=…", so they go to the page's own
    # address (the query screen). Every link carries the draft, and query() hands those
    # clicks to query_table(), e.g. /query/?dataset=1 + "?draft=ab12&sort=g0".
    params = request.GET.copy()
    params["draft"] = draft_id
    return RowsTable(
        params,
        rows,
        table_columns(result_columns, rows),
        table_id=RESULT_TABLE_ID,
        base_url=reverse("my_insights:query_table", args=[draft_id]),
        keep=("draft",),
        push_url=False,
        search_fields=tuple("t" + column.key for column in result_columns),
        search_placeholder="Search the result",
        noun="rows",
        default_per_page=25,
        page_sizes=(25, 50, 100, 200),
        column_toggle=True,
    )


def table_columns(result_columns, rows: list[dict]) -> list[Column]:
    """The table's columns for a query result: each with the right filter (dates, ticks…)."""
    columns = []
    for column in result_columns:
        if column.is_value:
            kind = querying.kind_class(column.kind)
            table_type = NUMBER if kind == "number" else DATE if kind == "date" else TEXT
            columns.append(Column(column.key, column.label, type=table_type))
        elif column.date_part == "day" or (column.kind == "date" and not column.date_part):
            columns.append(Column(column.key, column.label, type=DATE))
        elif column.date_part:
            choices = {
                str(r[column.key]): r["t" + column.key] for r in rows if r[column.key] is not None
            }
            columns.append(Column(column.key, column.label, type=CHOICE, choices=choices))
        elif column.kind == "boolean":
            columns.append(Column(column.key, column.label, type=CHOICE, choices=YES_NO))
        elif querying.kind_class(column.kind) == "number":
            columns.append(Column(column.key, column.label, type=NUMBER))
        elif len({row[column.key] for row in rows}) <= MAX_TICK_CHOICES:
            columns.append(Column(column.key, column.label, type=CHOICE))
        else:  # many different values: a "contains" box, not a huge tick list
            columns.append(Column(column.key, column.label, type=TEXT))
    return columns


# ---------- small endpoints ----------


@require_GET
def query_table(request, draft_id: str):
    """Sort / filter / page clicks inside the result table."""
    workspace, _ = current_workspace(request)
    spec = workspace.query_drafts.get(draft_id) if workspace else None
    expired = (
        '<p class="text-sm text-base-content/60">The result has expired. '
        "Change any setting above to see it again.</p>"
    )
    if spec is None or spec.dataset_id not in workspace.datasets:
        return HttpResponse(expired)
    with workspace.lock:
        cache = workspace.query_result_cache
        if cache and cache[0] == draft_id and cache[1] == spec:  # the rows just shown
            columns, rows = cache[2], cache[3]
        else:
            dataset = workspace.datasets[spec.dataset_id]
            plan = sql_query.plan_any(workspace, copy.deepcopy(spec), dataset)
            if not plan.ok:
                return HttpResponse(expired)
            try:
                result = querying.run_query(
                    workspace.connection, plan, getattr(spec, "top_n", None)
                )
            except QueryFailed as error:
                return HttpResponse(format_html('<p class="text-sm text-error">{}</p>', error))
            columns, rows = result.columns, table_rows(result)
        table = _result_table(request, columns, rows, draft_id)
    return table_response(
        request,
        table,
        "my_insights/partials/query_result.html",
        "my_insights/partials/query_result.html",
        {"table": table},
    )


@require_POST
def formula_check(request):
    """The live ✓ / ✗ line under the formula box."""
    workspace, _ = current_workspace(request)
    dataset = workspace.datasets.get(_number(request.POST.get("dataset"))) if workspace else None
    form = _formula_form(request.POST)
    check = None
    if dataset is not None and form["text"]:
        with workspace.lock:
            check = querying.check_formula(
                workspace.connection,
                dataset,
                form["name"],
                form["text"],
                form["original"],
                form["mode"],
            )
    return render(request, "my_insights/partials/formula_check.html", {"check": check})


@require_http_methods(["GET", "POST"])
def dataset_fields(request, dataset_id: int):
    """The Calculated fields popup of a dataset (on its card and its page): list, add, change,
    remove. The fields belong to the dataset, so every query and check on it can use them."""
    workspace, expired = current_workspace(request)
    dataset = workspace.datasets.get(dataset_id) if workspace else None
    is_htmx = request.headers.get("HX-Request") == "true"
    if dataset is None:
        target = home_after_expiry() if expired else redirect("my_insights:home")
        return HttpResponse(status=204, headers={"HX-Redirect": target.url}) if is_htmx else target
    if not is_htmx:  # opened as a page (a new tab): the popup lives on the dataset page
        return redirect("my_insights:dataset", dataset_id=dataset_id)
    formula = {"open": False, "problem": "", "name": "", "text": "", "original": "", "mode": ""}
    notice = ""
    with workspace.lock:
        action = request.POST.get("action", "") if request.method == "POST" else ""
        if action == "save_formula":
            formula = _formula_form(request.POST)
            problem = querying.save_formula(
                workspace,
                dataset,
                formula["name"],
                formula["text"],
                formula["original"],
                formula["mode"],
            )
            if problem:
                formula |= {"open": True, "problem": problem}
            else:
                notice = f"Saved calculated field “{formula['name']}”." + _rules_note(
                    dataset, formula["original"] or formula["name"]
                )
                formula = {**formula, "name": "", "text": "", "original": "", "mode": ""}
        elif action.startswith("remove_formula:"):
            removed = action.partition(":")[2]
            if any(c.name == removed for c in dataset.calculated):
                dataset.calculated = [c for c in dataset.calculated if c.name != removed]
                notice = f"Removed calculated field “{removed}”."
                logger.info("Calculated field removed from %s", dataset.name)
        catalog = querying.field_catalog(dataset)
        fields = _field_rows(workspace, dataset, catalog)
    context = _formula_context(fields) | {
        "dataset": dataset,
        "formula": formula,
        "notice": notice,
        "calculated": [f for f in fields if f["info"].calculated],
    }
    response = render(request, "my_insights/partials/fields_dialog.html", context)
    if notice:  # saved or removed: the Calculated fields tab reloads when the popup closes
        response["HX-Trigger"] = "fields-changed"
    return response


@require_GET
def filter_values(request):
    """The "is one of" tick list, searched for any value (not only the 500 most common)."""
    workspace, _ = current_workspace(request)
    dataset = workspace.datasets.get(_number(request.GET.get("dataset"))) if workspace else None
    key = request.GET.get("key", "")
    if dataset is None or not KEY_PATTERN.fullmatch(key):
        return HttpResponse("")
    picked = request.GET.getlist(f"{key}_values")[: querying.MAX_TICK_VALUES]
    with workspace.lock:
        choices = _tick_choices(
            workspace, dataset, request.GET.get("column", ""), picked, request.GET.get("q", "")
        )
    return render(
        request,
        "my_insights/partials/tick_list.html",
        {"choices": choices, "key": key},
    )


@require_POST
def query_as_dataset(request, query_id: int):
    """Make a saved query's answer into a dataset, then open a new query on it."""
    workspace, expired = current_workspace(request)
    if workspace is None:
        url = (home_after_expiry() if expired else redirect("my_insights:home")).url
    else:
        with workspace.lock:
            url = _make_query_dataset(workspace, query_id)
    if request.headers.get("HX-Request") == "true":
        return HttpResponse(status=204, headers={"HX-Redirect": url})
    return redirect(url)


def _make_query_dataset(workspace, query_id: int) -> str:
    """Where to go next: a new query on the dataset, or back to the query with a problem."""
    query_url = reverse("my_insights:query")
    if query_id not in workspace.queries:
        return reverse("my_insights:home")
    existing = next((d for d in workspace.datasets.values() if d.query_id == query_id), None)
    if existing is not None:  # one per query: it is kept up to date
        return f"{query_url}?dataset={existing.dataset_id}"
    try:
        made = query_dataset.make_query_dataset(workspace, query_id)
    except QueryDatasetFailed as error:
        logger.info("Query %s not made into a dataset: %s", query_id, error)
        workspace.notice = f"This query's answer can't be made into a dataset: {error}"
        return f"{query_url}?open={query_id}"
    return f"{query_url}?dataset={made.dataset_id}&made=1"


@require_POST
def query_remove(request, query_id: int):
    workspace, _ = current_workspace(request)
    if workspace is not None:
        with workspace.lock:
            known = query_id in workspace.queries
            charts = workspace.remove_query(query_id)
        if known:
            logger.info("Query %s removed with: %s", query_id, charts)
    return removed_response(request, workspace)

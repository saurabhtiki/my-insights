"""The SQL query screen (phase 11c): an SQL box → result table or chart → Save.

It opens with an AI draft (?ai=<key>), a saved SQL query (?open=<id>), an SQL chart
(?chart=<id>), or empty on a dataset (?sql=1&dataset=<id>). Like the builder screen, the whole
form is posted and drawn again; typing in the SQL box runs nothing until Run is pressed.
The result table, its exports, charts, Save and "Use the answer as a dataset" are the
builder's own, fed by the SQL's plan (sql_query.plan_sql).
"""

import copy
import json
import logging
import secrets

from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from . import chart_views, charting, conf, mentions, query_dataset, querying, sql_check, sql_query
from .ai_assist import MAX_QUESTION
from .query_views import (
    KEY_PATTERN,
    _number,
    _remember_draft,
    _result_table,
    _saved_notice,
    _take_notice,
    query_table,
    table_rows,
)
from .querying import QueryFailed
from .views import home_after_expiry, page_context
from .workspace import SavedQuery, SqlSpec, current_workspace, is_sql

logger = logging.getLogger(__name__)


def _tables_from(text: str, workspace) -> dict[str, int]:
    """The posted {name in the SQL: dataset id} map, keeping only loaded datasets."""
    try:
        raw = json.loads(text or "{}")
    except json.JSONDecodeError:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(name): dataset_id
        for name, dataset_id in raw.items()
        if isinstance(dataset_id, int) and dataset_id in workspace.datasets
    }


def _start(params, workspace):
    """(spec, name, query_id, chart, chart_id, chart_name, ai_draft) for a GET."""
    ai_draft = workspace.ai_drafts.get(params.get("ai", ""))
    if ai_draft is not None:
        spec = copy.deepcopy(ai_draft.spec)
        saved = workspace.queries.get(ai_draft.query_id) if ai_draft.query_id else None
        if saved is not None and not is_sql(saved.spec):
            saved = None  # never turn a builder query into SQL
        name = ai_draft.name if saved is None else saved.name
        return spec, name, saved.query_id if saved else None, None, None, "", ai_draft
    chart = workspace.charts.get(_number(params.get("chart")))
    if chart is not None and is_sql(workspace.chart_query(chart)):
        saved = workspace.queries.get(chart.query_id) if chart.query_id else None
        return (
            copy.deepcopy(workspace.chart_query(chart)),
            saved.name if saved else "",
            chart.query_id,
            copy.deepcopy(chart.spec),
            chart.chart_id,
            chart.name,
            None,
        )
    saved = workspace.queries.get(_number(params.get("open")))
    if saved is not None and is_sql(saved.spec):
        return copy.deepcopy(saved.spec), saved.name, saved.query_id, None, None, "", None
    dataset = workspace.datasets.get(_number(params.get("dataset")))
    if dataset is None:
        dataset = next(iter(workspace.datasets.values()))
    sql = f"SELECT *\nFROM {sql_check.quote(dataset.name)}\nLIMIT 100"
    return SqlSpec(sql, {dataset.name: dataset.dataset_id}), "", None, None, None, "", None


@require_http_methods(["GET", "POST"])
def query_sql(request):
    if request.method == "GET" and request.GET.get("draft"):  # a click inside the result table
        return query_table(request, request.GET["draft"])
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
        params = request.POST if request.method == "POST" else request.GET
        tab = "chart" if params.get("tab") == "chart" else "table"
        ai_draft = None
        if request.method == "POST":
            action = request.POST.get("action", "")
            sql = request.POST.get("sql", "").replace("\r\n", "\n").strip()
            spec = SqlSpec(sql, _tables_from(request.POST.get("tables"), workspace))
            if request.POST.get("explained_sql", "").replace("\r\n", "\n").strip() == sql:
                spec.explanation = request.POST.get("explanation", "")[:600]
            name = " ".join(request.POST.get("name", "").split())
            query_id = _number(request.POST.get("query_id")) or None
            if query_id not in workspace.queries or not is_sql(workspace.queries[query_id].spec):
                query_id = None  # never turn a builder query into SQL
            chart = chart_views.read_chart_form(request.POST)
            chart_id = _number(request.POST.get("chart_id")) or None
            chart_name = " ".join(request.POST.get("chart_name", "").split())
            if action.startswith("tab:"):
                tab = action.partition(":")[2] if action in ("tab:chart", "tab:table") else tab
        else:
            action = ""
            spec, name, query_id, chart, chart_id, chart_name, ai_draft = _start(
                request.GET, workspace
            )
            if chart_id or ai_draft is not None and ai_draft.chart_type:
                tab = "chart"

        # ---- check and run ----
        problems, plan, result, table = [], None, None, None
        try:
            spec.tables = sql_query.bind(workspace, spec.sql, spec.tables)
        except sql_check.SqlRefused as error:
            problems.append(str(error))
        if not problems:
            plan = sql_query.plan_sql(workspace, spec)
            problems += plan.problems
        if plan is not None and plan.ok:
            try:
                result = querying.run_query(workspace.connection, plan)
            except QueryFailed as error:
                problems.append(str(error))
            else:
                rows = table_rows(result)
                workspace.query_result_cache = (draft_id, copy.deepcopy(spec), result.columns, rows)
                table = _result_table(request, result.columns, rows, draft_id)
        _remember_draft(workspace, draft_id, spec)
        notes = list(plan.notes) if plan else []

        # ---- the chart: label columns → X / colours, number columns → values ----
        chart_query, chart_plan, chart_rows = sql_query.chart_parts(
            plan or querying.QueryPlan(), result.rows if result else []
        )
        if chart is None:
            chart = charting.default_chart(chart_query, chart_plan)
            if ai_draft is not None and ai_draft.chart_type:
                chart.chart_type = ai_draft.chart_type
        built = None
        if result is not None and (tab == "chart" or action == "save_chart"):
            built = charting.build_chart(chart, chart_query, chart_plan, chart_rows)
            if result.truncated:
                built.notes.insert(0, "The chart uses only the first rows of a long answer.")
        elif tab == "chart":
            built = charting.ChartResult()
        suggested_name = name or sql_query.next_name(workspace)
        suggested_chart = chart_views.suggested_chart_name(chart, suggested_name)
        name_problem = chart_problem = ""

        if action == "save_chart":
            final_name = chart_name or suggested_chart
            ignore = chart_id if chart_id in workspace.charts else None
            chart_problem = chart_views.chart_name_error(workspace, final_name, ignore_id=ignore)
            if not chart_problem and (problems or built is None or built.problems):
                chart_problem = "Fix the problems shown before saving the chart."
            if not chart_problem:
                saved_chart, note = chart_views.save_chart(
                    workspace,
                    chart_id,
                    query_id,
                    final_name,
                    chart,
                    spec,
                    charting.names_of(chart_query, chart_plan),
                )
                url = (
                    reverse("my_insights:query_sql") + f"?chart={saved_chart.chart_id}&saved=chart"
                )
                if note:
                    url += "&own=1"
                return _go(url, is_htmx)
            logger.info("SQL chart not saved: %s", chart_problem)
            tab = "chart"

        if action == "save":
            saved = workspace.queries.get(query_id) if query_id else None
            final_name = name or (saved.name if saved else suggested_name)
            name_problem = querying.query_name_error(
                workspace, final_name, ignore_id=saved.query_id if saved else None
            )
            if not name_problem and problems:
                name_problem = "Fix the problems shown before saving."
            if not name_problem and saved is not None:
                loop = set(spec.dataset_ids) & workspace.built_on_query(saved.query_id)
                if loop:
                    made = workspace.datasets[next(iter(loop))].name
                    name_problem = (
                        f"“{made}” is made from this query, so the query can't read it. "
                        "Read another dataset."
                    )
            if not name_problem:
                kept = copy.deepcopy(spec)
                kept.filters = []
                if saved is None:
                    saved = SavedQuery(workspace.new_query_id(), final_name, kept)
                    workspace.queries[saved.query_id] = saved
                else:
                    saved.name, saved.spec = final_name, kept
                logger.info("SQL query %s saved", saved.query_id)
                stale = query_dataset.refresh_from_query(workspace, saved.query_id)
                for problem in stale:
                    logger.warning("SQL query %s saved; %s", saved.query_id, problem)
                open_chart = workspace.charts.get(chart_id) if chart_id else None
                if open_chart is not None and open_chart.query_id in (None, saved.query_id):
                    open_chart.query_id, open_chart.own_query = saved.query_id, None
                url = reverse("my_insights:query_sql") + f"?open={saved.query_id}&saved=1"
                if chart_id in workspace.charts:
                    url = reverse("my_insights:query_sql") + f"?chart={chart_id}&saved=1"
                if stale:
                    url += "&stale=1"
                return _go(url, is_htmx)
            logger.info("SQL query not saved: %s", name_problem)
        if problems:
            logger.info("SQL query problems shown: %s", problems)

        saved = workspace.queries.get(query_id) if query_id else None
        dirty = request.method == "POST" and (
            saved is None
            or (spec.sql, spec.tables) != (saved.spec.sql, saved.spec.tables)
            or bool(name and name != saved.name)
        )
        dataset = sql_query.first_dataset(workspace, spec) or next(
            iter(workspace.datasets.values())
        )
        chart_ctx = chart_views.chart_context(
            workspace, chart, chart_query, chart_plan, built, chart_id, chart_name, query_id
        )
        if not query_id:  # an unsaved SQL query's own charts are not listed
            chart_ctx |= {"chart_siblings": [], "new_chart_url": "?tab=chart"}
        else:
            chart_ctx["new_chart_url"] = f"?open={query_id}&tab=chart"
        context = page_context(
            request,
            workspace,
            False,
            step="query",
            **chart_ctx,
            spec=spec,
            tables_json=json.dumps(spec.tables),
            dataset=dataset,
            datasets=list(workspace.datasets.values()),
            plan=plan,
            problems=problems,
            notes=notes,
            result=result,
            table=table,
            row_count=len(result.rows) if result else 0,
            row_cap=querying.row_cap(),
            tab=tab,
            chart_touched=request.POST.get("chart_touched") == "1"
            or chart_id in workspace.charts
            or bool(ai_draft and ai_draft.chart_type),
            chart_problem=chart_problem,
            suggested_chart=suggested_chart,
            draft_id=draft_id,
            query_id=query_id,
            saved=saved,
            query_datasets=[d for d in workspace.datasets.values() if d.query_id == query_id]
            if query_id
            else [],
            name=name,
            suggested_name=suggested_name,
            name_problem=name_problem,
            notice=_saved_notice(request.GET),
            problem_notice=_take_notice(workspace),
            dirty=dirty,
            ai_draft=ai_draft,
            ai_on=conf.get("ALLOW_AI"),
            # the list's names sit in the full page only (an HTMX re-run doesn't redraw them)
            mention_data=mentions.list_data(workspace)
            if conf.get("ALLOW_AI") and not is_htmx
            else [],
            max_question=MAX_QUESTION,
            run_seconds=conf.get("QUERY_RUN_SECONDS"),
        )
    if is_htmx:
        return render(request, "my_insights/partials/sql_screen.html", context)
    return render(request, "my_insights/query_sql.html", context)


def _go(url: str, is_htmx: bool):
    if is_htmx:
        return HttpResponse(status=204, headers={"HX-Redirect": url, "HX-Trigger": "query-saved"})
    return redirect(url)

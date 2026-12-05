"""Pages: upload + dataset list (home) and one dataset's profile."""

import logging
from datetime import date, datetime
from pathlib import Path

from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_GET, require_POST
from django_datatable import (
    CHOICE,
    DATE,
    NUMBER,
    TEXT,
    YES_NO,
    Column,
    RowsTable,
    table_response,
)

from . import charting, conf, rules
from .db_loading import DB_TYPES, open_database
from .linking import describe_sources
from .loading import UploadRejected, display_value, load_file
from .models import Flag
from .transform_link import transform_available
from .uploads import MemoryOnlyUploadHandler
from .workspace import (
    MB,
    ServerBusy,
    check_capacity,
    clear_workspace,
    current_workspace,
    memory_status,
    spec_dataset_ids,
)

logger = logging.getLogger(__name__)

PREVIEW_ROWS = 100
DASHBOARD_NOTICE_KEY = "my_insights_dashboard_notice"  # New dashboard's problem, for tab 5
KIND_LABELS = {
    "integer": "Whole number",
    "number": "Number",
    "date": "Date",
    "datetime": "Date & time",
    "boolean": "Yes / No",
    "text": "Text",
}
KIND_HELP = {
    "integer": "Numbers without decimals, e.g. 10, 250, 1,00,000.",
    "number": "Numbers that can have decimals, e.g. 12.5.",
    "date": "Calendar dates. Shown as dd-mm-yyyy.",
    "datetime": "Dates with a time of day.",
    "boolean": "Only yes/no or true/false values.",
    "text": "Words, codes or anything that is not purely a number or date.",
}
TABLE_KINDS = {"integer": NUMBER, "number": NUMBER, "date": DATE}


def remove_confirm(workspace, dataset) -> str:
    """The question asked before removing, naming the combined datasets that go with it."""
    return f"Remove “{dataset.name}” from memory?" + _removed_with(workspace, dataset)


def _removed_with(workspace, dataset) -> str:
    """ " This also removes …": what goes with a dataset ("" when nothing)."""
    text = ""
    dependants = workspace.dependants(dataset.dataset_id)
    if dependants:
        names = ", ".join(f"“{d.name}”" for d in dependants)
        text += f" This also removes {names}, built from it."
    queries = workspace.queries_of([dataset.dataset_id, *(d.dataset_id for d in dependants)])
    if queries:
        names = ", ".join(f"“{q.name}”" for q in queries)
        text += f" Saved queries removed too: {names}."
    charts = workspace.charts_of([dataset.dataset_id, *(d.dataset_id for d in dependants)])
    if charts:
        names = ", ".join(f"“{c.name}”" for c in charts)
        text += f" Charts removed too: {names}."
    return text


def query_remove_confirm(workspace, query) -> str:
    text = f"Remove the saved query “{query.name}”?"
    charts = workspace.charts_of_query(query.query_id)
    if charts:
        names = ", ".join(f"“{c.name}”" for c in charts)
        text += f" Its charts are removed too: {names}."
    for dataset in workspace.datasets.values():
        if dataset.query_id == query.query_id:
            text += f" The dataset “{dataset.name}” made from it goes too."
            text += _removed_with(workspace, dataset)
    return text


def chart_rows(workspace, dataset_ids) -> list[dict]:
    """Saved charts for a list: each with the query it follows and why it can't draw ("")."""
    rows = []
    for chart in workspace.charts_of(dataset_ids):
        query = workspace.queries.get(chart.query_id) if chart.query_id else None
        rows.append(
            {
                "chart": chart,
                "query": query,
                "problem": charting.broken_reason(chart.spec, workspace.chart_query(chart)),
            }
        )
    return rows


# The numbered step tabs at the top of every page, in the order people work:
# (key, label, url name, tooltip with an example).
STEPS = [
    (
        "data",
        "Data",
        "my_insights:home",
        "Load your files, an API or a database, e.g. sales.csv and items.xlsx",
    ),
    (
        "link",
        "Link",
        "my_insights:link",
        "Join two datasets, e.g. add item names and prices to every sale",
    ),
    (
        "fields",
        "Calculated fields",
        "my_insights:fields",
        "New columns from a formula, e.g. Profit = [Sales] - [Cost]",
    ),
    (
        "query",
        "Query & Charts",
        "my_insights:queries",
        "Ask questions of your data and draw charts, e.g. Sum of Amount by Month",
    ),
    (
        "dashboards",
        "Dashboards",
        "my_insights:dashboards",
        "Put saved charts, tables, cards and notes side by side on one page",
    ),
    (
        "exceptions",
        "Exceptions",
        "my_insights:exceptions",
        "Rules that flag odd rows (e.g. a price far below the usual), then tasks to fix them",
    ),
]


def step_tabs(workspace, current: str) -> dict:
    """The step tabs: each with its count, and locked (with the reason) until it can be used."""
    datasets = list(workspace.datasets.values()) if workspace else []
    counts = {
        "data": len(datasets),
        "link": sum(1 for d in datasets if d.link),
        "fields": sum(len(d.calculated) for d in datasets),
        "query": len(workspace.queries) + len(workspace.charts) if workspace else 0,
        "dashboards": len(workspace.dashboards) if workspace else 0,
    }
    tabs = []
    for number, (key, label, url_name, tip) in enumerate(STEPS, start=1):
        locked = ""
        if key == "exceptions":
            if not conf.get("ALLOW_EXCEPTIONS"):
                continue
            from .task_views import open_task_count  # task_views imports this module

            counts[key] = open_task_count()
            tip += ". The badge shows open tasks."
        elif key == "link" and len(datasets) < 2:
            locked = "Load at least 2 datasets first, e.g. Sales and Items, to link them"
        elif key != "data" and not datasets:
            locked = "Upload a file first (step 1 Data)"
        tabs.append(
            {
                "key": key,
                "number": number,
                "label": label,
                "url": reverse(url_name),
                "tip": tip,
                "count": counts.get(key, 0),
                "locked": locked,
                "active": key == current,
            }
        )
    keys = [tab["key"] for tab in tabs]
    later = tabs[keys.index(current) + 1 :] if current in keys else []
    next_tab = next((tab for tab in later if not tab["locked"]), None)
    if not datasets or current == "exceptions":
        next_tab = None
    return {"nav_steps": tabs, "nav_next": next_tab}  # "steps" is taken by the link page


def removed_response(request, workspace):
    """After removing a query, chart or dashboard: back to the tab the button was on."""
    origin = request.POST.get("from", "")
    is_htmx = request.headers.get("HX-Request") == "true"
    if is_htmx and origin == "home":
        return panel_response(request, workspace)
    url_name = {key: name for key, _, name, _ in STEPS}.get(origin, "my_insights:home")
    if is_htmx:
        return HttpResponse(status=204, headers={"HX-Redirect": reverse(url_name)})
    return redirect(url_name)


def page_context(request, workspace, expired: bool, **extra) -> dict:
    datasets = list(workspace.datasets.values()) if workspace else []
    used_mb = workspace.memory_used_bytes / MB if workspace else 0
    step = extra.get("step") or ("exceptions" if extra.get("section") == "exceptions" else "data")
    return {
        **step_tabs(workspace, step),
        "step": step,
        "base_template": conf.get("BASE_TEMPLATE"),
        "datasets": datasets,
        "can_link": len(datasets) >= 2,
        "dashboards": list(workspace.dashboards.values()) if workspace else [],
        "expired": expired,
        "memory": memory_status(),
        "my_memory_mb": round(used_mb, 1),
        "my_memory_limit_mb": conf.get("SESSION_MEMORY_MB"),
        "max_file_mb": conf.get("MAX_FILE_MB"),
        "max_files": conf.get("MAX_FILES_PER_UPLOAD"),
        "allow_api": conf.get("ALLOW_API_IMPORT"),
        "allow_db": conf.get("ALLOW_DB_IMPORT"),
        "allow_db_connect": conf.get("ALLOW_DB_CONNECT"),
        "allow_ai": conf.get("ALLOW_AI"),
        "allow_exceptions": conf.get("ALLOW_EXCEPTIONS"),
        "allow_transform": transform_available(),
        "section": "data",  # the top tab: data (Dashboards) or exceptions
        "pending_databases": list(workspace.pending_databases.values()) if workspace else [],
        "pending_recipe": workspace.pending_recipe if workspace else None,
        "can_save_recipe": bool(workspace and _has_setup(workspace)),
        "recipe_to_host": bool(conf.get("RECIPE_SAVE")),
        "idle_warn_seconds": conf.get("IDLE_WARN_MINUTES") * 60,
        "idle_clear_seconds": conf.get("IDLE_CLEAR_MINUTES") * 60,
        "idle_clear_minutes": conf.get("IDLE_CLEAR_MINUTES"),
        **extra,
    }


def _has_setup(workspace) -> bool:
    """Is there anything a recipe would hold? (queries, charts, dashboards, links, formulas)"""
    return bool(
        workspace.queries
        or workspace.charts
        or workspace.dashboards
        or any(d.link or d.query_id or d.calculated for d in workspace.datasets.values())
    )


def _cards(workspace) -> list[dict]:
    """The dataset cards on the Data tab, each with its remove question."""
    if workspace is None:
        return []
    return [
        {"dataset": dataset, "remove_confirm": remove_confirm(workspace, dataset)}
        for dataset in workspace.datasets.values()
    ]


def _step_page(request, step: str, template: str, make_extra=lambda workspace: {}):
    """A step tab's list page; with no data loaded it sends the user to step 1."""
    workspace, expired = current_workspace(request)
    if workspace is None or not workspace.datasets:
        return home_after_expiry() if expired else redirect("my_insights:home")
    with workspace.lock:
        context = page_context(request, workspace, expired, step=step, **make_extra(workspace))
    return render(request, template, context)


@require_GET
def fields_page(request):
    """Step 3: every dataset with its calculated fields; ƒ opens the same popup as before."""
    return _step_page(request, "fields", "my_insights/fields.html")


@require_GET
def queries_page(request):
    """Step 4: all saved queries and charts, and buttons to make new ones."""

    def rows(workspace):
        def names(spec) -> str:  # "Sales" or "Sales, Items": the data a question reads
            found = (workspace.datasets.get(i) for i in spec_dataset_ids(spec)) if spec else ()
            return ", ".join(d.name for d in found if d is not None)

        charts = chart_rows(workspace, list(workspace.datasets))
        for row in charts:
            row["data"] = names(workspace.chart_query(row["chart"]))
        return {
            "query_rows": [
                {
                    "query": query,
                    "data": names(query.spec),
                    "remove_confirm": query_remove_confirm(workspace, query),
                }
                for query in sorted(workspace.queries.values(), key=lambda q: q.name.casefold())
            ],
            "chart_rows": sorted(charts, key=lambda row: row["chart"].name.casefold()),
        }

    return _step_page(request, "query", "my_insights/queries.html", rows)


@require_GET
def dashboards_page(request):
    """Step 5: the dashboards list and New dashboard."""

    def notice(workspace):  # e.g. a refused name from New dashboard (shown once)
        return {"notice": request.session.pop(DASHBOARD_NOTICE_KEY, "")}

    return _step_page(request, "dashboards", "my_insights/dashboards.html", notice)


def panel_response(request, workspace, results=(), expired=False):
    """The dataset list (+ upload results): only the panel for htmx, else the whole page."""
    context = page_context(
        request, workspace, expired, results=list(results), cards=_cards(workspace)
    )
    if request.headers.get("HX-Request") == "true":  # + the step tabs, so counts update
        context["panel_only"] = True
        return render(request, "my_insights/partials/workspace_panel.html", context)
    return render(request, "my_insights/home.html", context)


@require_GET
def home(request):
    workspace, expired = current_workspace(request)
    expired = expired or request.GET.get("cleared") == "1"  # sent here from a dataset page
    notice = ""
    if workspace is not None:
        notice, workspace.notice = workspace.notice, ""
    results = [{"ok": False, "title": "Not done", "message": notice}] if notice else []
    if workspace is not None and workspace.done_notice:
        results += [
            {"ok": True, "title": "Done", "message": line} for line in workspace.done_notice
        ]
        workspace.done_notice = []
    context = page_context(request, workspace, expired, cards=_cards(workspace), results=results)
    return render(request, "my_insights/home.html", context)


@csrf_exempt  # CSRF is checked in _receive_upload, after the memory-only handler is set
@require_POST
def upload(request):
    try:
        check_capacity()
    except ServerBusy as error:
        workspace, expired = current_workspace(request)
        return panel_response(request, workspace, [{"ok": False, "message": str(error)}], expired)
    handler = MemoryOnlyUploadHandler(
        request,
        max_file_bytes=conf.get("MAX_FILE_MB") * MB,
        max_files=conf.get("MAX_FILES_PER_UPLOAD"),
    )
    request.upload_handlers = [handler]
    return _receive_upload(request, handler)


@csrf_protect
def _receive_upload(request, handler):
    files = request.FILES.getlist("files")
    workspace, expired = current_workspace(request, create=True)
    results = []
    for file_name in handler.too_big:
        logger.info("Upload refused, over size limit: %s", file_name)
        results.append(
            {
                "ok": False,
                "file": file_name,
                "message": f"The file is larger than the {conf.get('MAX_FILE_MB')} MB limit.",
            }
        )
    if handler.too_many:
        logger.info("Upload refused, too many files: %s", handler.too_many)
        results.append(
            {
                "ok": False,
                "file": ", ".join(handler.too_many),
                "message": f"Only {conf.get('MAX_FILES_PER_UPLOAD')} files can be uploaded at once. "
                "Upload these again separately.",
            }
        )
    if not files and not results:
        results.append(
            {"ok": False, "message": "Choose at least one CSV, Excel, JSON or SQLite file."}
        )

    for uploaded in files:
        if Path(uploaded.name).suffix.lower() in DB_TYPES:
            results.append(_open_database(workspace, uploaded))
            continue
        try:
            # The upload's own in-memory buffer: no copy of the file is made.
            datasets = load_file(workspace, uploaded.name, uploaded.file)
        except UploadRejected as error:
            logger.info("Upload rejected: %s: %s", uploaded.name, error)
            results.append({"ok": False, "file": uploaded.name, "message": str(error)})
            continue
        finally:
            uploaded.close()  # free the file's memory before reading the next one
        names = ", ".join(dataset.name for dataset in datasets)
        rows = sum(dataset.row_count for dataset in datasets)
        results.append(
            {
                "ok": True,
                "file": uploaded.name,
                "message": f"Loaded as {names} ({rows:,} rows).",
            }
        )
        results += rules.run_after_load(request, workspace, datasets)
    return panel_response(request, workspace, results, expired)


def _open_database(workspace, uploaded) -> dict:
    """A SQLite file isn't loaded at once: its tables are listed for the user to pick."""
    try:
        with uploaded.file.getbuffer() as data:  # the upload's own buffer, no copy
            pending = open_database(workspace, uploaded.name, data)
    except UploadRejected as error:
        logger.info("Database upload rejected: %s: %s", uploaded.name, error)
        return {"ok": False, "file": uploaded.name, "message": str(error)}
    finally:
        uploaded.close()
    count = len(pending.tables)
    return {
        "ok": True,
        "title": "Opened",
        "file": uploaded.name,
        "message": f"Found {count} table{'' if count == 1 else 's'}. "
        "Tick the ones you want below, then click Import.",
    }


@require_POST
def clear(request):
    clear_workspace(request)
    return redirect("my_insights:home")


@require_POST
def keep_alive(request):
    """The user clicked "Keep my data": touching the workspace restarts its idle timer."""
    workspace, expired = current_workspace(request)
    return HttpResponse(status=410 if expired or workspace is None else 204)


def home_after_expiry():
    """Back to the start page, which then explains that idle data was cleared."""
    return redirect(reverse("my_insights:home") + "?cleared=1")


def _dataset_or_404(request, dataset_id):
    workspace, expired = current_workspace(request)
    dataset = workspace.datasets.get(dataset_id) if workspace else None
    if dataset is None:
        if expired:
            return workspace, None
        raise Http404("This dataset is not loaded (it may have been removed or cleared).")
    return workspace, dataset


@require_GET
def dataset_detail(request, dataset_id: int):
    workspace, dataset = _dataset_or_404(request, dataset_id)
    if dataset is None:
        return home_after_expiry()
    return _dataset_page(request, workspace, dataset)


def _dataset_page(request, workspace, dataset, rename_error: str = "", status: int = 200):
    view = request.GET.get("view")
    if view not in ("rows", "flagged") or (view == "flagged" and not conf.get("ALLOW_EXCEPTIONS")):
        view = "columns"
    if view == "rows":
        table = _rows_table(request, workspace, dataset)
    elif view == "flagged":
        table = flagged_table(request, dataset)
    else:
        table = _profile_table(request, dataset)
    context = page_context(
        request,
        workspace,
        False,
        dataset=dataset,
        table=table,
        view=view,
        rename_error=rename_error,
        preview_rows=PREVIEW_ROWS,
        remove_confirm=remove_confirm(workspace, dataset),
        queries=workspace.queries_of([dataset.dataset_id]),
        charts=workspace.charts_of([dataset.dataset_id]),
    )
    response = table_response(
        request,
        table,
        "my_insights/dataset.html",
        "my_insights/partials/dataset_table.html",
        context,
    )
    response.status_code = status
    return response


def _profile_table(request, dataset) -> RowsTable:
    rows = [
        {
            "name": column.name,
            "kind": KIND_LABELS[column.kind],
            "kind_help": KIND_HELP[column.kind],
            "date_format": column.date_format,
            "blanks": column.blanks,
            "blank_percent": round(100 * column.blanks / dataset.row_count)
            if dataset.row_count
            else 0,
            "samples": ", ".join(column.samples),
            "check": "Needs a look" if column.mixed else ("Note" if column.note else "OK"),
            "note": column.note,
            "mixed_examples": column.mixed_examples,
        }
        for column in dataset.columns
    ]
    return RowsTable(
        request,
        rows,
        [
            Column("name", "Column"),
            Column("kind", "Type", type=CHOICE),
            Column("blanks", "Blanks", type=NUMBER),
            Column("samples", "Examples", sortable=False),
            Column("check", "Check", type=CHOICE),
        ],
        table_id="insights-profile",
        base_url=request.path,
        search_fields=("name", "samples"),
        search_placeholder="Find a column",
        keep=("view",),
        noun="columns",
        default_per_page=50,
        page_sizes=(25, 50, 100, 300),
    )


def _open_flags(dataset) -> list:
    """Open flags of rules on this dataset's name (none when Exceptions & Flags is off)."""
    if not conf.get("ALLOW_EXCEPTIONS"):
        return []
    return list(
        Flag.objects.filter(dataset_name__iexact=dataset.name, status=Flag.OPEN).select_related(
            "rule"
        )
    )


def _rows_table(request, workspace, dataset) -> RowsTable:
    flags = _open_flags(dataset)
    key = rules.row_key_sql(dataset, rules.key_columns(dataset.name)) if flags else "NULL"
    with workspace.lock:
        records = workspace.connection.execute(
            f'SELECT *, {key} FROM "{dataset.table_name}" LIMIT {PREVIEW_ROWS}'
        ).fetchall()
    marks = _marks(flags, [record[-1] for record in records])
    records = [record[:-1] for record in records]
    return rows_table(request, records, dataset.columns, "insights-rows", request.path, marks=marks)


SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def _marks(flags, row_keys) -> list[dict]:
    """Per preview row: {"flag_severity", "flag_message"} when a rule flagged it, else {}."""
    by_row: dict[str, list] = {}
    for flag in flags:
        by_row.setdefault(flag.row_id, []).append(flag)
    marks = []
    for row_key in row_keys:
        found = sorted(by_row.get(row_key, []), key=lambda f: SEVERITY_ORDER[f.rule.severity])
        marks.append(
            {
                "flag_severity": found[0].rule.severity,
                "flag_message": " · ".join(f"{f.rule.name}: {f.message}" for f in found),
            }
            if found
            else {}
        )
    return marks


def _as_date(value):
    """ "2026-03-02" → date, "2026-03-02T10:30:00" → datetime, anything else → None."""
    if not isinstance(value, str) or len(value) < 10 or value[4:5] != "-":
        return None
    try:
        return (datetime if "T" in value else date).fromisoformat(value)
    except ValueError:
        return None


def _data_kind(values) -> str:
    """number, date, datetime or text: what every filled value of a saved column is."""
    filled = [value for value in values if value not in (None, "")]
    if not filled:
        return "text"
    if all(isinstance(value, int | float) and not isinstance(value, bool) for value in filled):
        return "number"
    parsed = [_as_date(value) for value in filled]
    if all(isinstance(value, datetime) for value in parsed):
        return "datetime"
    if all(type(value) is date for value in parsed):
        return "date"
    return "text"


def row_data_columns(flags) -> list[tuple[str, str, str]]:
    """The saved rows' columns, in the dataset's order: [(key, column name, kind)].
    Keys are "data_0", "data_1" … so a column called "status" can't clash with the flag's."""
    names: dict[str, None] = {}
    for flag in flags:
        names.update(dict.fromkeys(flag.row_data))
    return [
        (f"data_{index}", name, _data_kind(flag.row_data.get(name) for flag in flags))
        for index, name in enumerate(names)
    ]


def row_data_cells(flag, columns) -> dict:
    """One flag's saved row as table cells: {"data_0": "Acme", "data_1": 19800, …}.
    Dates become real dates, so they sort and filter as dates and show as dd-mm-yyyy."""
    cells = {}
    for key, name, kind in columns:
        value = flag.row_data.get(name)
        if value in (None, ""):
            cells[key] = None
        elif kind == "number":
            cells[key] = value
        elif kind in ("date", "datetime"):
            cells[key] = _as_date(value)
        else:
            cells[key] = display_value(value)
    return cells


# A date-and-time column stays TEXT: the table's date filter compares plain dates only.
DATA_COLUMN_TYPES = {"number": NUMBER, "date": DATE}


def row_data_table_columns(columns) -> list:
    return [
        Column(key, name, type=DATA_COLUMN_TYPES.get(kind, TEXT)) for key, name, kind in columns
    ]


def flagged_table(request, dataset=None) -> RowsTable:
    """Flagged rows, open and waived, most severe first: of one dataset (every rule on its
    name, with the row's own columns), or of every dataset (the Flagged sub-tab)."""
    flags = Flag.objects.filter(status__in=[Flag.OPEN, Flag.WAIVED]).select_related("rule")
    if dataset is not None:
        flags = flags.filter(dataset_name__iexact=dataset.name)
    else:  # the full row copies aren't shown here, so don't read them
        flags = flags.defer("row_data", "extra")
    flags = list(flags)
    # every dataset at once would mix their columns, so the full row shows on the rule's page
    data_columns = row_data_columns(flags) if dataset is not None else []
    rows = [
        {
            "severity": flag.rule.get_severity_display(),
            "flag_severity": flag.rule.severity,
            "rule": flag.rule.name,
            "rule_id": flag.rule_id,
            "dataset": flag.dataset_name,
            "row_id": flag.row_id,
            "group_value": flag.group_value,
            "amount": flag.amount,
            "message": flag.message,
            "flag_message": flag.details or flag.message,
            "status": flag.get_status_display(),
            **row_data_cells(flag, data_columns),
        }
        for flag in sorted(flags, key=lambda f: (SEVERITY_ORDER[f.rule.severity], f.rule.name))
    ]
    return RowsTable(
        request,
        rows,
        [
            Column("severity", "Severity", type=CHOICE),
            Column("rule", "Rule", type=CHOICE),
            *([] if dataset is not None else [Column("dataset", "Dataset", type=CHOICE)]),
            Column("row_id", "Row id"),
            Column("message", "Reason", sortable=False),
            Column("status", "Status", type=CHOICE),
            *row_data_table_columns(data_columns),
            Column("group_value", "Group"),
            Column("amount", "Amount", type=NUMBER),
        ],
        table_id="insights-flagged" if dataset is not None else "all-flagged",
        base_url=request.path,
        search_fields=(
            "row_id",
            "group_value",
            "message",
            "rule",
            *(key for key, _, _ in data_columns),
        ),
        search_placeholder="Find a row, group or reason",
        keep=("view",) if dataset is not None else (),
        noun="flagged rows",
        default_per_page=25,
        page_sizes=(25, 50, 100),
    )


def rows_table(
    request,
    records,
    profiles,
    table_id: str,
    base_url: str,
    push_url=True,
    marks=None,
    keep=("view",),
) -> RowsTable:
    """A table of data rows. Columns use keys c0, c1… so a column called "page" or "sort"
    can't clash with the table's own URL settings. `marks`: extra values per row (flags)."""
    keys = [f"c{index}" for index in range(len(profiles))]
    rows = [dict(zip(keys, record, strict=True)) for record in records]
    for row, mark in zip(rows, marks or [], strict=False):
        row.update(mark)
    columns = [
        # Yes / No columns get a tick-list showing Yes / No, the same words as the cells.
        Column(key, column.name, type=CHOICE, choices=YES_NO)
        if column.kind == "boolean"
        else Column(key, column.name, type=TABLE_KINDS.get(column.kind, TEXT))
        for key, column in zip(keys, profiles, strict=True)
    ]
    return RowsTable(
        request if isinstance(request, HttpRequest) else request.GET,  # remembered if real
        rows,
        columns,
        table_id=table_id,
        base_url=base_url,
        push_url=push_url,
        search_fields=tuple(keys),
        search_placeholder="Search these rows",
        keep=keep,
        noun="rows",
        default_per_page=25,
        page_sizes=(25, 50, 100),
        column_toggle=True,
    )


def name_error(workspace, new_name: str, ignore_id: int | None = None) -> str:
    """Why a dataset name can't be used, or "" when it is fine."""
    if not new_name:
        return "Type a name for the dataset."
    if len(new_name) > 100:
        return "Keep the name under 100 characters."
    if workspace.unique_name(new_name, ignore_id=ignore_id) != new_name:
        return f"Another dataset is already called “{new_name}”."
    return ""


@require_POST
def dataset_rename(request, dataset_id: int):
    workspace, dataset = _dataset_or_404(request, dataset_id)
    if dataset is None:
        return home_after_expiry()
    new_name = " ".join(request.POST.get("name", "").split())
    error = name_error(workspace, new_name, ignore_id=dataset_id)
    if error:
        logger.info("Rename refused for dataset %s: %s", dataset_id, error)
        return _dataset_page(request, workspace, dataset, rename_error=error, status=400)
    with workspace.lock:
        dataset.name = new_name
        for other in workspace.datasets.values():  # "Built from …" lines show the new name
            if other.link and dataset_id in other.link.source_ids():
                other.source_file = describe_sources(other.link, workspace.datasets)
    return redirect("my_insights:dataset", dataset_id=dataset_id)


@require_POST
def dataset_remove(request, dataset_id: int):
    workspace, dataset = _dataset_or_404(request, dataset_id)
    results = []
    if dataset is not None:
        with workspace.lock:
            removed = workspace.remove_dataset(dataset_id)
        if len(removed) > 1:
            names = ", ".join(f"“{name}”" for name in removed)
            results.append({"ok": True, "title": "Removed", "message": names})
    if request.headers.get("HX-Request") == "true":
        return panel_response(request, workspace, results)
    return redirect("my_insights:home")

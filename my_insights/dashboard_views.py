"""Dashboard pages: tabs, rows of blocks, their filters, Edit mode and "Add to dashboard".

The page shows one tab (?tab=3). Its blocks are drawn as empty boxes; each box then loads its
own content (htmx, on load), so a slow table never holds up the charts. Click filters live
in the page (Alpine store) and go along with every block request; common filters and Filter
blocks are saved on the dashboard.
"""

import dataclasses
import json
import logging
import re
import secrets

from django.db.models import Count, Q
from django.http import Http404, HttpResponse, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.views.decorators.http import require_GET, require_POST
from django_datatable import CHOICE, NUMBER, Column, RowsTable, table_response

from . import conf, querying
from . import dashboard as dash
from . import value_picker as picker
from .query_views import _number, _take_notice, table_columns, table_rows
from .views import (
    DASHBOARD_NOTICE_KEY,
    SEVERITY_ORDER,
    home_after_expiry,
    page_context,
    removed_response,
)
from .workspace import FilterItem, current_workspace

logger = logging.getLogger(__name__)

KEY_PATTERN = re.compile(r"[a-z0-9]{1,16}")
PLACE_PATTERN = re.compile(r"(\d{1,9}):(\d{1,9})")  # "row id:tile id"
SEVERITIES = [("high", "High"), ("medium", "Medium"), ("low", "Low")]


def _clean(text: str, length: int) -> str:
    return " ".join((text or "").split())[:length]


def _is_htmx(request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _gone(request, expired: bool):
    """Where to go when the data (or this dashboard) is no longer here."""
    target = home_after_expiry() if expired else redirect("my_insights:home")
    if _is_htmx(request):
        return HttpResponse(status=204, headers={"HX-Redirect": target.url})
    return target


def _dashboard_url(dashboard, edit: bool = False, tab=None) -> str:
    url = reverse("my_insights:dashboard", args=[dashboard.dashboard_id])
    params = (["edit=1"] if edit else []) + ([f"tab={tab.tab_id}"] if tab is not None else [])
    return url + ("?" + "&".join(params) if params else "")


def _open_tab(dashboard, raw):
    """The tab asked for (?tab=3), or the first one."""
    return dash.find_tab(dashboard, _number(raw)) or dashboard.tabs[0]


# ---------- the page ----------


def _block_item(workspace, tile, edit: bool, names_by_dataset: dict) -> dict:
    """What the page needs to draw one block's box."""
    # a filter on any of these fields reloads the block (a note: its live values' fields)
    fields: list[str] = []
    for asked in dash.query_tiles(tile):
        source = dash.tile_source(workspace, asked)
        for dataset in dash.source_datasets(workspace, source):
            if dataset.dataset_id not in names_by_dataset:
                names = [info.name for info in dash.usable_fields(dataset)]
                names_by_dataset[dataset.dataset_id] = names
            fields += [n for n in names_by_dataset[dataset.dataset_id] if n not in fields]
    kind_icon, kind_label, _ = dash.TILE_KINDS.get(tile.kind) or dash.OLD_KINDS.get(
        tile.kind, ("?", tile.kind, "")
    )
    item = {
        "tile": tile,
        "icon": kind_icon,
        "kind_label": kind_label,
        "fields": json.dumps(fields),
        "prefix": f"t{tile.tile_id}_",  # its form fields, e.g. t3_color
    }
    if edit and tile.kind == "multi_card":  # its ✎ box says where the numbers come from
        query = workspace.queries.get(tile.query_id) if tile.source == "query" else None
        dataset = workspace.datasets.get(tile.dataset_id) if tile.source == "dataset" else None
        item["source_text"] = (
            f"From saved query: {query.name}"
            if query
            else f"From dataset: {dataset.name}"
            if dataset
            else ""
        )
    if edit and tile.kind == "note":
        item["values_json"] = json.dumps([dataclasses.asdict(value) for value in tile.values])
    return item


def _grid_context(workspace, dashboard, edit: bool, tab, problem: str = "") -> dict:
    """The open tab's rows and blocks. Rows of Filter blocks are left out: those show in
    the filter panel."""
    dash.fix_layout(dashboard)
    by_id = {tile.tile_id: tile for tile in dashboard.tiles}
    names_by_dataset: dict[int, list[str]] = {}  # each dataset's field names, worked out once
    rows = []
    for row in tab.rows:
        if dash.is_filter_row(dashboard, row):
            continue
        items = [
            _block_item(workspace, by_id[i], edit, names_by_dataset)
            for i in row.tile_ids
            if i in by_id
        ]
        rows.append(
            {
                "row": row,
                "items": items,
                "full": len(items) >= dash.MAX_BLOCKS,
                "width": f"{100 // len(items)}%" if items else "",
            }
        )
    return {
        "dashboard": dashboard,
        "tab": tab,
        "tabs": [
            {
                "tab": item,
                "flags": dash.has_flags(dashboard, item),
                "blocks": sum(  # tab filters show in the filter panel, not as blocks
                    1 for i in dash.tab_tile_ids(item) if i in by_id and by_id[i].kind != "filter"
                ),
            }
            for item in dashboard.tabs
        ],
        "rows": rows,
        "tiles": [item for row in rows for item in row["items"]],
        "edit": edit,
        "layout_problem": problem,
        "max_blocks": dash.MAX_BLOCKS,
        "max_tabs": dash.MAX_TABS,
        "row_heights": [(key, label, help) for key, (label, help) in dash.ROW_HEIGHTS.items()],
        "colors": [  # (key, name, swatch class), e.g. ("green", "Green", "bg-green-600")
            (key, name, strong.split()[0]) for key, (name, _, strong) in dash.TILE_COLORS.items()
        ],
        "tones": list(dash.TONES.items()),
        "note_datasets": sorted(workspace.datasets.values(), key=lambda d: d.name.casefold()),
        # only the note editor (Edit mode) lists them; an SQL query is checked to list them
        "note_queries": dash.note_query_choices(workspace) if edit else [],
        "max_note_values": dash.MAX_NOTE_VALUES,
        "max_lines": dash.MAX_LINES,
        "exceptions_on": conf.get("ALLOW_EXCEPTIONS"),
    }


def _filter_row(item: FilterItem, fields: dict) -> dict:
    """One filter's controls (the filter bar's rows and the Filter blocks)."""
    choice = fields.get(item.column)
    kind = choice.kind_class if choice else ""
    row = {
        "item": item,
        "kind": kind,
        "ops": querying.FILTER_OPS.get(kind, []),
        "dataset_id": choice.dataset_id if choice else None,
        "ready": dash.filter_ready(item),
        "a": item.values[0] if item.values else "",
        "b": item.values[1] if len(item.values) > 1 else "",
    }
    if kind == "text" and item.op in ("in", "not_in"):
        row["choices"] = [
            (value, "(blank)" if value == querying.BLANK else value, None, True)
            for value in item.values
        ]
        row["picked_count"] = len(item.values)
    return row


def _filter_context(workspace, dashboard, problem: str = "", edit: bool = False, tab=None) -> dict:
    """The filter panel: the common filters, and (with `tab`) that tab's own filters."""
    fields = dash.dashboard_fields(workspace, dashboard)
    tab_ids = set(dash.tab_tile_ids(tab))
    tab_filters = [
        {"tile": tile, "f": _filter_row(tile.filter, fields) if tile.filter else None}
        for tile in dashboard.tiles
        if tile.kind == "filter" and tile.tile_id in tab_ids
    ]
    return {
        "dashboard": dashboard,
        "edit": edit,  # only Edit mode adds or removes filters
        "filter_rows": [_filter_row(item, fields) for item in dashboard.filters],
        "filter_fields": list(fields.values()),
        "filter_problem": problem,
        "tab_filters": tab_filters,
        "filter_count": len(dashboard.filters) + len(tab_filters),  # the Filters button's badge
    }


def _page(request, workspace, dashboard, edit: bool, tab=None, **extra):
    dash.fix_layout(dashboard)
    tab = tab or _open_tab(dashboard, request.GET.get("tab"))
    extra |= _add_dialog_context(workspace) if edit else {}
    context = page_context(
        request,
        workspace,
        False,
        step="dashboards",
        **(
            _grid_context(workspace, dashboard, edit, tab)
            | _filter_context(workspace, dashboard, edit=edit, tab=tab)
        ),
        tile_kinds=[  # a tab's filters are added in the filter panel, not as a block
            (key, *values)
            for key, values in dash.TILE_KINDS.items()
            if key != "filter" and (key not in dash.FLAG_KINDS or conf.get("ALLOW_EXCEPTIONS"))
        ],
        charts=sorted(workspace.charts.values(), key=lambda chart: chart.name.casefold()),
        queries=sorted(workspace.queries.values(), key=lambda query: query.name.casefold()),
        table_datasets=sorted(workspace.datasets.values(), key=lambda d: d.name.casefold()),
        new_note={"tile_id": 0, "text": "", "dataset_id": None, "values_json": "[]"},
        problem_notice=_take_notice(workspace),
        has_blocks=bool(dashboard.tiles),
        **extra,
    )
    return render(request, "my_insights/dashboard.html", context)


def _add_dialog_context(workspace) -> dict:
    """The Add block box: the card and multi-row card pickers, and saved queries' values."""
    empty = QueryDict()
    card = picker.read_picker(workspace, empty, "c_", "card")
    multi = picker.read_picker(workspace, empty, "m_", "multi")
    return {
        "card_choices": dash.card_choices(workspace),
        "card_picker": picker.picker_html(workspace, card, "c_", "card"),
        "multi_picker": picker.picker_html(workspace, multi, "m_", "multi"),
    }


def _dashboard_or_gone(request, dashboard_id: int):
    """(workspace, dashboard, None) or (…, None, a response to send instead)."""
    workspace, expired = current_workspace(request)
    if workspace is None:
        return None, None, _gone(request, expired)
    dashboard = workspace.dashboards.get(dashboard_id)
    if dashboard is None:
        if _is_htmx(request):
            return workspace, None, _gone(request, False)
        raise Http404("This dashboard is not here (it may have been removed or cleared).")
    return workspace, dashboard, None


@require_GET
def dashboard_page(request, dashboard_id: int):
    workspace, dashboard, response = _dashboard_or_gone(request, dashboard_id)
    if response:
        return response
    with workspace.lock:
        return _page(request, workspace, dashboard, request.GET.get("edit") == "1")


@require_POST
def dashboard_create(request):
    workspace, expired = current_workspace(request)
    if workspace is None:
        return _gone(request, expired)
    with workspace.lock:
        name = _clean(request.POST.get("name", ""), querying.MAX_NAME_LENGTH + 1)
        name = name or dash.default_name(workspace)
        problem = dash.name_error(workspace, name)
        if problem:
            logger.info("Dashboard not made: %s", problem)
            request.session[DASHBOARD_NOTICE_KEY] = problem
            return _go(request, reverse("my_insights:dashboards"))
        made = dash.create(workspace, name)
    return _go(request, _dashboard_url(made, edit=True))


def _go(request, url: str):
    if _is_htmx(request):
        return HttpResponse(status=204, headers={"HX-Redirect": url})
    return redirect(url)


@require_POST
def dashboard_rename(request, dashboard_id: int):
    workspace, dashboard, response = _dashboard_or_gone(request, dashboard_id)
    if response:
        return response
    with workspace.lock:
        name = _clean(request.POST.get("name", ""), querying.MAX_NAME_LENGTH + 1)
        problem = dash.name_error(workspace, name, ignore_id=dashboard.dashboard_id)
        tab = _open_tab(dashboard, request.POST.get("tab")) if dashboard.tabs else None
        if problem:
            logger.info("Dashboard %s not renamed: %s", dashboard_id, problem)
            return _page(request, workspace, dashboard, True, tab, rename_problem=problem)
        dashboard.name = name
    return _go(request, _dashboard_url(dashboard, edit=True, tab=tab))


@require_POST
def dashboard_remove(request, dashboard_id: int):
    workspace, _ = current_workspace(request)
    if workspace is not None:
        with workspace.lock:
            if workspace.dashboards.pop(dashboard_id, None) is not None:
                logger.info("Dashboard %s removed", dashboard_id)
    return removed_response(request, workspace)


# ---------- one block ----------


@require_GET
def tile_view(request, dashboard_id: int, tile_id: int):
    """One block's content (and the sort / page clicks inside a table)."""
    workspace, dashboard, response = _dashboard_or_gone(request, dashboard_id)
    if response:
        return response
    with workspace.lock:
        tile = dashboard.tile(tile_id)
        if tile is None:
            return HttpResponse(
                '<p class="text-sm text-base-content/60">This block was removed.</p>'
            )
        dash.fix_layout(dashboard)
        fields = dash.dashboard_fields(workspace, dashboard)
        if tile.kind == "filter":
            return _filter_block(request, dashboard, tile, fields)
        if tile.kind in dash.FLAG_KINDS:
            return _flag_block(request, workspace, dashboard, tile)
        clicks = dash.read_clicks(request.GET.get("clicks", ""))
        view = dash.build_tile(workspace, dashboard, tile, fields, clicks)
        if view.problem:
            logger.info("Tile %s/%s problem shown: %s", dashboard_id, tile_id, view.problem)
        context = _tile_context(dashboard, tile, view)
        if view.result is not None:
            table = _tile_table(request, dashboard, tile, view.result)
            context["table"] = table
            return table_response(
                request,
                table,
                "my_insights/partials/dashboard_tile.html",
                "my_insights/partials/query_result.html",
                context,
            )
    return render(request, "my_insights/partials/dashboard_tile.html", context)


def _tile_context(dashboard, tile, view) -> dict:
    row = dash.row_of(dashboard, tile.tile_id)
    return {
        "view": view,
        "dashboard": dashboard,
        "tile": tile,
        "row_height": row.height if row else "M",
        "option_id": f"tile-option-{tile.tile_id}",
        "click_id": f"tile-click-{tile.tile_id}",
    }


def _per_page(dashboard, tile) -> int:
    row = dash.row_of(dashboard, tile.tile_id)
    return 25 if row is not None and row.height == "L" else 10


def _tile_table(request, dashboard, tile, result) -> RowsTable:
    rows = table_rows(result)
    return RowsTable(
        request.GET,
        rows,
        table_columns(result.columns, rows),
        table_id=f"dashboard-table-{tile.tile_id}",
        base_url=reverse("my_insights:dashboard_tile", args=[dashboard.dashboard_id, tile.tile_id]),
        push_url=False,  # a table inside the dashboard: never change the page address
        search_fields=tuple("t" + column.key for column in result.columns),
        search_placeholder="Search",
        noun="rows",
        default_per_page=_per_page(dashboard, tile),
        page_sizes=(10, 25, 50),
        density_switch=True,  # S / M / L row height
        border_toggle=True,  # Lines
        column_toggle=True,  # Columns: hide or show columns
        sticky_header=False,
    )


# ---------- Filter blocks (filters for one tab) ----------


def _filter_block(request, dashboard, tile, fields, problem: str = ""):
    context = {
        "dashboard": dashboard,
        "tile": tile,
        "view": dash.TileView(tile),
        "f": _filter_row(tile.filter, fields) if tile.filter else None,
        "filter_problem": problem,
    }
    return render(request, "my_insights/partials/dashboard_tile.html", context)


@require_POST
def tile_filter(request, dashboard_id: int, tile_id: int):
    """A change in a Filter block. Saves its test and tells the page which field changed,
    so only the blocks using it reload (the page shows one tab, so only that tab's)."""
    workspace, dashboard, response = _dashboard_or_gone(request, dashboard_id)
    if response:
        return response
    with workspace.lock:
        tile = dashboard.tile(tile_id)
        if tile is None or tile.kind != "filter" or tile.filter is None:
            return HttpResponse(
                '<p class="text-sm text-base-content/60">This block was removed.</p>'
            )
        fields = dash.dashboard_fields(workspace, dashboard)
        before = _signature([tile.filter])
        found = [
            item for item in _read_filters(request.POST, fields) if item.key == tile.filter.key
        ]
        if found:
            tile.filter = found[0]
        if request.POST.get("action") == f"clear_filter:{tile.filter.key}":
            tile.filter.values = []
        after = _signature([tile.filter])
        changed = sorted(c for c in before.keys() | after.keys() if before.get(c) != after.get(c))
        response = _filter_block(request, dashboard, tile, fields)
    if changed:
        response["HX-Trigger"] = json.dumps({"insights-filters-changed": {"columns": changed}})
    return response


# ---------- flag blocks (Exceptions & Flags) ----------


def _open_flags(workspace, dashboard):
    """Open flags of the datasets this dashboard's blocks read (matched by name)."""
    from .models import Flag

    names = dash.dataset_names(workspace, dashboard)
    if not names:
        return Flag.objects.none()
    match = Q()
    for name in names:
        match |= Q(dataset_name__iexact=name)
    return Flag.objects.filter(match, status=Flag.OPEN)


def flag_counts(workspace, dashboard) -> list[tuple[str, str, int]]:
    """[(severity key, label, open flags)], most severe first, e.g. ("high", "High", 4)."""
    found = {
        entry["rule__severity"]: entry["count"]
        for entry in _open_flags(workspace, dashboard)
        .values("rule__severity")
        .annotate(count=Count("id"))
    }
    return [(key, label, found.get(key, 0)) for key, label in SEVERITIES]


def _flag_block(request, workspace, dashboard, tile):
    view = dash.TileView(tile)
    context = _tile_context(dashboard, tile, view)
    if not conf.get("ALLOW_EXCEPTIONS"):
        view.problem = "Exceptions & Flags is switched off on this server."
    elif not dash.dataset_names(workspace, dashboard):
        view.problem = (
            "Add a chart, table or card first: flags show for the data this dashboard uses."
        )
    if view.problem:
        logger.info("Flag block %s/%s: %s", dashboard.dashboard_id, tile.tile_id, view.problem)
        return render(request, "my_insights/partials/dashboard_tile.html", context)
    if dashboard.filters or dash.tab_filter_blocks(dashboard, dash.tab_of(dashboard, tile.tile_id)):
        view.skipped.append("Filters not applied (flags are counted for all rows)")
    if tile.kind == "flag_counts":
        counts = flag_counts(workspace, dashboard)
        context |= {"flag_counts": counts, "flag_total": sum(count for _, _, count in counts)}
        return render(request, "my_insights/partials/dashboard_tile.html", context)
    table = _flag_table(request, workspace, dashboard, tile)
    context["table"] = table
    return table_response(
        request,
        table,
        "my_insights/partials/dashboard_tile.html",
        "my_insights/partials/dashboard_flag_table.html",
        context,
    )


def _flag_table(request, workspace, dashboard, tile) -> RowsTable:
    flags = list(
        _open_flags(workspace, dashboard).select_related("rule").defer("row_data", "extra")
    )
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
        }
        for flag in sorted(flags, key=lambda f: (SEVERITY_ORDER[f.rule.severity], f.rule.name))
    ]
    return RowsTable(
        request.GET,
        rows,
        [
            Column("severity", "Severity", type=CHOICE),
            Column("rule", "Rule", type=CHOICE),
            Column("dataset", "Dataset", type=CHOICE),
            Column("row_id", "Row id"),
            Column("message", "Reason", sortable=False),
            Column("group_value", "Group"),
            Column("amount", "Amount", type=NUMBER),
        ],
        table_id=f"dashboard-table-{tile.tile_id}",
        base_url=reverse("my_insights:dashboard_tile", args=[dashboard.dashboard_id, tile.tile_id]),
        push_url=False,
        search_fields=("row_id", "group_value", "message", "rule"),
        search_placeholder="Find a row, group or reason",
        noun="open flags",
        default_per_page=_per_page(dashboard, tile),
        page_sizes=(10, 25, 50),
        density_switch=True,
        border_toggle=True,
        column_toggle=True,
        sticky_header=False,
    )


@require_GET
def flag_badge(request, dashboard_id: int):
    """The open-flag count on a tab that shows flags, e.g. (19). Loaded after the page."""
    workspace, dashboard, response = _dashboard_or_gone(request, dashboard_id)
    if response:
        return response
    if not conf.get("ALLOW_EXCEPTIONS"):
        return HttpResponse("")
    with workspace.lock:
        total = _open_flags(workspace, dashboard).count()
    if not total:
        return HttpResponse("")
    return HttpResponse(
        format_html(
            '<span class="badge badge-error badge-sm" title="{} open flags in this '
            "dashboard's data\">{}</span>",
            total,
            total,
        )
    )


# ---------- Edit mode: adding blocks ----------


@require_POST
def tile_add(request, dashboard_id: int):
    workspace, dashboard, response = _dashboard_or_gone(request, dashboard_id)
    if response:
        return response
    with workspace.lock:
        dash.fix_layout(dashboard)
        tab = _open_tab(dashboard, request.POST.get("tab"))
        problem = _add_from_form(workspace, dashboard, request.POST, tab)
        if problem:
            logger.info("Block not added to dashboard %s: %s", dashboard_id, problem)
            workspace.notice = problem
    return _go(request, _dashboard_url(dashboard, edit=True, tab=tab))


def _add_from_form(workspace, dashboard, data, tab) -> str:
    """Add the block the "Add block" box asks for: into row `row_id` when it has room, else
    into a new row at the bottom of the open tab. Returns a problem ("" when added)."""
    if len(dashboard.tiles) >= dash.MAX_TILES:
        return f"A dashboard can hold {dash.MAX_TILES} blocks. Remove one first."
    row = next((row for row in tab.rows if row.row_id == _number(data.get("row_id"))), None)
    if row is not None and len(row.tile_ids) >= dash.MAX_BLOCKS:
        return dash.FULL_ROW.replace("Drop it in", "Add it to")
    place = {"row_id": row.row_id if row else None, "tab_id": tab.tab_id}
    kind = data.get("kind", "")
    color = data.get("t0_color", "")  # card / note: the colour picked in the box
    look = {
        "color": color if color in dash.TILE_COLORS else "",
        "tone": data.get("t0_tone") if data.get("t0_tone") in dash.TONES else "soft",
    }
    if kind == "chart":
        chart_id = _number(data.get("chart_id"))
        if chart_id not in workspace.charts:
            return "Pick a saved chart."
        dash.add_tile(dashboard, "chart", chart_id=chart_id, **place)
    elif kind == "table" and data.get("source") == "dataset":
        dataset_id = _number(data.get("dataset_id"))
        if dataset_id not in workspace.datasets:
            return "Pick a dataset for the table."
        dash.add_tile(dashboard, "table", source="dataset", dataset_id=dataset_id, **place)
    elif kind == "table":
        query_id = _number(data.get("query_id"))
        if query_id not in workspace.queries:
            return "Pick a saved query."
        dash.add_tile(dashboard, "table", query_id=query_id, **place)
    elif kind == "card":
        problem = _add_card(workspace, dashboard, data, {**look, **place})
        if problem:
            return problem
    elif kind == "multi_card":
        problem = _add_multi_card(workspace, dashboard, data, {**look, **place})
        if problem:
            return problem
    elif kind == "note":
        text = (data.get("t0_text") or data.get("text") or "").strip()[: dash.NOTE_LENGTH]
        if not text:
            return "Type the note's text."
        dataset = workspace.datasets.get(_number(data.get("t0_dataset")))
        values = picker.read_note_values(workspace, data.get("t0_values", ""), dataset, text, 0)
        dash.add_tile(
            dashboard,
            "note",
            text=text,
            dataset_id=dataset.dataset_id if dataset else None,
            values=values,
            **look,
            **place,
        )
    elif kind == "filter":
        column = data.get("filter_column", "")
        choice = dash.dashboard_fields(workspace, dashboard).get(column)
        if choice is None:
            return "Pick a field to filter by. Add a chart, table or card first."
        item = FilterItem(secrets.token_hex(3), column, "", querying.DEFAULT_OP[choice.kind_class])
        dash.add_tile(dashboard, "filter", filter=item, **place)
    elif kind in dash.FLAG_KINDS and conf.get("ALLOW_EXCEPTIONS"):
        dash.add_tile(dashboard, kind, **place)
    else:
        return "Pick what kind of block to add."
    logger.info("Block (%s) added to dashboard %s", kind, dashboard.dashboard_id)
    return ""


def _add_card(workspace, dashboard, data, settings: dict) -> str:
    """A card: field → measure of a dataset, or a saved query's value. "" when added."""
    words = {
        "title": _clean(data.get("card_title", ""), querying.MAX_NAME_LENGTH),
        "subtitle": _clean(data.get("card_subtitle", ""), dash.SUBTITLE_LENGTH),
        "full_number": data.get("card_full") == "1",
    }
    if data.get("card_source") == "query":
        query_part, _, value_key = data.get("card_value", "").partition(":")
        query = workspace.queries.get(_number(query_part))
        if query is None or not dash.has_value(workspace, query, value_key):
            return "Pick a value for the card, e.g. Total sales — Sum of Amount."
        dash.add_tile(
            dashboard, "card", query_id=query.query_id, value_key=value_key, **words, **settings
        )
        return ""
    picked = picker.read_picker(workspace, data, "c_", "card")
    problem = picker.picked_problem(picked)
    if problem:
        return problem
    dash.add_tile(
        dashboard,
        "card",
        source="dataset",
        dataset_id=picked.dataset.dataset_id,
        values=picked.values[:1],
        filters=picker.ready_filters(picked),
        **words,
        **settings,
    )
    return ""


def _add_multi_card(workspace, dashboard, data, settings: dict) -> str:
    """A multi-row card: 1–4 values (and a group) of a dataset, or a saved query's answer."""
    title = _clean(data.get("multi_title", ""), querying.MAX_NAME_LENGTH)
    if data.get("multi_source") == "query":
        query_id = _number(data.get("multi_query_id"))
        if query_id not in workspace.queries:
            return "Pick a saved query for the card."
        lines = max(1, min(_number(data.get("multi_lines")) or 10, dash.MAX_LINES))
        dash.add_tile(
            dashboard, "multi_card", query_id=query_id, line_count=lines, title=title, **settings
        )
        return ""
    picked = picker.read_picker(workspace, data, "m_", "multi")
    problem = picker.picked_problem(picked)
    if problem:
        return problem
    dash.add_tile(
        dashboard,
        "multi_card",
        source="dataset",
        dataset_id=picked.dataset.dataset_id,
        values=picked.values[: dash.MAX_CARD_VALUES],
        filters=picker.ready_filters(picked),
        group_by=picked.group_by,
        line_count=picked.line_count,
        title=title,
        **settings,
    )
    return ""


# ---------- Edit mode: rows, blocks, texts ----------


@require_POST
def layout_save(request, dashboard_id: int):
    """Edit mode, one tab: block places (drag), row heights, row ↑ ↓ ✕, Add row, Move to tab,
    and card / note texts. Redraws the tab."""
    workspace, dashboard, response = _dashboard_or_gone(request, dashboard_id)
    if response:
        return response
    with workspace.lock:
        dash.fix_layout(dashboard)
        data = request.POST
        tab = _open_tab(dashboard, data.get("tab"))
        places = [
            (int(found[1]), int(found[2]))
            for found in map(PLACE_PATTERN.fullmatch, data.getlist("place"))
            if found
        ]
        problem = dash.set_places(dashboard, tab, places) if places else ""
        for row in tab.rows:
            if data.get(f"r{row.row_id}_height") in dash.ROW_HEIGHTS:
                row.height = data[f"r{row.row_id}_height"]
        problem = problem or _row_action(dashboard, tab, data.get("action", ""))
        _save_texts(workspace, dashboard, data)
        if problem:
            logger.info("Dashboard %s layout change refused: %s", dashboard_id, problem)
        else:
            logger.info("Dashboard %s layout saved", dashboard_id)
        return _grid(request, workspace, dashboard, tab, problem)


def _row_action(dashboard, tab, action: str) -> str:
    """add_row | row_up:<id> | row_down:<id> | row_remove:<id> | to_tab:<tile id>:<tab id>."""
    kind, _, target = action.partition(":")
    if kind == "add_row":
        dash.add_row(dashboard, tab)
    elif kind in ("row_up", "row_down"):
        dash.move_row(tab, _number(target), -1 if kind == "row_up" else 1)
    elif kind == "row_remove":
        dash.remove_row(dashboard, tab, _number(target))
    elif kind == "to_tab":
        tile_part, _, tab_part = target.partition(":")
        return dash.move_to_tab(dashboard, _number(tile_part), _number(tab_part))
    return ""


def _save_texts(workspace, dashboard, data) -> None:
    """The ✎ editors of cards and notes, and their colours."""
    for tile in dashboard.tiles:
        prefix = f"t{tile.tile_id}_"
        if tile.kind in dash.NUMBER_KINDS and prefix + "title" in data:
            tile.title = _clean(data[prefix + "title"], querying.MAX_NAME_LENGTH)
            tile.subtitle = _clean(data.get(prefix + "subtitle", ""), dash.SUBTITLE_LENGTH)
            if tile.kind == "card":
                tile.full_number = data.get(prefix + "full") == "1"
            lines = _number(data.get(prefix + "lines"))
            if tile.kind == "multi_card" and lines is not None:
                tile.line_count = max(1, min(lines, dash.MAX_LINES))
        if tile.kind == "note" and (data.get(prefix + "text") or "").strip():
            tile.text = data[prefix + "text"].strip()[: dash.NOTE_LENGTH]
            if prefix + "dataset" in data:
                dataset = workspace.datasets.get(_number(data[prefix + "dataset"]))
                tile.dataset_id = dataset.dataset_id if dataset else None
        if tile.kind == "note" and prefix + "values" in data:
            dataset = workspace.datasets.get(tile.dataset_id)
            tile.values = picker.read_note_values(
                workspace, data[prefix + "values"], dataset, tile.text, tile.tile_id
            )
        if tile.kind in dash.COLORED_KINDS and prefix + "color" in data:
            color = data[prefix + "color"]
            tile.color = color if color in dash.TILE_COLORS else ""
            if data.get(prefix + "tone") in dash.TONES:
                tile.tone = data[prefix + "tone"]


@require_POST
def note_preview(request, dashboard_id: int, tile_id: int):
    """Edit mode: the note being typed, formatted, with its live values as name chips. A
    typed {Measure of Field} that doesn't fit the note's dataset shows ⚠ and why."""
    workspace, _, response = _dashboard_or_gone(request, dashboard_id)
    if response:
        return response
    prefix = f"t{tile_id}_"
    text = (request.POST.get(prefix + "text") or "")[: dash.NOTE_LENGTH]
    try:
        items = json.loads(request.POST.get(prefix + "values") or "[]")
        labels = {str(item.get("label", "")) for item in items if isinstance(item, dict)}
    except (ValueError, AttributeError, TypeError):
        logger.info("Note %s/%s preview: values not readable", dashboard_id, tile_id)
        labels = set()
    shown: dict = {}
    with workspace.lock:
        dataset = workspace.datasets.get(_number(request.POST.get(prefix + "dataset")))
        for label in dash.note_tokens(text):
            problem = ""
            typed_query = None if label in labels else dash.parse_query_token(workspace, label)
            if typed_query is not None:
                problem = typed_query[1]
            elif label not in labels:
                if not dash.is_value_like(label, dataset):
                    continue  # e.g. {customer_id}: stays text
                if dataset is None:
                    problem = "Pick the note's dataset first."
                else:
                    problem = dash.parse_token(label, dataset)[1]
            if problem:
                logger.info("Note %s/%s preview, %r: %s", dashboard_id, tile_id, label, problem)
            shown[label] = dash.ShownValue(problem=problem, unknown=True) if problem else None
    html = dash.render_note(text, shown)
    return HttpResponse(html or '<span class="text-base-content/50">Nothing typed yet.</span>')


def _grid(request, workspace, dashboard, tab, problem: str = ""):
    return render(
        request,
        "my_insights/partials/dashboard_grid.html",
        _grid_context(workspace, dashboard, True, tab, problem=problem),
    )


@require_POST
def tile_remove(request, dashboard_id: int, tile_id: int):
    workspace, dashboard, response = _dashboard_or_gone(request, dashboard_id)
    if response:
        return response
    with workspace.lock:
        dash.fix_layout(dashboard)
        tab = dash.tab_of(dashboard, tile_id) or _open_tab(dashboard, request.POST.get("tab"))
        dash.remove_tiles(dashboard, [tile_id])
        logger.info("Tile %s removed from dashboard %s", tile_id, dashboard_id)
        if request.POST.get("panel"):  # a tab filter's ✕ in the filter panel: draw the page again
            return _go(request, _dashboard_url(dashboard, edit=True, tab=tab))
        return _grid(request, workspace, dashboard, tab)


# ---------- Edit mode: tabs ----------


@require_POST
def tab_change(request, dashboard_id: int):
    """add | add_flags | rename | left | right | remove, for the tab `tab`. Goes back to
    Edit mode on the tab to show (a new tab: that one)."""
    workspace, dashboard, response = _dashboard_or_gone(request, dashboard_id)
    if response:
        return response
    with workspace.lock:
        dash.fix_layout(dashboard)
        asked = dash.find_tab(dashboard, _number(request.POST.get("tab")))
        tab = asked or dashboard.tabs[0]
        action = request.POST.get("action", "")
        problem = ""
        if asked is None:  # removed in another window: never act on another tab instead
            problem = "That tab was removed. Reload the page."
        elif action == "add":
            made, problem = dash.add_tab(dashboard)
            tab = made or tab
        elif action == "add_flags":
            if not conf.get("ALLOW_EXCEPTIONS"):
                problem = "Exceptions & Flags is switched off on this server."
            else:
                made, problem = dash.add_flags_tab(dashboard)
                tab = made or tab
        elif action == "rename":
            name = dash.clean_tab_name(request.POST.get("name", ""))
            problem = dash.tab_name_error(dashboard, name, ignore_id=tab.tab_id)
            if not problem:
                tab.name = name
        elif action in ("left", "right"):
            dash.move_tab(dashboard, tab.tab_id, -1 if action == "left" else 1)
        elif action == "remove":
            index = dashboard.tabs.index(tab)
            problem = dash.remove_tab(dashboard, tab.tab_id)
            if not problem:
                tab = dashboard.tabs[max(0, index - 1)]
        if problem:
            logger.info("Dashboard %s tab change refused: %s", dashboard_id, problem)
            workspace.notice = problem
        else:
            logger.info("Dashboard %s tab %s: %s", dashboard_id, tab.tab_id, action)
    return _go(request, _dashboard_url(dashboard, edit=True, tab=tab))


# ---------- common filters ----------


def _read_filters(data, fields) -> list[FilterItem]:
    filters = []
    for key in list(dict.fromkeys(data.getlist("filters")))[: dash.MAX_FILTERS]:
        if not KEY_PATTERN.fullmatch(key):
            continue
        column = data.get(f"{key}_column", "")
        op = data.get(f"{key}_op", "")
        if op in ("in", "not_in"):
            values = list(dict.fromkeys(data.getlist(f"{key}_values")))[: querying.MAX_TICK_VALUES]
        else:
            values = [data.get(f"{key}_a", ""), data.get(f"{key}_b", "")]
        choice = fields.get(column)
        if choice is not None:
            known = {op_key for op_key, _ in querying.FILTER_OPS[choice.kind_class]}
            op = op if op in known else querying.DEFAULT_OP[choice.kind_class]
        filters.append(FilterItem(key, column, "", op, [value[:200] for value in values]))
    return filters


def _signature(filters) -> dict[str, list]:
    """{field: what its ready filters test}: a field whose entry changed must be redrawn."""
    found: dict[str, list] = {}
    for item in filters:
        if dash.filter_ready(item):
            found.setdefault(item.column, []).append((item.op, tuple(item.values)))
    return found


@require_POST
def filters_save(request, dashboard_id: int):
    """A change in the common filter bar. Saves the filters and tells the page which fields
    changed, so only the blocks using them reload. Outside Edit mode only the values change:
    no filter is added or removed."""
    workspace, dashboard, response = _dashboard_or_gone(request, dashboard_id)
    if response:
        return response
    with workspace.lock:
        fields = dash.dashboard_fields(workspace, dashboard)
        before = _signature(dashboard.filters)
        filters = _read_filters(request.POST, fields)
        kind, _, target = request.POST.get("action", "").partition(":")
        problem = ""
        edit = request.POST.get("edit") == "1"
        if not edit:  # the dashboard itself: the same filters, only their values change
            sent = {item.key: item for item in filters}
            filters = [sent.get(item.key, item) for item in dashboard.filters]
            if kind in ("add_filter", "remove", "clear_all"):
                problem = "Click ✎ Edit to add or remove filters."
                kind = ""
        if kind == "add_filter":
            choice = fields.get(target)
            if choice is None:
                problem = "That field is not in any block's data."
            elif len(filters) >= dash.MAX_FILTERS:
                problem = f"Use at most {dash.MAX_FILTERS} filters."
            else:
                op = querying.DEFAULT_OP[choice.kind_class]
                filters.append(FilterItem(secrets.token_hex(3), target, "", op))
        elif kind == "remove":
            filters = [item for item in filters if item.key != target]
        elif kind == "clear_filter":
            for item in filters:
                if item.key == target:
                    item.values = []
        elif kind == "clear_all":
            filters = []
        if problem:
            logger.info("Dashboard %s filter refused: %s", dashboard_id, problem)
        dashboard.filters = filters
        after = _signature(filters)
        changed = sorted(c for c in before.keys() | after.keys() if before.get(c) != after.get(c))
        context = _filter_context(workspace, dashboard, problem, edit)
    response = render(request, "my_insights/partials/dashboard_filters.html", context)
    if changed:
        response["HX-Trigger"] = json.dumps({"insights-filters-changed": {"columns": changed}})
    return response


# ---------- "Add to dashboard" from the chart / query screens ----------


@require_POST
def add_to_dashboard(request):
    """Put a saved chart (or a saved query as a table) on a dashboard, or on a new one. It
    goes into a new row at the bottom of the first tab."""
    workspace, expired = current_workspace(request)
    if workspace is None:
        return _gone(request, expired)
    with workspace.lock:
        kind = request.POST.get("kind", "")
        chart_id, query_id = (
            _number(request.POST.get("chart_id")),
            _number(request.POST.get("query_id")),
        )
        if (kind == "chart" and chart_id not in workspace.charts) or (
            kind == "table" and query_id not in workspace.queries
        ):
            return _added(problem="Save it first, then add it to a dashboard.")
        if kind not in ("chart", "table"):
            return _added(problem="Only a saved chart or query can be added.")
        target = request.POST.get("dashboard", "")
        if target == "new":
            name = _clean(request.POST.get("name", ""), querying.MAX_NAME_LENGTH + 1)
            name = name or dash.default_name(workspace)
            problem = dash.name_error(workspace, name)
            if problem:
                return _added(problem=problem)
            dashboard = dash.create(workspace, name)
        else:
            dashboard = workspace.dashboards.get(_number(target))
            if dashboard is None:
                return _added(problem="That dashboard was removed. Pick another.")
        if len(dashboard.tiles) >= dash.MAX_TILES:
            return _added(problem=f"“{dashboard.name}” is full ({dash.MAX_TILES} blocks).")
        if kind == "chart":
            dash.add_tile(dashboard, "chart", chart_id=chart_id, height="M")
        else:
            dash.add_tile(dashboard, "table", query_id=query_id, height="M")
        logger.info("Added %s to dashboard %s", kind, dashboard.dashboard_id)
    return _added(dashboard=dashboard)


def _added(dashboard=None, problem: str = "") -> HttpResponse:
    if problem:
        logger.info("Not added to a dashboard: %s", problem)
        return HttpResponse(format_html('<span class="text-sm text-error">{}</span>', problem))
    return HttpResponse(
        format_html(
            '<span class="text-sm text-success">Added to “{}”. '
            '<a class="link" href="{}" title="Open the dashboard">Open it</a></span>',
            dashboard.name,
            _dashboard_url(dashboard),
        )
    )

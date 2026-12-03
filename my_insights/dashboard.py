"""Dashboards: tabs of rows of blocks (tiles), drawn from saved charts, queries and datasets.

    Layout         tabs → rows → 1 to 5 blocks of equal width; a row has one height (S, M, L).
    Common filter  Branch is one of Delhi  → added to each tile (every tab) with "Branch".
    Tab filter     a Filter block → added to each tile in its own tab only.

    Click filter   the "Apr 2026" bar of a Month chart → Date between 01-04-2026 and
                   30-04-2026 on the other tiles of the same tab. Sent by the page with
                   each tile request, never stored.

Each tile asks its own query again with those filters added as "All of these" rules, so the
query builder's SQL, totals and number formats are used unchanged.
"""

import copy
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from django.utils.html import escape, urlize
from django.utils.safestring import SafeString, mark_safe

from . import charting, conf, measures, querying, sql_query
from .querying import DATE_PARTS, QueryFailed
from .workspace import (
    Dashboard,
    DashboardRow,
    DashboardTab,
    DashboardTile,
    FilterItem,
    NoteValue,
    QuerySpec,
    is_sql,
    spec_dataset_ids,
)

logger = logging.getLogger(__name__)

TILE_KINDS = {
    "chart": ("📊", "Chart", "A saved chart. Editing the chart changes the tile too."),
    "table": (
        "▤",
        "Table",
        "A table you can search, sort and page: a dataset's raw rows or a saved query's results.",
    ),
    "kpi": ("#", "KPI", "One big number: a value's grand total, e.g. ₹ 1.2 Cr Total sales."),
    "note": (
        "📝",
        "Note",
        "Text with simple formatting and live values, e.g. Avg price is [[Avg of Price]].",
    ),
    "filter": (
        "⏷",
        "Filter",
        "One filter for the blocks in this tab only, e.g. Branch is one of Delhi, Pune.",
    ),
    "flag_counts": ("⚑", "Flag counts", "Open flags by severity, e.g. High 4 · Medium 12 · Low 3."),
    "flag_rows": ("⚑", "Flagged rows", "A table of open flags: rule, reason, row, group, amount."),
}
QUERY_KINDS = {"chart", "table", "kpi"}  # ask a saved chart / query / dataset
FLAG_KINDS = {"flag_counts", "flag_rows"}
# Row heights: key → (label, tooltip)
ROW_HEIGHTS = {
    "S": ("S", "Small: about one number, e.g. a KPI or a filter"),
    "M": ("M", "Medium: a normal chart, or a table of 10 rows a page"),
    "L": ("L", "Large: a tall chart, or a table of 25 rows a page"),
}
MAX_BLOCKS = 5  # in one row
MAX_TABS = 10
TAB_NAME_LENGTH = 40
FLAGS_TAB = "Exceptions & Flags"
FULL_ROW = f"This row is full ({MAX_BLOCKS} blocks). Drop it in another row."
# Before rows: each tile's own size (kept to read old dashboards and recipes)
WIDTHS = {"third": "⅓ width", "half": "½ width", "two_thirds": "⅔ width", "full": "Full width"}
HEIGHTS = {"short": "Short", "tall": "Tall"}
MAX_TILES = 40
MAX_FILTERS = 20
MAX_CLICKS = 10
MAX_CLICK_VALUES = 5000  # labels a chart sends for click-to-filter
NOTE_LENGTH = 2000
SUBTITLE_LENGTH = 120
NEEDS_TEXT = {"contains", "eq", "ne", "gt", "lt", "last_days"}
MAX_NOTE_VALUES = 10

# KPI / note colours: key → (name, soft classes, strong classes). Fixed Tailwind colours, not
# the host's theme colours, so "Purple" is purple in every host. Soft is a see-through tint,
# so it suits dark mode too. Class names are written out in full: a host's Tailwind build
# keeps only names it finds in the my_insights folder (README, step 5).
TILE_COLORS = {
    "blue": ("Blue", "bg-blue-500/10 border-blue-500/40", "bg-blue-600 text-white border-blue-600"),
    "purple": (
        "Purple",
        "bg-violet-500/10 border-violet-500/40",
        "bg-violet-600 text-white border-violet-600",
    ),
    "teal": ("Teal", "bg-teal-500/10 border-teal-500/40", "bg-teal-600 text-white border-teal-600"),
    "green": (
        "Green",
        "bg-green-500/10 border-green-500/40",
        "bg-green-600 text-white border-green-600",
    ),
    "orange": (
        "Orange",
        "bg-orange-500/10 border-orange-500/40",
        "bg-orange-600 text-white border-orange-600",
    ),
    "red": ("Red", "bg-red-500/10 border-red-500/40", "bg-red-600 text-white border-red-600"),
    "grey": (
        "Grey",
        "bg-slate-500/10 border-slate-500/40",
        "bg-slate-600 text-white border-slate-600",
    ),
}
TONES = {"soft": "Soft", "strong": "Strong"}
COLORED_KINDS = {"kpi", "note"}


# ---------- names ----------


def name_error(workspace, name: str, ignore_id: int | None = None) -> str:
    if not name:
        return "Type a name for the dashboard."
    if len(name) > querying.MAX_NAME_LENGTH:
        return f"Keep the name under {querying.MAX_NAME_LENGTH} characters."
    for dashboard in workspace.dashboards.values():
        if dashboard.dashboard_id != ignore_id and dashboard.name.casefold() == name.casefold():
            return f"Another dashboard is already called “{name}”."
    return ""


def default_name(workspace) -> str:
    """ "Dashboard 1", "Dashboard 2"… the first free one."""
    taken = {dashboard.name.casefold() for dashboard in workspace.dashboards.values()}
    number = 1
    while f"dashboard {number}" in taken:
        number += 1
    return f"Dashboard {number}"


def create(workspace, name: str, flags: bool | None = None) -> Dashboard:
    """A new dashboard: an empty "Overview" tab, plus the "Exceptions & Flags" tab when
    Exceptions is switched on (`flags`: None = follow the setting)."""
    dashboard = Dashboard(workspace.new_dashboard_id(), name)
    fix_layout(dashboard)
    if conf.get("ALLOW_EXCEPTIONS") if flags is None else flags:
        add_flags_tab(dashboard)
    workspace.dashboards[dashboard.dashboard_id] = dashboard
    logger.info("Dashboard %s created", dashboard.dashboard_id)
    return dashboard


def tile_color_class(tile: DashboardTile) -> str:
    """The card's colour classes: soft = a light tint, strong = full colour with its own
    readable text colour. Plain (or a chart / table tile) = the normal card."""
    color = TILE_COLORS.get(tile.color)
    if color is None or tile.kind not in COLORED_KINDS:
        return "bg-base-100"
    _, soft, strong = color
    return strong if tile.tone == "strong" else soft


def is_strong(tile: DashboardTile) -> bool:
    """A full-colour card: its number and links take the card's text colour."""
    return tile.kind in COLORED_KINDS and tile.color in TILE_COLORS and tile.tone == "strong"


def add_tile(
    dashboard: Dashboard,
    kind: str,
    row_id: int | None = None,
    tab_id: int | None = None,
    height: str = "",
    **settings,
) -> DashboardTile:
    """A new block: at the end of row `row_id` when it has room, else in a new row at the
    bottom of tab `tab_id` (default: the first tab). The caller checks MAX_TILES."""
    fix_layout(dashboard)
    tile = DashboardTile(dashboard.new_tile_id(), kind, **settings)
    dashboard.tiles.append(tile)
    _, row = find_row(dashboard, row_id)
    if row is not None and len(row.tile_ids) < MAX_BLOCKS:
        row.tile_ids.append(tile.tile_id)
    else:
        tab = find_tab(dashboard, tab_id) or dashboard.tabs[0]
        height = height if height in ROW_HEIGHTS else start_height(tile)
        tab.rows.append(DashboardRow(dashboard.new_part_id(), height, [tile.tile_id]))
    return tile


# ---------- tabs and rows ----------


def start_height(tile: DashboardTile) -> str:
    """A new row's height for a block, e.g. a KPI → S; an old tall tile → L."""
    if tile.kind in ("kpi", "note", "filter", "flag_counts"):
        return "S"
    return "L" if tile.height == "tall" else "M"


def fix_layout(dashboard: Dashboard) -> None:
    """Make the tabs and rows match the tiles, whatever happened before:
    - an old dashboard (no tabs) gets one tab "Overview" with each tile in its own row, in
      order; the row's height comes from the tile's old size (KPI / note → S, tall → L);
    - a tile in no row gets a new row at the bottom of the first tab;
    - removed or repeated tile ids are dropped; a row of more than 5 is split.
    Safe to call any time: a dashboard that is fine stays as it is."""
    taken = [tab.tab_id for tab in dashboard.tabs]
    taken += [row.row_id for tab in dashboard.tabs for row in tab.rows]
    dashboard.next_part_id = max([dashboard.next_part_id, *(i + 1 for i in taken)])
    if not dashboard.tabs:
        dashboard.tabs.append(DashboardTab(dashboard.new_part_id(), "Overview"))
    known = {tile.tile_id for tile in dashboard.tiles}
    placed: set[int] = set()
    for tab in dashboard.tabs:
        rows = []
        for row in tab.rows:
            row.height = row.height if row.height in ROW_HEIGHTS else "M"
            ids = []
            for tile_id in row.tile_ids:
                if tile_id in known and tile_id not in placed:
                    placed.add(tile_id)
                    ids.append(tile_id)
            row.tile_ids = ids[:MAX_BLOCKS]
            rows.append(row)
            for start in range(MAX_BLOCKS, len(ids), MAX_BLOCKS):
                part = ids[start : start + MAX_BLOCKS]
                rows.append(DashboardRow(dashboard.new_part_id(), row.height, part))
        tab.rows = rows
    for tile in dashboard.tiles:
        if tile.tile_id not in placed:
            row = DashboardRow(dashboard.new_part_id(), start_height(tile), [tile.tile_id])
            dashboard.tabs[0].rows.append(row)


def find_tab(dashboard: Dashboard, tab_id) -> DashboardTab | None:
    return next((tab for tab in dashboard.tabs if tab.tab_id == tab_id), None)


def find_row(dashboard: Dashboard, row_id) -> tuple[DashboardTab | None, DashboardRow | None]:
    for tab in dashboard.tabs:
        for row in tab.rows:
            if row.row_id == row_id:
                return tab, row
    return None, None


def tab_of(dashboard: Dashboard, tile_id: int) -> DashboardTab | None:
    return next(
        (tab for tab in dashboard.tabs for row in tab.rows if tile_id in row.tile_ids), None
    )


def row_of(dashboard: Dashboard, tile_id: int) -> DashboardRow | None:
    return next(
        (row for tab in dashboard.tabs for row in tab.rows if tile_id in row.tile_ids), None
    )


def tab_tile_ids(tab: DashboardTab | None) -> list[int]:
    return [] if tab is None else [tile_id for row in tab.rows for tile_id in row.tile_ids]


def tab_filter_blocks(dashboard: Dashboard, tab: DashboardTab | None) -> list[DashboardTile]:
    """The Filter blocks of a tab: their tests apply to that tab's blocks only."""
    ids = set(tab_tile_ids(tab))
    return [
        tile
        for tile in dashboard.tiles
        if tile.tile_id in ids and tile.kind == "filter" and tile.filter is not None
    ]


def has_flags(dashboard: Dashboard, tab: DashboardTab) -> bool:
    """Does the tab show flags (it gets a count badge)?"""
    ids = set(tab_tile_ids(tab))
    return any(tile.kind in FLAG_KINDS for tile in dashboard.tiles if tile.tile_id in ids)


def set_places(dashboard: Dashboard, tab: DashboardTab, places: list[tuple[int, int]]) -> str:
    """Drag and drop: [(row id, tile id)] in the page's order, for the rows of `tab`. A tile
    keeps no size of its own, so a moved block simply takes its new row's width and height.
    Returns a problem ("" when done): a row may hold at most MAX_BLOCKS."""
    rows = {row.row_id: row for row in tab.rows}
    known = {tile.tile_id for tile in dashboard.tiles}
    wanted: dict[int, list[int]] = {row_id: [] for row_id in rows}
    moved: set[int] = set()
    for row_id, tile_id in places:
        if row_id in rows and tile_id in known and tile_id not in moved:
            wanted[row_id].append(tile_id)
            moved.add(tile_id)
    new = {
        row_id: wanted[row_id] + [i for i in row.tile_ids if i not in moved]
        for row_id, row in rows.items()
    }
    if any(len(ids) > MAX_BLOCKS for ids in new.values()):
        return FULL_ROW
    for other in dashboard.tabs:  # a block is in one place only
        if other is not tab:
            for row in other.rows:
                row.tile_ids = [i for i in row.tile_ids if i not in moved]
    for row_id, row in rows.items():
        row.tile_ids = new[row_id]
    return ""


def add_row(dashboard: Dashboard, tab: DashboardTab) -> DashboardRow:
    row = DashboardRow(dashboard.new_part_id(), "M")
    tab.rows.append(row)
    return row


def move_row(tab: DashboardTab, row_id: int, step: int) -> None:
    """step -1 = up, +1 = down. The first row can't go up, the last can't go down."""
    index = next((i for i, row in enumerate(tab.rows) if row.row_id == row_id), None)
    if index is None or not 0 <= index + step < len(tab.rows):
        return
    rows = tab.rows
    rows[index], rows[index + step] = rows[index + step], rows[index]


def remove_tiles(dashboard: Dashboard, tile_ids) -> None:
    gone = set(tile_ids)
    dashboard.tiles = [tile for tile in dashboard.tiles if tile.tile_id not in gone]
    for tab in dashboard.tabs:
        for row in tab.rows:
            row.tile_ids = [i for i in row.tile_ids if i not in gone]


def remove_row(dashboard: Dashboard, tab: DashboardTab, row_id: int) -> None:
    """The row and its blocks (the saved charts and queries are kept)."""
    row = next((row for row in tab.rows if row.row_id == row_id), None)
    if row is not None:
        remove_tiles(dashboard, row.tile_ids)
        tab.rows.remove(row)


def move_to_tab(dashboard: Dashboard, tile_id: int, tab_id: int) -> str:
    """Move a block to the bottom of another tab, in a new row of its row's height."""
    target, here = find_tab(dashboard, tab_id), tab_of(dashboard, tile_id)
    row = row_of(dashboard, tile_id)
    if target is None or here is None or row is None:
        return "That tab or block was removed. Reload the page."
    if target is here:
        return "The block is in that tab already."
    row.tile_ids.remove(tile_id)
    target.rows.append(DashboardRow(dashboard.new_part_id(), row.height, [tile_id]))
    return ""


def clean_tab_name(name: str) -> str:
    return " ".join((name or "").split())[:TAB_NAME_LENGTH]


def tab_name_error(dashboard: Dashboard, name: str, ignore_id: int | None = None) -> str:
    if not name:
        return "Type a name for the tab."
    for tab in dashboard.tabs:
        if tab.tab_id != ignore_id and tab.name.casefold() == name.casefold():
            return f"Another tab is already called “{name}”."
    return ""


def add_tab(dashboard: Dashboard, name: str = "") -> tuple[DashboardTab | None, str]:
    """(the new tab, "") or (None, why not)."""
    fix_layout(dashboard)
    if len(dashboard.tabs) >= MAX_TABS:
        return None, f"A dashboard can have {MAX_TABS} tabs. Delete one first."
    if not name:
        number = len(dashboard.tabs) + 1
        while tab_name_error(dashboard, f"Tab {number}"):
            number += 1
        name = f"Tab {number}"
    problem = tab_name_error(dashboard, name)
    if problem:
        return None, problem
    tab = DashboardTab(dashboard.new_part_id(), name)
    dashboard.tabs.append(tab)
    return tab, ""


def add_flags_tab(dashboard: Dashboard) -> tuple[DashboardTab | None, str]:
    """The "Exceptions & Flags" tab: Flag counts on top, Flagged rows under it. A normal tab:
    it can be changed or deleted, and added again."""
    if len(dashboard.tiles) + 2 > MAX_TILES:
        return None, f"A dashboard can hold {MAX_TILES} blocks. Remove two first."
    name, number = FLAGS_TAB, 2
    while tab_name_error(dashboard, name):
        name, number = f"{FLAGS_TAB} {number}", number + 1
    tab, problem = add_tab(dashboard, name)
    if tab is None:
        return None, problem
    add_tile(dashboard, "flag_counts", tab_id=tab.tab_id)
    add_tile(dashboard, "flag_rows", tab_id=tab.tab_id, height="L")
    return tab, ""


def move_tab(dashboard: Dashboard, tab_id: int, step: int) -> None:
    index = next((i for i, tab in enumerate(dashboard.tabs) if tab.tab_id == tab_id), None)
    if index is None or not 0 <= index + step < len(dashboard.tabs):
        return
    tabs = dashboard.tabs
    tabs[index], tabs[index + step] = tabs[index + step], tabs[index]


def remove_tab(dashboard: Dashboard, tab_id: int) -> str:
    """The tab and its blocks. The last tab stays."""
    tab = find_tab(dashboard, tab_id)
    if tab is None:
        return "That tab was removed already."
    if len(dashboard.tabs) == 1:
        return "A dashboard keeps at least one tab."
    remove_tiles(dashboard, tab_tile_ids(tab))
    dashboard.tabs.remove(tab)
    return ""


# ---------- what a tile shows ----------


@dataclass
class TileSource:
    spec: QuerySpec | None = None
    dataset: object = None
    name: str = ""  # the chart's or query's name
    problem: str = ""


def tile_source(workspace, tile: DashboardTile) -> TileSource:
    """The question a tile asks, or why it can't (its chart / query / dataset was removed).
    A dataset table asks for the dataset's rows themselves (a query with no Group by and no
    Values), so filters, clicks and export work as for a query table."""
    if tile.kind not in QUERY_KINDS:
        return TileSource()
    if tile.kind == "table" and tile.source == "dataset":
        dataset = workspace.datasets.get(tile.dataset_id)
        if dataset is None:
            return TileSource(problem="This dataset was removed. Remove the block, or add another.")
        return TileSource(QuerySpec(dataset_id=dataset.dataset_id), dataset, dataset.name)
    if tile.kind == "chart":
        chart = workspace.charts.get(tile.chart_id)
        if chart is None:
            return TileSource(problem="This chart was removed. Remove the tile, or add another.")
        spec, name = workspace.chart_query(chart), chart.name
        if spec is None:
            return TileSource(
                name=name, problem=f"The query the chart “{name}” follows was removed."
            )
    else:
        query = workspace.queries.get(tile.query_id)
        if query is None:
            return TileSource(problem="This query was removed. Remove the tile, or add another.")
        spec, name = query.spec, query.name
    if any(i not in workspace.datasets for i in spec_dataset_ids(spec)):
        return TileSource(name=name, problem=f"The data “{name}” uses was removed.")
    return TileSource(spec, workspace.datasets[spec.dataset_id], name)


def source_datasets(workspace, source: TileSource) -> list:
    """Every dataset a tile's question reads (an SQL query may read several)."""
    if source.spec is None:
        return []
    return [workspace.datasets[i] for i in spec_dataset_ids(source.spec)]


def value_choices(workspace, query) -> list[tuple[str, str]]:
    """(value key, label) of a saved query's numbers, for KPIs and note values. An SQL
    query's numbers are its number columns, keyed by column name (call under the lock)."""
    if is_sql(query.spec):
        plan = sql_query.plan_sql(workspace, query.spec)
        return [(key, column.label) for key, column in sql_query.value_columns(plan)]
    dataset = workspace.datasets.get(query.spec.dataset_id)
    if dataset is None:
        return []
    catalog = querying.field_catalog(dataset)
    return [
        (item.key, querying.value_label(item, catalog))
        for item in query.spec.values
        if not measures.is_window(item.agg)  # % of Total of one grand total is always 100%
    ]


def has_value(workspace, query, value_key: str, memo: dict | None = None) -> bool:
    """`memo`: {query id: choices}, so checking many note values plans each query once."""
    memo = {} if memo is None else memo
    if query.query_id not in memo:
        memo[query.query_id] = value_choices(workspace, query)
    return any(key == value_key for key, _ in memo[query.query_id])


def value_tile(tile: DashboardTile, value: NoteValue) -> DashboardTile:
    """A note's live value, asked like a KPI tile. It keeps the note's id, so the note is
    never "its own" clicked chart."""
    return DashboardTile(tile.tile_id, "kpi", query_id=value.query_id, value_key=value.value_key)


def query_tiles(tile: DashboardTile) -> list[DashboardTile]:
    """The tiles whose questions this tile shows: itself, or a note's live values (none for a
    filter or flag block)."""
    if tile.kind == "note":
        return [value_tile(tile, value) for value in tile.values]
    return [tile] if tile.kind in QUERY_KINDS else []


@dataclass
class FieldChoice:
    name: str
    kind: str  # the profile kind, e.g. integer
    kind_class: str  # number | date | text | boolean
    dataset_id: int  # the first dataset with it (its values fill the tick list)


def usable_fields(dataset) -> list:
    """The fields (FieldInfo) a filter can test: not broken, not per-group formulas."""
    return [
        info
        for info in querying.field_catalog(dataset).values()
        if not info.error and not info.is_total
    ]


def dataset_names(workspace, dashboard: Dashboard) -> set[str]:
    """The (casefolded) names of the datasets the dashboard's blocks read: flag blocks show
    the flags of these datasets."""
    names = set()
    for asked in [part for tile in dashboard.tiles for part in query_tiles(tile)]:
        for dataset in source_datasets(workspace, tile_source(workspace, asked)):
            names.add(dataset.name.casefold())
    return names


def dashboard_fields(workspace, dashboard: Dashboard) -> dict[str, FieldChoice]:
    """Every field of the dashboard's datasets, merged by name. The first dataset with a
    field sets its type (a tile where it has another type is not filtered by it)."""
    fields: dict[str, FieldChoice] = {}
    seen = set()
    for asked in [part for tile in dashboard.tiles for part in query_tiles(tile)]:
        source = tile_source(workspace, asked)  # a note: each live value's query
        for dataset in source_datasets(workspace, source):
            if dataset.dataset_id in seen:
                continue
            seen.add(dataset.dataset_id)
            for info in usable_fields(dataset):
                fields.setdefault(
                    info.name,
                    FieldChoice(info.name, info.kind, info.kind_class, dataset.dataset_id),
                )
    return fields


def filter_ready(item: FilterItem) -> bool:
    """Is a filter filled in enough to use? e.g. "is one of" with nothing ticked is not."""
    values = [value for value in item.values if value.strip()]
    if item.op in ("in", "not_in"):
        return bool(values)
    if item.op in NEEDS_TEXT:
        return bool(item.values and item.values[0].strip())
    if item.op == "between":
        return bool(values)
    return bool(item.op)


# ---------- click-to-filter ----------


@dataclass
class Click:
    """A clicked bar / slice / point: field = value on every other tile."""

    tile: int  # the chart tile clicked (it is not filtered by its own click)
    column: str
    part: str  # a date part, e.g. month ("" = the value itself)
    kind: str  # the field's kind class on the clicked chart
    value: str | None  # the raw value ("2026-04-01", "Delhi"); None = blank
    label: str = ""  # as shown, e.g. "Apr 2026"


def read_clicks(raw: str) -> list[Click]:
    """The page's click filters (JSON). Anything odd is dropped, never trusted."""
    try:
        items = json.loads(raw or "[]")
    except (TypeError, ValueError):
        logger.info("Click filters ignored: not JSON")
        return []
    clicks = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        tile, column, part = item.get("tile"), item.get("column"), item.get("part") or ""
        kind, value = item.get("kind"), item.get("value")
        if not isinstance(tile, int) or not isinstance(column, str) or not column:
            continue
        if part not in DATE_PARTS and part != "":
            continue
        if kind not in ("number", "date", "text", "boolean"):
            continue
        if value is not None and not isinstance(value, str):
            continue
        label = item.get("label") if isinstance(item.get("label"), str) else ""
        clicks.append(Click(tile, column[:200], part, kind, value and value[:200], label[:200]))
    return clicks[:MAX_CLICKS]


def _month_end(start: date, months: int) -> date:
    """The last day of the month `months - 1` after `start`'s month."""
    year, month = divmod(start.month - 1 + months, 12)
    return date(start.year + year, month + 1, 1) - timedelta(days=1)


def period_range(part: str, raw: str) -> tuple[date, date] | None:
    """The first and last day a date group stands for, e.g. month 2026-04-01 → 1–30 Apr."""
    try:
        if part in ("year", "fy"):
            year = int(raw)
            if part == "year":
                return date(year, 1, 1), date(year, 12, 31)
            return date(year, 4, 1), date(year + 1, 3, 31)
        day = date.fromisoformat(raw[:10])
    except (TypeError, ValueError):
        logger.info("Click on %s value %r: not a date", part, raw)
        return None
    if part == "week":
        return day, day + timedelta(days=6)
    if part == "month":
        return day.replace(day=1), _month_end(day, 1)
    if part in ("quarter", "fy_quarter"):
        start = day.replace(day=1)
        return start, _month_end(start, 3)
    return day, day


def click_filter(click: Click) -> FilterItem | None:
    """The filter a click puts on the other tiles."""
    item = FilterItem("", click.column)
    if click.value is None:
        item.op = "blank"
    elif click.part or click.kind == "date":
        found = period_range(click.part or "day", click.value)
        if found is None:
            return None
        item.op, item.values = "between", [found[0].isoformat(), found[1].isoformat()]
    elif click.kind == "number":
        item.op, item.values = "eq", [click.value]
    elif click.kind == "boolean":
        item.op = "yes" if click.value == "true" else "no"
    else:
        item.op, item.values = "in", [click.value]
    return item


def _raw_text(value) -> str | None:
    """A result cell as the text a click sends back (dates as yyyy-mm-dd)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _click_side(query: QuerySpec, plan, rows, key: str, catalog) -> dict | None:
    """{column, part, kind, title, values: {label shown: raw value}} for one chart field."""
    index = next((i for i, item in enumerate(query.groups) if item.key == key), None)
    if index is None:
        return None
    item = query.groups[index]
    column = next((c for c in plan.columns if c.key == f"g{index}"), None)
    info = catalog.get(item.column)
    if column is None or info is None or info.error:
        return None
    values: dict[str, str | None] = {}
    for row in rows:
        if len(values) >= MAX_CLICK_VALUES:
            break
        values.setdefault(
            querying.format_value(row[column.key], column), _raw_text(row[column.key])
        )
    return {
        "column": item.column,
        "part": column.date_part,
        "kind": info.kind_class,
        "title": column.label,
        "values": values,
    }


def click_map(chart, query: QuerySpec, plan, rows, catalog) -> dict:
    """What the page needs to turn a click on this chart into filters."""
    series = None
    if chart.series and chart.chart_type not in charting.ROUND:
        series = _click_side(query, plan, rows, chart.series, catalog)
    return {
        "x": _click_side(query, plan, rows, chart.x, catalog),
        "series": series,
        "scatter": chart.chart_type == "scatter",
    }


# ---------- drawing a tile ----------


@dataclass
class TileView:
    tile: DashboardTile
    name: str = ""
    problem: str = ""
    notes: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # e.g. "Not filtered by Branch (…)"
    filtered_by: list[str] = field(default_factory=list)  # fields filtering this tile
    option: dict | None = None  # chart
    click: dict | None = None  # chart
    result: object = None  # table: a QueryResult
    kpi_label: str = ""
    kpi_value: str = ""
    note_html: str = ""  # note: the formatted text with its live values


def _add_filters(spec, catalog, wanted, view: TileView) -> None:
    """Add (filter, kind class) pairs to the tile's query as "All of these" rules."""
    for index, (item, kind) in enumerate(wanted):
        info = catalog.get(item.column)
        if info is None or info.error or info.is_total:
            reason = "no such field"
        elif info.kind_class != kind:
            reason = f"it is {querying.KIND_WORDS.get(info.kind, info.kind)} here"
        else:
            spec.filters.append(
                FilterItem(f"dash{index}", item.column, "", item.op, list(item.values))
            )
            if item.column not in view.filtered_by:
                view.filtered_by.append(item.column)
            continue
        text = f"Not filtered by {item.column} ({reason})"
        if text not in view.skipped:
            view.skipped.append(text)


def tile_query(workspace, dashboard, tile, fields, clicks, view: TileView):
    """(query with the common filters, its tab's Filter blocks and the clicks made in its tab
    added, dataset, catalog), or None when the tile has no query or its source is gone
    (view.problem says why)."""
    if tile.kind not in QUERY_KINDS:
        return None
    source = tile_source(workspace, tile)
    view.name, view.problem = source.name, source.problem
    if source.problem:
        return None
    dataset = source.dataset
    spec = copy.deepcopy(source.spec)
    if is_sql(spec):  # filters go on its tables' rows (sql_query.plan_sql)
        catalog = sql_query.catalog(workspace, spec)
    else:
        catalog = querying.field_catalog(dataset)
    tab = tab_of(dashboard, tile.tile_id)
    tab_filters = [block.filter for block in tab_filter_blocks(dashboard, tab)]
    wanted = [
        (item, fields[item.column].kind_class)
        for item in [*dashboard.filters, *tab_filters]
        if item.column in fields and filter_ready(item)
    ]
    # a click made in another tab is not used here (the page sends only its tab's clicks)
    elsewhere = {
        tile_id for other in dashboard.tabs if other is not tab for tile_id in tab_tile_ids(other)
    }
    for click in clicks:
        if click.tile != tile.tile_id and click.tile not in elsewhere:
            made = click_filter(click)
            if made is not None:
                wanted.append((made, click.kind))
    _add_filters(spec, catalog, wanted, view)
    return spec, dataset, catalog


def build_tile(workspace, dashboard, tile, fields, clicks, today=None) -> TileView:
    """Everything one tile shows, with the dashboard's filters and the page's clicks."""
    view = TileView(tile)
    if tile.kind not in QUERY_KINDS and tile.kind != "note":
        return view  # a filter or flag block: drawn by the page (dashboard_views)
    if tile.kind == "note":
        shown = _note_values(workspace, dashboard, tile, fields, clicks, view, today)
        view.note_html = render_note(tile.text, shown)
        return view
    found = tile_query(workspace, dashboard, tile, fields, clicks, view)
    if found is None:
        return view
    spec, dataset, catalog = found

    if tile.kind == "kpi":
        _kpi(workspace, tile, spec, dataset, catalog, view, today)
        return view
    plan = sql_query.plan_any(workspace, spec, dataset, today=today, catalog=catalog)
    if not plan.ok:
        view.problem = " ".join(plan.problems) or "The query has nothing to show yet."
        return view
    try:
        result = querying.run_query(workspace.connection, plan, getattr(spec, "top_n", None))
    except QueryFailed as error:
        view.problem = str(error)
        return view
    view.notes = [note for note in plan.notes + result.notes if note != querying.RECORDS_NOTE]
    if tile.kind == "table":
        view.result = result
        return view

    saved = workspace.charts[tile.chart_id]
    chart = copy.deepcopy(saved.spec)  # build_chart points it at fields the query still has
    chart_spec, chart_plan, rows = spec, plan, result.rows
    if is_sql(spec):  # label columns → X / colours, number columns → values
        chart_spec, chart_plan, rows = sql_query.chart_parts(plan, result.rows)
    elif plan.across is not None:
        chart_spec = querying.long_spec(spec)
        chart_plan = querying.plan_query(chart_spec, dataset, today=today, catalog=catalog)
        rows = result.long_rows
    built = charting.build_chart(chart, chart_spec, chart_plan, rows)
    view.notes = [*view.notes, *built.notes]
    if built.problems:
        view.problem = " ".join(built.problems)
        return view
    view.option = built.option
    view.click = click_map(chart, chart_spec, chart_plan, rows, catalog)
    return view


def kpi_spec(spec: QuerySpec, value_key: str) -> QuerySpec | None:
    """The question a KPI asks: one value's grand total over the rows passing the row filters
    (Group by, Across, sorts, Top N and total filters are left out). An SQL query is
    asked as it is: the KPI reads its first row."""
    if is_sql(spec):
        return copy.deepcopy(spec)
    item = next((value for value in spec.values if value.key == value_key), None)
    if item is None:
        return None
    return QuerySpec(
        dataset_id=spec.dataset_id,
        values=[copy.deepcopy(item)],
        filters=[copy.deepcopy(f) for f in spec.filters if not f.value_key],
    )


def _kpi(workspace, tile, spec, dataset, catalog, view: TileView, today) -> None:
    if is_sql(spec):
        _sql_kpi(workspace, tile, spec, view, today)
        return
    question = kpi_spec(spec, tile.value_key)
    if question is None:
        view.problem = f"The value this KPI showed is no longer in the query “{view.name}”."
        return
    plan = querying.plan_query(question, dataset, today=today, catalog=catalog)
    if not plan.ok:
        view.problem = " ".join(plan.problems) or "The query has nothing to show yet."
        return
    try:
        result = querying.run_query(workspace.connection, plan)
    except QueryFailed as error:
        view.problem = str(error)
        return
    column = plan.columns[0]
    value = result.rows[0][column.key] if result.rows else None
    view.kpi_label = tile.title or column.label
    view.kpi_value = querying.format_value(value, column) or "—"
    view.notes = plan.notes


def _sql_kpi(workspace, tile, spec, view: TileView, today) -> None:
    """An SQL query's KPI: the chosen number column of its first row."""
    plan = sql_query.plan_sql(workspace, spec, today=today)
    if not plan.ok:
        view.problem = " ".join(plan.problems)
        logger.info("SQL KPI tile %s not shown: %s", tile.tile_id, view.problem)
        return
    column = dict(sql_query.value_columns(plan)).get(tile.value_key)
    if column is None:
        view.problem = f"The number this KPI showed is no longer in the query “{view.name}”."
        logger.info("SQL KPI tile %s: value %s gone", tile.tile_id, tile.value_key)
        return
    try:
        result = querying.run_query(workspace.connection, plan)
    except QueryFailed as error:
        view.problem = str(error)
        return
    value = result.rows[0][column.key] if result.rows else None
    view.kpi_label = tile.title or column.label
    view.kpi_value = querying.format_value(value, column) or "—"
    view.notes = list(plan.notes)
    if len(result.rows) > 1:
        view.notes.append(
            f"The query gives {len(result.rows):,} rows: the KPI uses the first row only."
        )


# ---------- notes: simple formatting and live values ----------


@dataclass
class ShownValue:
    text: str = ""  # e.g. ₹ 1,245.50
    problem: str = ""
    gone: bool = False  # its query, value or data was removed
    name: str = ""  # the query's name


def _note_values(workspace, dashboard, tile, fields, clicks, view, today) -> dict:
    """{label: ShownValue} for a note's live values, each worked out like a KPI with the
    dashboard's filters and the page's clicks. Their badges and notes go on the note."""
    shown = {}
    for value in tile.values:
        part = TileView(value_tile(tile, value))
        found = tile_query(workspace, dashboard, part.tile, fields, clicks, part)
        gone = found is None or kpi_spec(found[0], value.value_key) is None
        if found is not None:
            _kpi(workspace, part.tile, *found, part, today)
        shown[value.label] = ShownValue(part.kpi_value, part.problem, gone, part.name)
        if part.problem:
            logger.info("Note %s value %r not shown: %s", tile.tile_id, value.label, part.problem)
        view.filtered_by += [name for name in part.filtered_by if name not in view.filtered_by]
        view.skipped += [text for text in part.skipped if text not in view.skipped]
        view.notes += [text for text in part.notes if text not in view.notes]
    return shown


TOKEN = re.compile(r"\[\[([^\[\]\n]{1,100})\]\]")  # [[Avg of Selling price]]
# a line's size: the mark at its start → (name, classes). Normal has no mark.
NOTE_SIZES = {
    "# ": ("Heading", "text-xl font-bold"),
    "## ": ("Large", "text-base font-semibold"),
    "-# ": ("Small", "text-xs"),
}
_MARKS = [  # on escaped text; bold first, then underline (__) before italic (_)
    (re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*"), r"<strong>\1</strong>"),
    (re.compile(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)"), r"<u>\1</u>"),
    (re.compile(r"(?<!\w)_(?=[^\s_])(.+?)(?<=[^\s_])_(?!\w)"), r"<em>\1</em>"),
]
_LINK = re.compile(r"(<a [^>]*>.*?</a>)")
# a value's place while the line is escaped: private-use characters no one types
KEPT_OPEN, KEPT_CLOSE = "\ue000", "\ue001"
_KEPT = re.compile(KEPT_OPEN + r"(\d+)" + KEPT_CLOSE)
# a value right after a link ("https://x.com[[Total]]") gets a space before it, or urlize
# would make it part of the address
_GLUED = re.compile(r"((?:https?://|www\.)[^\s" + KEPT_OPEN + r"]*)(?=" + KEPT_OPEN + ")")
WARN = "font-semibold underline decoration-dotted"  # readable on any card colour
_BULLET = re.compile(r"^- (.*)$")
_NUMBER = re.compile(r"^(?P<number>\d{1,4})\. (.*)$")


def _value_html(label: str, shown: dict) -> str:
    """A [[label]] in the note: its value, a chip (the editor's preview), or why not."""
    if label not in shown:
        return (
            f'<span class="{WARN}" title="No live value has this name: insert it again '
            f'or fix the name">⚠ unknown value [[{escape(label)}]]</span>'
        )
    value = shown[label]
    if value is None:  # the editor's preview: no numbers worked out
        return f'<span class="badge badge-sm badge-outline">{escape(label)}</span>'
    if value.problem:
        words = "value removed" if value.gone else "no value"
        return f'<span class="{WARN}" title="{escape(value.problem)}">⚠ {words}</span>'
    return (
        f'<span class="font-semibold tabular-nums" title="{escape(label)}, from the query '
        f'“{escape(value.name)}”">{escape(value.text)}</span>'
    )


def _inline(raw: str, shown: dict) -> str:
    """One line: escaped, links clickable, **bold** _italic_ __underline__, [[values]]."""
    kept: list[str] = []

    def keep(match):
        kept.append(_value_html(match.group(1).strip(), shown))
        return f"{KEPT_OPEN}{len(kept) - 1}{KEPT_CLOSE}"

    html = urlize(_GLUED.sub(r"\1 ", TOKEN.sub(keep, raw)), nofollow=True, autoescape=True)
    parts = []
    for part in _LINK.split(html):  # marks never touch a link (its address may have _)
        if not part.startswith("<a "):
            for pattern, tag in _MARKS:
                part = pattern.sub(tag, part)
        parts.append(part)
    return _KEPT.sub(lambda match: kept[int(match.group(1))], "".join(parts))


def render_note(text: str, shown: dict) -> SafeString:
    """A note's text as safe HTML. Everything is escaped first; only these marks become
    styles, so a pasted <script> stays text:

        # Heading   ## Large   -# Small   - bullet   1. numbered
        **bold**  _italic_  __underline__  [[Avg of Price]] → ₹ 1,245.50

    A plain old note (no marks) looks as before: lines kept, links clickable.
    shown: {label: ShownValue}; a None value is the editor's preview (shown as a chip)."""
    blocks: list[str] = []
    lines: list[str] = []  # plain lines, joined with <br>
    items: list[str] = []  # list items
    list_tag = ""
    list_start = 1  # a numbered list keeps its first number: 5. 6. stays 5. 6.

    def flush():
        nonlocal list_tag
        if lines:
            blocks.append("<div>" + "<br>".join(lines) + "</div>")
            lines.clear()
        if items:
            classes = "list-disc" if list_tag == "ul" else "list-decimal"
            start = f' start="{list_start}"' if list_tag == "ol" and list_start != 1 else ""
            html = "".join(items)
            blocks.append(f'<{list_tag}{start} class="{classes} pl-5">{html}</{list_tag}>')
            items.clear()
        list_tag = ""

    for raw in (text or "").splitlines():
        size = next((mark for mark in NOTE_SIZES if raw.startswith(mark)), None)
        item = _BULLET.match(raw) or _NUMBER.match(raw)
        if size:
            flush()
            classes = NOTE_SIZES[size][1]
            blocks.append(f'<div class="{classes}">{_inline(raw[len(size) :], shown)}</div>')
        elif item:
            tag = "ul" if raw.startswith("- ") else "ol"
            if list_tag != tag:
                flush()
                list_tag = tag
                list_start = int(item.group("number")) if tag == "ol" else 1
            items.append(f"<li>{_inline(item.groups()[-1], shown)}</li>")
        else:
            if items:
                flush()
            lines.append(_inline(raw, shown))
    flush()
    return mark_safe("".join(blocks))  # every piece is escaped above


def kpi_choices(workspace) -> list[tuple[str, str]]:
    """("query id:value key", "Query name — Value") for the KPI picker."""
    choices = []
    for query in workspace.queries.values():
        for key, label in value_choices(workspace, query):
            choices.append((f"{query.query_id}:{key}", f"{query.name} — {label}"))
    return choices

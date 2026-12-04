"""Phase B1: the dashboard builder. Rows of 1 to 5 equal blocks, tabs, common and tab filters,
dataset tables with the datatable toolbar, the Exceptions & Flags tab, old dashboards and
recipes, the HTML export."""

import json

import pytest
from django.urls import reverse

from my_insights import dashboard as dash
from my_insights.loading import load_file
from my_insights.models import Flag, Rule
from my_insights.recipe import apply_recipe, guess_matches, read_recipe, to_recipe
from my_insights.workspace import (
    Dashboard,
    DashboardTile,
    FilterItem,
    GroupItem,
    QuerySpec,
    SavedQuery,
    ValueItem,
    store,
)
from tests.conftest import insights_settings
from tests.test_querying import HTMX, ITEMS, SALES, upload

pytestmark = pytest.mark.django_db  # the pages keep the workspace in the session


def url(name, *args):
    return reverse(f"my_insights:{name}", args=args)


@pytest.fixture
def board(workspace):
    """Sales and items loaded, "By branch" (Sum of Amount per branch) and "Names" saved, and
    an empty dashboard with no flags tab."""
    sales = load_file(workspace, "sales.csv", SALES)[0]
    items = load_file(workspace, "items.csv", ITEMS)[0]
    by_branch = QuerySpec(
        sales.dataset_id,
        groups=[GroupItem("b", "Branch")],
        values=[ValueItem("amt", "Amount", "sum")],
    )
    names = QuerySpec(items.dataset_id, groups=[GroupItem("n", "Name")])
    workspace.queries[1] = SavedQuery(1, "By branch", by_branch)
    workspace.queries[2] = SavedQuery(2, "Names", names)
    made = dash.create(workspace, "Review", flags=False)
    return workspace, sales, items, made


def draw(workspace, board, tile, clicks=()):
    fields = dash.dashboard_fields(workspace, board)
    return dash.build_tile(workspace, board, tile, fields, list(clicks))


def total(workspace, board, tile, clicks=()):
    return draw(workspace, board, tile, clicks).card_value


# ---------- rows and blocks ----------


def test_blocks_share_a_row_up_to_five(board):
    _, _, _, board = board
    first = dash.add_tile(board, "card", query_id=1, value_key="amt")
    row = dash.row_of(board, first.tile_id)
    for _ in range(4):
        dash.add_tile(board, "card", query_id=1, value_key="amt", row_id=row.row_id)
    assert len(row.tile_ids) == dash.MAX_BLOCKS  # 5 blocks → 20% each
    sixth = dash.add_tile(board, "card", query_id=1, value_key="amt", row_id=row.row_id)
    assert dash.row_of(board, sixth.tile_id) is not row  # a full row: a new row instead
    assert len(board.tabs[0].rows) == 2


def test_widths_share_out_on_the_page(client):
    workspace, page_board = _client_board(client)
    first = dash.add_tile(page_board, "table", source="dataset", dataset_id=_sales(workspace))
    row = dash.row_of(page_board, first.tile_id)
    for _ in range(2):
        dash.add_tile(page_board, "note", text="Hi", row_id=row.row_id)
    page = client.get(url("dashboard", page_board.dashboard_id) + "?edit=1").content.decode()
    assert "3 of 5 blocks · 33% each" in page
    assert page.count("md:flex-1 md:basis-0") == 3  # equal widths; full width on a phone


def test_dragging_into_a_full_row_is_refused(board):
    _, _, _, board = board
    full = dash.add_tile(board, "note", text="a")
    row = dash.row_of(board, full.tile_id)
    for _ in range(4):
        dash.add_tile(board, "note", text="b", row_id=row.row_id)
    other = dash.add_tile(board, "table", query_id=1)
    other_row = dash.row_of(board, other.tile_id)
    places = [(row.row_id, i) for i in row.tile_ids] + [(row.row_id, other.tile_id)]
    assert dash.set_places(board, board.tabs[0], places) == dash.FULL_ROW
    assert other_row.tile_ids == [other.tile_id] and len(row.tile_ids) == 5  # nothing moved


def test_a_moved_block_takes_its_new_rows_size(board):
    _, _, _, board = board
    kpi = dash.add_tile(board, "card", query_id=1, value_key="amt")  # a row of S
    chart_row = dash.row_of(board, dash.add_tile(board, "table", query_id=1).tile_id)
    chart_row.height = "L"
    kpi_row = dash.row_of(board, kpi.tile_id)
    places = [(chart_row.row_id, chart_row.tile_ids[0]), (chart_row.row_id, kpi.tile_id)]
    assert dash.set_places(board, board.tabs[0], places) == ""
    assert dash.row_of(board, kpi.tile_id) is chart_row and kpi_row.tile_ids == []
    assert dash.row_of(board, kpi.tile_id).height == "L"  # 2 blocks of 50%, both L


def test_rows_move_up_and_down_and_are_removed_with_their_blocks(board):
    _, _, _, board = board
    one = dash.add_tile(board, "note", text="one")
    two = dash.add_tile(board, "note", text="two")
    tab = board.tabs[0]
    first, second = tab.rows
    dash.move_row(tab, first.row_id, -1)  # the first row can't go up
    assert tab.rows == [first, second]
    dash.move_row(tab, first.row_id, 1)
    assert tab.rows == [second, first]
    dash.remove_row(board, tab, second.row_id)
    assert [t.tile_id for t in board.tiles] == [one.tile_id] and tab.rows == [first]
    assert two.tile_id not in dash.tab_tile_ids(tab)


def test_row_buttons_on_the_page(client):
    workspace, page_board = _client_board(client)
    note = dash.add_tile(page_board, "note", text="one")
    dash.add_tile(page_board, "note", text="two")
    tab = page_board.tabs[0]
    layout = url("dashboard_layout", page_board.dashboard_id)
    client.post(layout, {"tab": tab.tab_id, "action": "add_row"}, headers=HTMX)
    assert len(tab.rows) == 3 and tab.rows[-1].tile_ids == []
    page = client.get(url("dashboard", page_board.dashboard_id) + "?edit=1").content.decode()
    assert "Empty row. Drag a block here" in page and "＋ Add row" in page
    client.post(
        layout, {"tab": tab.tab_id, "action": f"row_down:{tab.rows[0].row_id}"}, headers=HTMX
    )
    assert tab.rows[1].tile_ids == [note.tile_id]
    client.post(
        layout, {"tab": tab.tab_id, "action": f"row_remove:{tab.rows[1].row_id}"}, headers=HTMX
    )
    assert note.tile_id not in [t.tile_id for t in page_board.tiles]
    # a full row: + Add block is refused with a message
    row = tab.rows[0]
    for _ in range(5 - len(row.tile_ids)):
        dash.add_tile(page_board, "note", text="x", row_id=row.row_id)
    client.post(
        url("tile_add", page_board.dashboard_id),
        {"tab": tab.tab_id, "row_id": row.row_id, "kind": "note", "t0_text": "sixth"},
    )
    assert len(row.tile_ids) == 5 and "This row is full" in workspace.notice


def test_drag_on_the_page_refuses_a_full_row(client):
    _, page_board = _client_board(client)
    full = dash.add_tile(page_board, "note", text="a")
    row = dash.row_of(page_board, full.tile_id)
    for _ in range(4):
        dash.add_tile(page_board, "note", text="b", row_id=row.row_id)
    extra = dash.add_tile(page_board, "note", text="c")
    tab = page_board.tabs[0]
    places = [f"{row.row_id}:{i}" for i in [*row.tile_ids, extra.tile_id]]
    response = client.post(
        url("dashboard_layout", page_board.dashboard_id),
        {"tab": tab.tab_id, "place": places},
        headers=HTMX,
    )
    assert "This row is full (5 blocks). Drop it in another row." in response.content.decode()
    assert len(row.tile_ids) == 5


# ---------- tabs ----------


def test_tabs_add_rename_move_and_delete(board):
    _, _, _, board = board
    overview = board.tabs[0]
    assert overview.name == "Overview"
    sales, problem = dash.add_tab(board)
    assert problem == "" and sales.name == "Tab 2"
    dash.add_tile(board, "note", text="in tab 2", tab_id=sales.tab_id)
    assert dash.tab_name_error(board, "overview", ignore_id=sales.tab_id).startswith("Another")
    dash.move_tab(board, sales.tab_id, -1)
    assert board.tabs == [sales, overview]
    assert dash.remove_tab(board, sales.tab_id) == ""
    assert board.tabs == [overview] and board.tiles == []  # its blocks went with it
    assert dash.remove_tab(board, overview.tab_id) == "A dashboard keeps at least one tab."
    for _ in range(dash.MAX_TABS - 1):
        dash.add_tab(board)
    assert dash.add_tab(board) == (None, "A dashboard can have 10 tabs. Delete one first.")


def test_tab_buttons_on_the_page(client):
    workspace, page_board = _client_board(client)
    tabs = url("dashboard_tab", page_board.dashboard_id)
    first = page_board.tabs[0]
    response = client.post(tabs, {"tab": first.tab_id, "action": "add"})
    second = page_board.tabs[1]
    assert response.url.endswith(f"?edit=1&tab={second.tab_id}")  # the new tab opens
    client.post(tabs, {"tab": second.tab_id, "action": "rename", "name": "  Sales   team "})
    assert second.name == "Sales team"
    client.post(tabs, {"tab": second.tab_id, "action": "rename", "name": "OVERVIEW"})
    assert second.name == "Sales team" and "already called" in workspace.notice
    client.post(tabs, {"tab": second.tab_id, "action": "left"})
    assert page_board.tabs == [second, first]
    client.post(tabs, {"tab": second.tab_id, "action": "remove"})
    assert page_board.tabs == [first]
    client.post(tabs, {"tab": first.tab_id, "action": "remove"})
    assert page_board.tabs == [first] and "at least one tab" in workspace.notice


def test_the_address_opens_a_tab_and_only_its_blocks_load(client):
    _, page_board = _client_board(client)
    dash.add_tile(page_board, "note", text="Overview note")
    second, _ = dash.add_tab(page_board, "Sales")
    there = dash.add_tile(page_board, "note", text="Sales note", tab_id=second.tab_id)
    page = client.get(url("dashboard", page_board.dashboard_id)).content.decode()
    assert 'role="tablist"' in page and "Overview" in page and "Sales" in page
    assert f'data-tile="{there.tile_id}"' not in page  # the first tab opens
    page = client.get(url("dashboard", page_board.dashboard_id) + f"?tab={second.tab_id}")
    html = page.content.decode()
    assert f'data-tile="{there.tile_id}"' in html and "tab-active" in html


def test_a_block_moves_to_another_tab(board):
    _, _, _, board = board
    note = dash.add_tile(board, "note", text="moving")
    dash.row_of(board, note.tile_id).height = "L"
    other, _ = dash.add_tab(board, "Other")
    assert dash.move_to_tab(board, note.tile_id, other.tab_id) == ""
    assert dash.tab_of(board, note.tile_id) is other
    assert dash.row_of(board, note.tile_id).height == "L"  # keeps its row's height
    assert dash.move_to_tab(board, note.tile_id, other.tab_id).startswith("The block is")


# ---------- filters ----------


def test_common_filters_reach_every_tab_and_tab_filters_only_their_own(board):
    workspace, _, _, board = board
    here = dash.add_tile(board, "card", query_id=1, value_key="amt")
    other, _ = dash.add_tab(board, "Other")
    there = dash.add_tile(board, "card", query_id=1, value_key="amt", tab_id=other.tab_id)
    assert total(workspace, board, here) == "450"
    board.filters = [FilterItem("c1", "Item", "", "in", ["A1"])]  # common: every tab
    assert total(workspace, board, here) == total(workspace, board, there) == "300"
    # a Filter block in the first tab only: Branch is one of MUM
    dash.add_tile(
        board, "filter", filter=FilterItem("t1", "Branch", "", "in", ["MUM"]), tab_id=None
    )
    assert total(workspace, board, here) == "300"  # A1 AND MUM (both A1 sales are MUM)
    board.filters = []
    assert total(workspace, board, here) == "370"  # MUM and mum (any capitals): 100+200+70
    assert total(workspace, board, there) == "450"  # the other tab is not filtered


def test_common_and_tab_filters_combine_with_and(board):
    workspace, _, _, board = board
    kpi = dash.add_tile(board, "card", query_id=1, value_key="amt")
    board.filters = [FilterItem("c1", "Item", "", "in", ["B2"])]
    dash.add_tile(board, "filter", filter=FilterItem("t1", "Branch", "", "in", ["DEL"]))
    assert total(workspace, board, kpi) == "50"  # B2 sold in DEL: 50 (the other B2 has no branch)


def test_a_filter_on_a_missing_field_shows_a_note(board):
    workspace, _, _, board = board
    names = dash.add_tile(board, "table", query_id=2)
    dash.add_tile(board, "card", query_id=1, value_key="amt")
    dash.add_tile(board, "filter", filter=FilterItem("t1", "Branch", "", "in", ["MUM"]))
    view = draw(workspace, board, names)
    assert view.skipped == ["Not filtered by Branch (no such field)"]


def test_clicks_stay_in_their_own_tab(board):
    workspace, _, _, board = board
    chart_like = dash.add_tile(board, "table", query_id=1)
    kpi = dash.add_tile(board, "card", query_id=1, value_key="amt")
    other, _ = dash.add_tab(board, "Other")
    away = dash.add_tile(board, "card", query_id=1, value_key="amt", tab_id=other.tab_id)
    click = [dash.Click(chart_like.tile_id, "Branch", "", "text", "DEL")]
    assert total(workspace, board, kpi, click) == "50"
    assert total(workspace, board, away, click) == "450"  # clicked in another tab


def test_filter_block_on_the_page_saves_and_names_the_field(client):
    workspace, page_board = _client_board(client)
    dash.add_tile(page_board, "table", source="dataset", dataset_id=_sales(workspace))
    tab = page_board.tabs[0]
    client.post(
        url("tile_add", page_board.dashboard_id),
        {"tab": tab.tab_id, "kind": "filter", "filter_column": "Branch"},
    )
    block = page_board.tiles[-1]
    assert block.kind == "filter" and block.filter.column == "Branch"
    html = client.get(
        url("dashboard_tile", page_board.dashboard_id, block.tile_id), headers=HTMX
    ).content.decode()
    assert "Tab filter" in html and "Choose values" in html
    key = block.filter.key
    response = client.post(
        url("tile_filter", page_board.dashboard_id, block.tile_id),
        {"filters": key, f"{key}_column": "Branch", f"{key}_op": "in", f"{key}_values": "MUM"},
        headers=HTMX,
    )
    assert block.filter.values == ["MUM"]
    trigger = json.loads(response["HX-Trigger"])
    assert trigger == {"insights-filters-changed": {"columns": ["Branch"]}}


# ---------- tables ----------


def test_a_dataset_table_shows_raw_rows_and_is_filtered(board):
    workspace, sales, _, board = board
    table = dash.add_tile(board, "table", source="dataset", dataset_id=sales.dataset_id)
    view = draw(workspace, board, table)
    assert view.name == "sales" and len(view.result.rows) == 5
    assert "Showing the rows themselves" not in " ".join(view.notes)
    board.filters = [FilterItem("c1", "Branch", "", "in", ["DEL"])]
    view = draw(workspace, board, table)
    assert [row["c2"] for row in view.result.rows] == ["B2"]  # Date, Branch, Item…
    del workspace.datasets[sales.dataset_id]
    assert "This dataset was removed" in draw(workspace, board, table).problem


def test_tables_show_the_toolbar(client):
    workspace, page_board = _client_board(client)
    query = SavedQuery(
        workspace.new_query_id(),
        "By item",
        QuerySpec(_sales(workspace), [GroupItem("i", "Item")], [ValueItem("v", "Amount", "sum")]),
    )
    workspace.queries[query.query_id] = query
    raw = dash.add_tile(page_board, "table", source="dataset", dataset_id=_sales(workspace))
    calc = dash.add_tile(page_board, "table", query_id=query.query_id)
    for tile in (raw, calc):
        html = client.get(
            url("dashboard_tile", page_board.dashboard_id, tile.tile_id), headers=HTMX
        ).content.decode()
        assert 'aria-label="Row height"' in html  # S / M / L
        assert ">Lines</button>" in html and "Choose which columns to show" in html
    dialog = client.get(url("dashboard", page_board.dashboard_id) + "?edit=1").content.decode()
    assert "Raw rows, as uploaded" in dialog and "Calculated results" in dialog


# ---------- Exceptions & Flags ----------


@pytest.mark.django_db
def test_a_new_dashboard_gets_the_flags_tab_when_exceptions_are_on(workspace):
    made = dash.create(workspace, "On")
    assert [tab.name for tab in made.tabs] == ["Overview", "Exceptions & Flags"]
    assert [t.kind for t in made.tiles] == ["flag_counts", "flag_rows"]
    assert [row.height for row in made.tabs[1].rows] == ["S", "L"]
    with insights_settings(ALLOW_EXCEPTIONS=False):
        plain = dash.create(workspace, "Off")
    assert [tab.name for tab in plain.tabs] == ["Overview"] and plain.tiles == []


@pytest.fixture
def flags(db):
    high = Rule.objects.create(name="Big", severity="high", datasets=["sales"], sql="SELECT 1")
    low = Rule.objects.create(name="Small", severity="low", datasets=["sales"], sql="SELECT 1")
    other = Rule.objects.create(name="Else", severity="high", datasets=["other"], sql="SELECT 1")
    for row_id in ("r1", "r2"):
        Flag.objects.create(
            rule=high, version=1, dataset_name="Sales", row_id=row_id, message="big"
        )
    Flag.objects.create(rule=low, version=1, dataset_name="sales", row_id="r3", message="small")
    Flag.objects.create(rule=low, version=1, dataset_name="sales", row_id="r4", status=Flag.WAIVED)
    Flag.objects.create(rule=other, version=1, dataset_name="other", row_id="r5")


def test_flag_blocks_show_this_dashboards_open_flags(client, flags):
    workspace, page_board = _client_board(client)
    dash.add_tile(page_board, "table", source="dataset", dataset_id=_sales(workspace))
    tab, _ = dash.add_flags_tab(page_board)
    counts, rows = [page_board.tile(i) for i in dash.tab_tile_ids(tab)]
    html = client.get(
        url("dashboard_tile", page_board.dashboard_id, counts.tile_id), headers=HTMX
    ).content.decode()
    assert "Open flags" in html and 'title="2 open high flags"' in html
    assert 'title="0 open medium flags"' in html and 'title="1 open low flag"' in html
    html = client.get(
        url("dashboard_tile", page_board.dashboard_id, rows.tile_id), headers=HTMX
    ).content.decode()
    assert "r1" in html and "r3" in html and "r4" not in html and "r5" not in html
    badge = client.get(url("dashboard_flag_badge", page_board.dashboard_id)).content.decode()
    assert ">3</span>" in badge
    page = client.get(url("dashboard", page_board.dashboard_id)).content.decode()
    assert "Exceptions &amp; Flags" in page
    assert url("dashboard_flag_badge", page_board.dashboard_id) in page
    # filters don't change flags: the block says so
    page_board.filters = [FilterItem("c1", "Branch", "", "in", ["DEL"])]
    html = client.get(
        url("dashboard_tile", page_board.dashboard_id, counts.tile_id), headers=HTMX
    ).content.decode()
    assert "Filters not applied" in html and 'title="2 open high flags"' in html


def test_the_flags_tab_can_be_deleted_and_added_back(client, flags):
    _, page_board = _client_board(client)
    tabs = url("dashboard_tab", page_board.dashboard_id)
    flags_tab, _ = dash.add_flags_tab(page_board)
    client.post(tabs, {"tab": flags_tab.tab_id, "action": "remove"})
    assert [t.name for t in page_board.tabs] == ["Overview"] and page_board.tiles == []
    client.post(tabs, {"tab": page_board.tabs[0].tab_id, "action": "add_flags"})
    assert [t.name for t in page_board.tabs] == ["Overview", "Exceptions & Flags"]
    with insights_settings(ALLOW_EXCEPTIONS=False):
        tile_id = page_board.tiles[0].tile_id
        html = client.get(
            url("dashboard_tile", page_board.dashboard_id, tile_id), headers=HTMX
        ).content.decode()
    assert "switched off on this server" in html


# ---------- old dashboards, recipes, export, Add to dashboard ----------


def test_an_old_dashboard_opens_as_one_tab_with_a_row_per_tile():
    old = Dashboard(
        1,
        "Old",
        tiles=[
            DashboardTile(1, "card", query_id=1, value_key="v", width="third"),
            DashboardTile(2, "card", query_id=1, value_key="v", width="third"),
            DashboardTile(3, "chart", chart_id=1, width="two_thirds", height="tall"),
            DashboardTile(4, "table", query_id=1, width="full"),
            DashboardTile(5, "note", text="Hi"),
        ],
        next_tile_id=6,
    )
    dash.fix_layout(old)
    [tab] = old.tabs
    assert tab.name == "Overview"
    assert [row.tile_ids for row in tab.rows] == [[1], [2], [3], [4], [5]]
    assert [row.height for row in tab.rows] == ["S", "S", "L", "M", "S"]
    before = [(row.row_id, row.tile_ids) for row in tab.rows]
    dash.fix_layout(old)  # safe to call again: nothing changes
    assert [(row.row_id, row.tile_ids) for row in tab.rows] == before


def test_an_old_recipe_still_loads_with_rows(board):
    workspace, _, _, board = board
    dash.add_tile(board, "card", query_id=1, value_key="amt")
    dash.add_tile(board, "table", query_id=1)
    data = to_recipe(workspace, "Old")
    for entry in data["dashboards"]:  # as a recipe saved before tabs
        entry.pop("tabs"), entry.pop("next_part_id")
    recipe = read_recipe(json.dumps(data).encode())
    [loaded] = recipe["dashboards"]
    assert [tab.name for tab in loaded.tabs] == ["Overview"]
    assert [row.tile_ids for row in loaded.tabs[0].rows] == [[1], [2]]


def test_a_new_recipe_keeps_tabs_rows_and_new_blocks(board):
    workspace, sales, _, board = board
    kpi = dash.add_tile(board, "card", query_id=1, value_key="amt")
    dash.add_tile(board, "note", text="next to it", row_id=dash.row_of(board, kpi.tile_id).row_id)
    other, _ = dash.add_tab(board, "Raw data")
    dash.add_tile(
        board, "table", source="dataset", dataset_id=sales.dataset_id, tab_id=other.tab_id
    )
    dash.add_tile(
        board, "filter", filter=FilterItem("t1", "Branch", "", "in", ["MUM"]), tab_id=other.tab_id
    )
    dash.row_of(board, kpi.tile_id).height = "L"
    recipe = read_recipe(json.dumps(to_recipe(workspace, "New")).encode())
    _, fresh = store.create()
    load_file(fresh, "sales.csv", SALES)
    load_file(fresh, "items.csv", ITEMS)
    apply_recipe(fresh, recipe, guess_matches(recipe, fresh))
    copy = next(iter(fresh.dashboards.values()))
    assert [tab.name for tab in copy.tabs] == ["Overview", "Raw data"]
    first_row = copy.tabs[0].rows[0]
    assert [copy.tile(i).kind for i in first_row.tile_ids] == ["card", "note"]
    assert first_row.height == "L"
    table, block = [copy.tile(i) for i in dash.tab_tile_ids(copy.tabs[1])]
    assert fresh.datasets[table.dataset_id].name == "sales"  # pointed at the new data
    assert block.filter.values == ["MUM"]
    view = draw(fresh, copy, table)
    assert {row["c1"] for row in view.result.rows} == {"MUM", "mum"}  # the tab filter works


def test_the_html_file_has_every_tab(client):
    _, page_board = _client_board(client)
    dash.add_tile(page_board, "note", text="First tab note")
    other, _ = dash.add_tab(page_board, "Second tab")
    dash.add_tile(page_board, "note", text="Second tab note", tab_id=other.tab_id)
    dash.add_tile(
        page_board,
        "filter",
        filter=FilterItem("t1", "Branch", "", "in", ["MUM"]),
        tab_id=other.tab_id,
    )
    html = client.post(url("dashboard_export", page_board.dashboard_id)).content.decode()
    for text in ("Overview", "Second tab", "First tab note", "Second tab note", "Tab filter"):
        assert text in html
    assert html.index("First tab note") < html.index("Second tab") < html.index("Second tab note")


def test_add_to_dashboard_lands_in_a_new_row_on_the_first_tab(client):
    workspace, page_board = _client_board(client)
    dash.add_tile(page_board, "note", text="already here")
    dash.add_tab(page_board, "Later")
    client.post(
        url("add_to_dashboard"),
        {"kind": "table", "query_id": _query(workspace), "dashboard": page_board.dashboard_id},
    )
    rows = page_board.tabs[0].rows
    assert len(rows) == 2 and rows[-1].height == "M"
    assert page_board.tile(rows[-1].tile_ids[0]).kind == "table"


# ---------- helpers ----------


def _client_board(client):
    """Sales uploaded through the page, a saved query on it, and an empty dashboard with no
    flags tab (made through the page)."""
    workspace, sales = upload(client)
    query_id = workspace.new_query_id()
    workspace.queries[query_id] = SavedQuery(
        query_id,
        "By branch",
        QuerySpec(sales.dataset_id, [GroupItem("b", "Branch")], [ValueItem("v", "Amount", "sum")]),
    )
    with insights_settings(ALLOW_EXCEPTIONS=False):
        client.post(url("dashboard_create"), {"name": "Page board"})
    page_board = next(d for d in workspace.dashboards.values() if d.name == "Page board")
    return workspace, page_board


def _sales(workspace) -> int:
    return next(d.dataset_id for d in workspace.datasets.values() if d.name == "sales")


def _query(workspace) -> int:
    return next(iter(workspace.queries))


# ---------- review fixes ----------


def test_a_removed_tab_is_never_swapped_for_another(client):
    workspace, page_board = _client_board(client)
    dash.add_tile(page_board, "note", text="keep me")
    tabs = url("dashboard_tab", page_board.dashboard_id)
    client.post(tabs, {"tab": 999, "action": "remove"})  # a tab deleted in another window
    assert len(page_board.tabs) == 1 and len(page_board.tiles) == 1
    assert "That tab was removed" in workspace.notice


def test_add_block_never_lands_in_another_tabs_row(client):
    _, page_board = _client_board(client)
    first = page_board.tabs[0]
    other, _ = dash.add_tab(page_board, "Other")
    away = dash.add_tile(page_board, "note", text="there", tab_id=other.tab_id)
    away_row = dash.row_of(page_board, away.tile_id)
    client.post(
        url("tile_add", page_board.dashboard_id),
        {"tab": first.tab_id, "row_id": away_row.row_id, "kind": "note", "t0_text": "here"},
    )
    assert away_row.tile_ids == [away.tile_id]
    assert dash.tab_of(page_board, page_board.tiles[-1].tile_id) is first


def test_nested_forms_in_edit_mode_do_not_save_the_layout(client):
    _, page_board = _client_board(client)
    page = client.get(url("dashboard", page_board.dashboard_id) + "?edit=1").content.decode()
    assert "submit[target.id === 'dashboard-grid']" in page


def test_a_kpi_is_not_offered_a_share_of_total(board):
    workspace, sales, _, _ = board
    query = SavedQuery(
        9,
        "Shares",
        QuerySpec(
            sales.dataset_id,
            groups=[GroupItem("b", "Branch")],
            values=[ValueItem("s", "Amount", "sum"), ValueItem("p", "Amount", "pct_total")],
        ),
    )
    workspace.queries[9] = query
    assert [key for key, _ in dash.value_choices(workspace, query)] == ["s"]


def test_a_saved_min_of_a_yes_no_field_stays_in_its_dropdown(workspace):
    from my_insights import querying

    data = b"Name,Paid\nA,true\nB,false\n"
    dataset = load_file(workspace, "paid.csv", data)[0]
    info = querying.field_catalog(dataset)["Paid"]
    offered = [key for key, _, _ in querying.aggregations_for(info)]
    assert "max" not in offered  # not offered for new values
    kept = [key for key, _, _ in querying.aggregations_for(info, "max")]
    assert kept[-1] == "max"  # an old "Max of Paid" keeps its choice


def test_percent_formats_keep_their_decimals_in_excel():
    from my_insights import exporting
    from my_insights.querying import ResultColumn

    def excel(number_format):
        column = ResultColumn("v0", "% of Total", "number", "", number_format, True)
        return exporting.excel_number_format(column)

    assert excel("p2") == '0.00"%"' and excel("p0") == '0"%"' and excel("p1") == '0.0"%"'

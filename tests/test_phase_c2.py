"""Phase C2 (polish): the @ list with Dataset.field rows, the Ask AI box order, chart number
formats, the filter panel (no "waiting"), and notes with saved-query values."""

import json
import re
import shutil
import subprocess

import pytest
from django.template.loader import render_to_string

from my_insights import charting
from my_insights import dashboard as dash
from my_insights.loading import load_file
from my_insights.recipe import apply_recipe, guess_matches, read_recipe, to_recipe
from my_insights.workspace import CardValue, ChartSpec, DashboardRow, FilterItem, store
from tests.test_charting import SALES_FIELDS, chart_fields, chart_option, group, value
from tests.test_charting import draw as draw_chart
from tests.test_dashboard_views import add, url
from tests.test_phase_b2 import board, draw  # noqa: F401  (board is a fixture)
from tests.test_querying import HTMX, ITEMS, SALES, post, spec_of, upload

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _plain_dashboards(no_flags_tab):
    """New dashboards here get no Exceptions & Flags tab: these tests are about tiles."""


# ---------- C2.1 the @ list ----------

GROUPS = [
    {"name": "Customers", "fields": [{"name": "No", "kind": "integer"}, {"name": "Name", "kind": "text"},
                                     {"name": "City", "kind": "text"}, {"name": "Since", "kind": "date"}]},
    {"name": "Sales", "fields": [{"name": "No", "kind": "integer"}, {"name": "Amount", "kind": "number"}]},
    {"name": "sales 2024", "fields": [{"name": "Net Amt", "kind": "number", "calc": True}]},
]  # fmt: skip

NODE_RUN = """
const groups = %(groups)s;
let ready = null, factory = null;
globalThis.document = {
  addEventListener: (name, callback) => { ready = callback; },
  getElementById: () => ({ textContent: JSON.stringify(groups) }),
};
globalThis.window = {};
globalThis.Alpine = { data: (name, made) => { factory = made; } };
%(script)s
ready();
const box = { value: "", selectionStart: 0, focus() {}, dispatchEvent() {},
  setSelectionRange(at) { this.selectionStart = at; } };
const list = factory();
const out = {};
function type(text) { box.value = text; box.selectionStart = text.length; list.look(box);
  return { open: list.open, hint: list.hint, items: list.items.map((i) => i.label) }; }
out.bare = type("Total @");
out.cust = type("Total @cust");
out.no = type("Total @no");
out.custNo = type("Total @cust.no");
out.exact = type("Total @Customers.");
type("Total @cust");
list.pick(0);  // the dataset: no space, its fields listed at once
out.pickedDataset = { value: box.value, open: list.open, hint: list.hint };
type("Total @Customers.Ci");
list.pick(0);
out.pickedField = { value: box.value, open: list.open };
type("Total @net");
out.quoted = list.items.map((i) => i.insert);
console.log(JSON.stringify(out));
"""


def run_mention_list(tmp_path) -> dict:
    """The page's @ list script, run in node with a stand-in Alpine and text box."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    html = render_to_string("my_insights/partials/mention_script.html", {"mention_data": GROUPS})
    script = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)[0]
    path = tmp_path / "mentions.js"
    path.write_text(NODE_RUN % {"groups": json.dumps(GROUPS), "script": script}, encoding="utf-8")
    done = subprocess.run(
        [node, str(path)], capture_output=True, encoding="utf-8", timeout=30, check=False
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_the_at_list_shows_datasets_with_their_fields(tmp_path):
    out = run_mention_list(tmp_path)
    # a bare @: every dataset, each with its first few fields
    assert out["bare"]["items"][:5] == [
        "Customers",
        "Customers.No",
        "Customers.Name",
        "Customers.City",
        "Sales",
    ]
    assert out["bare"]["hint"] == "🔍 Type to search datasets and fields"
    # what is typed is the search, shown at the top
    assert out["cust"]["hint"] == "🔍 cust"
    assert out["cust"]["items"] == [
        "Customers",
        "Customers.No",
        "Customers.Name",
        "Customers.City",
        "Customers.Since",
    ]
    assert out["no"]["items"] == ["Customers", "Customers.No", "Sales", "Sales.No"]
    assert out["custNo"]["items"] == ["Customers", "Customers.No"]
    # a dataset typed in full lists its fields, as before
    assert out["exact"]["items"] == ["No", "Name", "City", "Since"]


def test_picking_a_dataset_lists_its_fields_without_a_space(tmp_path):
    out = run_mention_list(tmp_path)
    assert out["pickedDataset"]["value"] == "Total @Customers."
    assert out["pickedDataset"]["open"] and out["pickedDataset"]["hint"] == "🔍 Fields of Customers"
    assert out["pickedField"] == {"value": "Total @Customers.City ", "open": False}
    assert out["quoted"] == ['@"sales 2024".', '@"sales 2024"."Net Amt"']


# ---------- C2.2 the Ask AI box order ----------


def test_the_question_comes_first_then_samples_then_notes(client):
    upload(client)
    page = client.get(url("ai")).content.decode()
    question = page.index('name="question"')
    samples = page.index('name="samples"')
    notes = page.index('name="notes"')
    assert question < samples < notes


# ---------- C2.3 chart number formats ----------


@pytest.fixture
def sales(workspace):
    return workspace, load_file(workspace, "sales.csv", SALES)[0]


def test_a_picked_number_style_goes_on_bars_and_axis(sales):
    workspace, dataset = sales
    spec = spec_of(dataset, [group("i", "Item")], [value("s", "Amount", fmt="r2")])
    chart = ChartSpec(chart_type="column", x="i", labels=True, number_style="l")
    option = draw_chart(workspace, dataset, spec, chart)[1].option
    series = option["series"][0]
    assert series["_lfmt"] == "nr:l:2" and series["_fmt"] == "r2"  # hover keeps the full number
    assert option["yAxis"][0]["_fmt"] == "nr:l:2"
    chart.number_style, chart.decimals = "k", 0
    option = draw_chart(workspace, dataset, spec, chart)[1].option
    assert option["series"][0]["_lfmt"] == "nr:k:0" and option["yAxis"][0]["_fmt"] == "nr:k:0"


def test_auto_is_the_old_look_and_percent_keeps_its_percent(sales):
    workspace, dataset = sales
    spec = spec_of(dataset, [group("i", "Item")], [value("s", "Amount")])
    option = draw_chart(workspace, dataset, spec, ChartSpec(chart_type="column", x="i"))[1].option
    assert option["series"][0]["_lfmt"] == "" and option["yAxis"][0]["_fmt"] == "short"
    full = ChartSpec(chart_type="column", x="i", number_style="full")
    assert charting.style_hint(full, "2") == "n:full:2"  # Full: the value's own decimals
    assert charting.style_hint(full, "p2") == ""  # a % value keeps its % look
    spec = spec_of(dataset, [group("i", "Item"), group("b", "Branch")], [value("s", "Amount")])
    chart = ChartSpec(
        chart_type="stacked_column", x="i", series="b", percent=True, number_style="cr"
    )
    option = draw_chart(workspace, dataset, spec, chart)[1].option
    assert option["series"][0]["_fmt"] == "pct" and option["series"][0]["_lfmt"] == ""
    assert option["yAxis"][0]["_fmt"] == "pct"


def test_the_chart_screen_saves_the_style_and_page_reads_it(client):
    _workspace, dataset = upload(client)
    fields = chart_fields(chart_labels="1", chart_number_style="m", chart_decimals="1")
    page = post(client, dataset, tab="chart", **SALES_FIELDS, **fields).content.decode()
    assert chart_option(page)["series"][0]["_lfmt"] == "n:m:1"
    assert 'name="chart_number_style"' in page and 'value="m" title="1.23 M" selected' in page
    # an unknown style or decimals is Auto
    fields = chart_fields(chart_number_style="zz", chart_decimals="7")
    page = post(client, dataset, tab="chart", **SALES_FIELDS, **fields).content.decode()
    assert chart_option(page)["series"][0]["_lfmt"] == ""
    # the page turns the hint into words
    script = render_to_string("my_insights/partials/chart_script.html")
    assert "NUMBER_STEPS" in script and 'l: [1e5, " L"]' in script


def test_a_recipe_keeps_the_style_and_cleans_a_bad_one(sales):
    workspace, dataset = sales
    from my_insights.workspace import SavedChart, SavedQuery

    spec = spec_of(dataset, [group("i", "Item")], [value("s", "Amount")])
    workspace.queries[1] = SavedQuery(1, "By item", spec)
    chart = ChartSpec(chart_type="column", x="i", number_style="cr", decimals=1)
    workspace.charts[1] = SavedChart(1, "Items", chart, query_id=1)
    data = to_recipe(workspace, "C2")
    recipe = read_recipe(json.dumps(data).encode())
    assert recipe["charts"][1].spec.number_style == "cr" and recipe["charts"][1].spec.decimals == 1
    data["charts"][0]["spec"] |= {"number_style": "zz", "decimals": 9}
    recipe = read_recipe(json.dumps(data).encode())
    assert recipe["charts"][1].spec.number_style == "" and recipe["charts"][1].spec.decimals is None


# ---------- C2.4 the filter panel ----------


@pytest.fixture
def page_board(client):
    """Sales loaded, a table of it on a dashboard, a common filter and a tab filter."""
    workspace, sales_set = upload(client)
    client.post(url("dashboard_create"), {"name": "Review"})
    board_ = next(iter(workspace.dashboards.values()))
    add(client, board_, kind="table", source="dataset", dataset_id=sales_set.dataset_id)
    return workspace, board_


def test_filters_show_in_the_panel_not_in_the_rows(page_board, client):
    _workspace, board_ = page_board
    tab = board_.tabs[0]
    client.post(
        url("tile_add", board_.dashboard_id),
        {"tab": tab.tab_id, "kind": "filter", "filter_column": "Branch"},
    )
    board_.filters = [FilterItem("c1", "Item", "", "in", [])]
    page = client.get(url("dashboard", board_.dashboard_id)).content.decode()
    assert 'id="filter-panel"' in page and "Common filters" in page and "this tab's filters" in page
    panel = page.split('id="filter-panel"', 1)[1].split("</aside>", 1)[0]
    assert url("tile_filter", board_.dashboard_id, 2) in panel  # the tab filter is in the panel
    grid = page.split('id="dashboard-grid"', 1)[1]
    assert 'data-tile="2"' not in grid and 'data-tile="1"' in grid  # and not among the blocks
    assert "waiting" not in page and "Pick a value" in page
    assert "filterPanel(" in page and "insights-filters-folded-" in page


def test_no_filters_means_no_panel_except_in_edit_mode(page_board, client):
    _, board_ = page_board
    page = client.get(url("dashboard", board_.dashboard_id)).content.decode()
    assert 'id="filter-panel"' not in page
    edit = client.get(url("dashboard", board_.dashboard_id) + "?edit=1").content.decode()
    assert 'id="filter-panel"' in edit and "＋ Common filter" in edit and "＋ Tab filter" in edit
    # a Filter is no longer a kind of block in ＋ Add block
    assert 'type="radio" name="kind" value="filter"' not in edit
    assert 'type="radio" name="kind" value="chart"' in edit


def test_an_old_filter_block_moves_out_of_its_row(page_board):
    _workspace, board_ = page_board
    filter_tile = dash.add_tile(
        board_, "filter", filter=FilterItem("t1", "Branch", "", "in", ["DEL"])
    )
    tab = board_.tabs[0]
    # an older dashboard: the Filter block shares a row with the table
    tab.rows = [DashboardRow(50, "M", [1, filter_tile.tile_id])]
    dash.fix_layout(board_)
    assert tab.rows[0].tile_ids == [1]
    assert dash.is_filter_row(board_, tab.rows[-1]) and tab.rows[-1].tile_ids == [
        filter_tile.tile_id
    ]
    dash.fix_layout(board_)  # safe to run again
    assert [row.tile_ids for row in tab.rows] == [[1], [filter_tile.tile_id]]
    # it still filters this tab's blocks
    assert dash.tab_filter_blocks(board_, tab) == [filter_tile]


def test_a_row_of_only_filters_is_not_drawn_and_moves_last(page_board, client):
    _workspace, board_ = page_board
    tab = board_.tabs[0]
    filter_tile = dash.add_tile(board_, "filter", filter=FilterItem("t1", "Branch", "", "in", []))
    tab.rows = [tab.rows[-1], tab.rows[0]]  # the filters' row first
    grid = client.get(url("dashboard", board_.dashboard_id) + "?edit=1").content.decode()
    assert grid.count('aria-label="Row ') == 1  # only the table's row is drawn
    assert tab.rows[-1].tile_ids == [filter_tile.tile_id]


def test_a_tab_filter_is_removed_from_the_panel(page_board, client):
    _, board_ = page_board
    tab = board_.tabs[0]
    client.post(
        url("tile_add", board_.dashboard_id),
        {"tab": tab.tab_id, "kind": "filter", "filter_column": "Branch"},
    )
    response = client.post(
        url("tile_remove", board_.dashboard_id, 2), {"panel": "1", "tab": tab.tab_id}, headers=HTMX
    )
    assert response["HX-Redirect"].endswith(f"?edit=1&tab={tab.tab_id}")
    assert [t.kind for t in board_.tiles] == ["table"]


def test_a_tab_filter_change_still_reloads_its_blocks(page_board, client):
    _, board_ = page_board
    tab = board_.tabs[0]
    client.post(
        url("tile_add", board_.dashboard_id),
        {"tab": tab.tab_id, "kind": "filter", "filter_column": "Branch"},
    )
    key = board_.tiles[1].filter.key
    response = client.post(
        url("tile_filter", board_.dashboard_id, 2),
        {"filters": key, f"{key}_column": "Branch", f"{key}_op": "in", f"{key}_values": "MUM"},
        headers=HTMX,
    )
    assert json.loads(response["HX-Trigger"]) == {
        "insights-filters-changed": {"columns": ["Branch"]}
    }
    html = response.content.decode()
    assert html.lstrip().startswith("<form") and 'hx-target="this" hx-swap="outerHTML"' in html


# ---------- C2.5 notes with saved-query values ----------


def note(board_, text, values=(), dataset_id=None):
    return dash.add_tile(board_, "note", text=text, values=list(values), dataset_id=dataset_id)


def test_a_note_shows_a_saved_query_value_like_a_card(board):  # noqa: F811
    workspace, _, _, board_ = board
    picked = CardValue("", "", "Total qty", query_id=1, value_key="qty")
    tile = note(board_, "Qty {Total qty}, sales {By branch — Sum of Amount}", [picked])
    html = draw(workspace, board_, tile).note_html
    assert ">20</span>" in html and ">450</span>" in html  # the query's totals, groups left out
    assert "from By branch" in html  # the hover names the query
    assert dash.query_tiles(tile)  # works with no dataset picked


def test_typed_query_values_any_case_and_dash(board):  # noqa: F811
    workspace, _, _, board_ = board
    tile = note(board_, "{by branch - sum of qty} {By branch — Average of Qty} {By branchy — x}")
    html = draw(workspace, board_, tile).note_html
    assert ">20</span>" in html
    assert (
        "No value “Average of Qty” in the query “By branch”. It has: Sum of Amount, Sum of Qty."
        in html
    )
    assert html.endswith("{By branchy — x}</div>")  # no such query, and not "X of Y": plain text


def test_query_and_dataset_values_mix_and_follow_filters(board):  # noqa: F811
    workspace, sales, _, board_ = board
    picked = CardValue("", "", "Q", query_id=1, value_key="amt")
    tile = note(board_, "{Q} / {Sum of Qty}", [picked], dataset_id=sales.dataset_id)
    board_.filters = [FilterItem("f1", "Branch", "", "in", ["MUM"])]
    html = draw(workspace, board_, tile).note_html
    assert ">370</span>" in html  # the query value follows the common filter
    board_.filters = []
    click = dash.Click(999, "Branch", "", "text", "DEL", "Branch = DEL")
    assert ">50</span>" in draw(workspace, board_, tile, [click]).note_html


def test_a_removed_query_or_value_shows_a_warning(board):  # noqa: F811
    workspace, _, _, board_ = board
    tile = note(board_, "{A} {B}", [CardValue("", "", "A", query_id=1, value_key="gone"),
                                    CardValue("", "", "B", query_id=7, value_key="amt")])  # fmt: skip
    html = draw(workspace, board_, tile).note_html
    assert html.count("⚠ unknown value") == 2
    assert "no longer in the query" in html and "saved query of this value was removed" in html


def test_the_editor_saves_query_values_and_drops_bad_ones(client):
    workspace, sales_set = upload(client)
    workspace.queries.clear()
    from tests.test_query_dataset import save_query

    save_query(client, sales_set)
    query = next(iter(workspace.queries.values()))
    key = query.spec.values[0].key
    client.post(url("dashboard_create"), {"name": "R"})
    board_ = next(iter(workspace.dashboards.values()))
    page = client.get(url("dashboard", board_.dashboard_id) + "?edit=1").content.decode()
    assert "Saved query" in page and f'value="{query.query_id}:{key}"' in page
    values = [
        {"label": "Q", "query_id": query.query_id, "value_key": key},
        {"label": "Gone", "query_id": 99, "value_key": key},
        {"label": "Bad", "query_id": query.query_id, "value_key": "nope"},
    ]
    add(client, board_, kind="note", t0_text="{Q} {Gone} {Bad}", t0_values=json.dumps(values))
    saved = board_.tiles[0].values
    assert [(v.label, v.query_id, v.value_key) for v in saved] == [("Q", query.query_id, key)]


def test_note_preview_checks_typed_query_values(client):
    workspace, sales_set = upload(client)
    from tests.test_query_dataset import save_query

    save_query(client, sales_set)
    query = next(iter(workspace.queries.values()))
    client.post(url("dashboard_create"), {"name": "R"})
    board_ = next(iter(workspace.dashboards.values()))
    add(client, board_, kind="note", t0_text="x")
    text = f"{{{query.name} — Sum of Amout}} {{{query.name} — Sum of Amount}}"
    html = client.post(
        url("note_preview", board_.dashboard_id, 1), {"t1_text": text}, headers=HTMX
    ).content.decode()
    assert "⚠ unknown value" in html and "It has:" in html
    assert html.count('class="badge') == 1  # the good one is a chip


def test_query_values_round_trip_in_a_recipe(board):  # noqa: F811
    workspace, _, _, board_ = board
    note(board_, "{Q}", [CardValue("", "", "Q", query_id=1, value_key="qty")])
    recipe = read_recipe(json.dumps(to_recipe(workspace, "C2")).encode())
    _, fresh = store.create()
    load_file(fresh, "sales.csv", SALES)
    load_file(fresh, "items.csv", ITEMS)
    apply_recipe(fresh, recipe, guess_matches(recipe, fresh))
    copy = next(iter(fresh.dashboards.values()))
    value_ = copy.tiles[0].values[0]
    assert fresh.queries[value_.query_id].name == "By branch"
    assert ">20</span>" in draw(fresh, copy, copy.tiles[0]).note_html


def test_a_multi_row_card_says_where_its_numbers_come_from(client):
    workspace, sales_set = upload(client)
    from tests.test_query_dataset import save_query

    save_query(client, sales_set)
    query = next(iter(workspace.queries.values()))
    client.post(url("dashboard_create"), {"name": "R"})
    board_ = next(iter(workspace.dashboards.values()))
    add(client, board_, kind="multi_card", multi_source="query", multi_query_id=query.query_id)
    page = client.get(url("dashboard", board_.dashboard_id) + "?edit=1").content.decode()
    assert f"From saved query: {query.name}" in page


# ---------- after /code-review ----------


def test_a_percent_axis_keeps_its_percent_and_full_keeps_two_decimals(sales):
    workspace, dataset = sales
    spec = spec_of(dataset, [group("i", "Item")], [value("s", "Amount", "pct_total")])
    chart = ChartSpec(chart_type="column", x="i", number_style="l")
    option = draw_chart(workspace, dataset, spec, chart)[1].option
    assert option["yAxis"][0]["_fmt"] == "short" and option["series"][0]["_lfmt"] == ""
    full = ChartSpec(number_style="full")
    assert charting.style_hint(full, "") == "n:full:2"  # the page's default: 2 decimals


def test_the_filters_button_counts_common_and_tab_filters(page_board, client):
    _, board_ = page_board
    tab = board_.tabs[0]
    client.post(
        url("tile_add", board_.dashboard_id),
        {"tab": tab.tab_id, "kind": "filter", "filter_column": "Branch"},
    )
    board_.filters = [FilterItem("c1", "Item", "", "in", []), FilterItem("c2", "Qty", "", "gt", [])]
    page = client.get(url("dashboard", board_.dashboard_id)).content.decode()
    assert '⏷ Filters <span class="badge badge-sm badge-primary badge-soft">3</span>' in page
    assert "1 block" in page and "2 blocks" not in page  # the tab filter is no block


def test_plain_text_after_a_query_name_stays_text(board):  # noqa: F811
    workspace, _, _, board_ = board
    tile = note(board_, "Target {By branch - Q1 plan}")
    assert draw(workspace, board_, tile).note_html == "<div>Target {By branch - Q1 plan}</div>"


def test_a_recipe_leaves_out_a_note_value_whose_query_was_removed(board):  # noqa: F811
    workspace, _, _, board_ = board
    note(board_, "{Q}", [CardValue("", "", "Q", query_id=1, value_key="qty")])
    workspace.queries.pop(1)
    recipe = read_recipe(json.dumps(to_recipe(workspace, "C2")).encode())
    assert recipe["dashboards"][0].tiles[0].values == []


def test_view_mode_does_not_list_query_values(page_board, client, monkeypatch):
    _, board_ = page_board
    asked = []
    monkeypatch.setattr(dash, "note_query_choices", lambda workspace: asked.append(1) or [])
    client.get(url("dashboard", board_.dashboard_id))
    assert asked == []
    client.get(url("dashboard", board_.dashboard_id) + "?edit=1")
    assert asked


def test_the_demo_css_has_every_class_the_dashboard_uses():
    """The demo uses a pre-built static/css/tailwind.css: a class it lacks does nothing
    (the filter panel stayed hidden that way). Rebuild with tools/build_css.ps1."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    css = (root / "static" / "css" / "tailwind.css").read_text(encoding="utf-8")
    parts = root / "my_insights" / "templates" / "my_insights"
    missing = set()
    for name in (
        "dashboard.html",
        "partials/dashboard_filter_panel.html",
        "partials/dashboard_filters.html",
    ):
        text = (parts / name).read_text(encoding="utf-8")
        for attr in re.findall(r'\bclass="([^"{]*)"', text):
            for cls in attr.split():
                screen = ":" in cls and cls.split(":")[0] in ("sm", "md", "lg", "xl")
                if screen and "." + cls.replace(":", "\\:").replace("/", "\\/") not in css:
                    missing.add(cls)
    assert not missing, f"rebuild static/css/tailwind.css (tools/build_css.ps1): {sorted(missing)}"


def test_a_note_picker_sends_its_own_fields(client):
    """htmx 2 does not read "this" inside a list of selectors: "this, [name=…]" sent only the
    dataset, so a note's field / measure picks were lost on every redraw and on Insert."""
    _workspace, sales_set = upload(client)
    args = {
        "mode": "note",
        "prefix": "n4_",
        "dataset_field": "t4_dataset",
        "t4_dataset": sales_set.dataset_id,
    }
    page = client.get(url("value_picker"), args).content.decode()
    includes = re.findall(r'hx-include="([^"]*)"', page)
    lists = [found for found in includes if "," in found]
    assert lists and all(found == "[name^='n4_'], [name='t4_dataset']" for found in lists)


def test_the_filter_panel_sits_above_the_blocks(page_board, client):
    """A value list wider than the panel must show over the blocks, not under them."""
    _, board_ = page_board
    page = client.get(url("dashboard", board_.dashboard_id) + "?edit=1").content.decode()
    panel_tag = page.split('<aside id="filter-panel"', 1)[1].split(">", 1)[0]
    assert "relative z-20" in panel_tag

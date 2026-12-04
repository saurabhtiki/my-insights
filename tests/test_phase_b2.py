"""Phase B2: cards (field → measure, or a saved query's value), multi-row cards, notes with
{Sum of Amount}, the value picker, old KPI blocks, recipes and the HTML export."""

import json

import pytest
from django.urls import reverse

from my_insights import dashboard as dash
from my_insights import querying
from my_insights.loading import load_file
from my_insights.recipe import apply_recipe, guess_matches, read_recipe, to_recipe
from my_insights.workspace import (
    CalculatedField,
    CardValue,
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

pytestmark = pytest.mark.django_db


def mumbai():
    """Branch is Mumbai (written two ways in the sample data). A new one each time."""
    return FilterItem("f0", "Branch", "", "in", ["MUM", "mum"])


def url(name, *args):
    return reverse(f"my_insights:{name}", args=args)


@pytest.fixture
def board(workspace):
    """Sales (with ƒ Profit = Amount - Cost) and items loaded, "By branch" saved, and an
    empty dashboard with no flags tab."""
    sales = load_file(workspace, "sales.csv", SALES)[0]
    items = load_file(workspace, "items.csv", ITEMS)[0]
    sales.calculated.append(CalculatedField("Profit", "[Amount] - [Cost]"))
    by_branch = QuerySpec(
        sales.dataset_id,
        groups=[GroupItem("b", "Branch")],
        values=[ValueItem("amt", "Amount", "sum"), ValueItem("qty", "Qty", "sum")],
    )
    workspace.queries[1] = SavedQuery(1, "By branch", by_branch)
    made = dash.create(workspace, "Review", flags=False)
    return workspace, sales, items, made


def card(board, sales, *values, filters=(), **settings):
    return dash.add_tile(
        board,
        "card",
        source="dataset",
        dataset_id=sales.dataset_id,
        values=list(values),
        filters=list(filters),
        **settings,
    )


def multi(board, sales, *values, group="", lines=10, filters=()):
    return dash.add_tile(
        board,
        "multi_card",
        source="dataset",
        dataset_id=sales.dataset_id,
        values=list(values),
        filters=list(filters),
        group_by=group,
        line_count=lines,
    )


def draw(workspace, board, tile, clicks=()):
    fields = dash.dashboard_fields(workspace, board)
    return dash.build_tile(workspace, board, tile, fields, list(clicks))


def column(kind="integer", number_format=""):
    return querying.ResultColumn("v", "V", kind, number_format=number_format, is_value=True)


# ---------- the picker: field → measure ----------


def test_only_measures_that_fit_the_field_are_offered(board):
    _, sales, _, _ = board
    catalog = querying.field_catalog(sales)
    number = [key for key, _, _ in dash.measure_choices(catalog["Amount"])]
    text = [key for key, _, _ in dash.measure_choices(catalog["Branch"])]
    assert number[:2] == ["sum", "avg"] and "pct_total" not in number  # 100% is no news
    assert "avg" not in text and "sum" not in text and "most_common" in text
    assert dash.measure_choices(None) == [("rows", "Count", "Every row, blank or not")]
    fields = [info.name for info in dash.pick_fields(sales)]
    assert "Profit" in fields  # ƒ calculated fields are listed like columns


def test_the_picker_redraws_with_choices_that_fit(client):
    _workspace, sales = upload(client)
    base = url("value_picker")
    card_args = {"mode": "card", "prefix": "c_", "c_dataset": sales.dataset_id}
    page = client.get(base, {**card_args, "c_v0_column": "Branch", "c_v0_agg": "sum"})
    page = page.content.decode()
    assert 'value="count_unique" title="How many different values' in page  # Sum → fits
    assert ">Average<" not in page and "Shows: <b" in page and "Distinct Count of Branch" in page
    assert ">Number of rows<" in page
    # ＋ Add number: a card has one; a multi-row card up to 4
    assert "＋ Add number" not in page
    multi_args = {"mode": "multi", "prefix": "m_", "m_dataset": sales.dataset_id}
    four = client.get(base, {**multi_args, "m_count": 4, "m_action": "add_value"})
    four = four.content.decode()
    assert four.count('_agg" class="select') == 4 and "＋ Add number" not in four
    tests = client.get(base, {**multi_args, "m_fcount": 3, "m_action": "add_filter"})
    tests = tests.content.decode()
    assert tests.count('aria-label="Field to test"') == 3 and "＋ Only rows where" not in tests
    bad = client.get(base, {"mode": "nope", "prefix": "c_"}).content.decode()
    assert "could not be shown" in bad


def test_insert_sends_the_note_value(client):
    _workspace, sales = upload(client)
    note_args = {"mode": "note", "prefix": "n3_", "dataset_field": "t3_dataset"}
    response = client.get(
        url("value_picker"),
        {
            **note_args,
            "t3_dataset": sales.dataset_id,
            "n3_v0_column": "Amount",
            "n3_v0_agg": "sum",
            "n3_fcount": 1,
            "n3_f0_column": "Branch",
            "n3_f0_op": "in",
            "n3_f0_values": ["MUM"],
            "n3_label": "Paid {amount}",
            "n3_action": "insert",
        },
    )
    sent = json.loads(response["HX-Trigger"])["note-insert"]
    assert (sent["label"], sent["column"], sent["agg"]) == ("Paid amount", "Amount", "sum")
    assert sent["filters"][0]["values"] == ["MUM"]
    plain = client.get(
        url("value_picker"),
        {**note_args, "t3_dataset": sales.dataset_id, "n3_v0_column": "Qty", "n3_action": "insert"},
    )
    assert json.loads(plain["HX-Trigger"])["note-insert"]["label"] == "Sum of Qty"


# ---------- cards ----------


def test_a_card_works_its_number_out_from_a_dataset(board):
    workspace, sales, _, board = board
    total = card(board, sales, CardValue("Amount", "sum"))
    view = draw(workspace, board, total)
    assert (view.card_label, view.card_value, view.card_full) == ("Sum of Amount", "450", "450")
    in_mumbai = card(
        board, sales, CardValue("Amount", "sum", "", "r0"), filters=[mumbai()], title="Mumbai"
    )
    view = draw(workspace, board, in_mumbai)
    assert (view.card_label, view.card_value) == ("Mumbai", "₹ 370")
    rows = card(board, sales, CardValue(dash.ROWS, "rows"))
    assert draw(workspace, board, rows).card_value == "5"
    profit = card(board, sales, CardValue("Profit", "sum"))  # ƒ Profit = Amount - Cost
    assert draw(workspace, board, profit).card_value == "210"
    items = card(board, sales, CardValue("Item", "count_unique"))
    assert draw(workspace, board, items).card_label == "Distinct Count of Item"


def test_a_card_from_a_saved_query_shows_its_grand_total(board):
    workspace, _, _, board = board
    tile = dash.add_tile(board, "card", query_id=1, value_key="qty")
    assert draw(workspace, board, tile).card_value == "20"
    tile.value_key = "gone"
    assert "no longer in the query" in draw(workspace, board, tile).problem


def test_big_numbers_are_short_with_the_full_number_kept():
    assert dash.short_number(12_034_500, column(number_format="r0")) == "₹ 1.2 Cr"
    assert dash.short_number(4_530_000, column()) == "45.3 L"
    assert dash.short_number(10_000_000, column()) == "1 Cr"
    assert dash.short_number(-250_000, column("number", "2")) == "-2.5 L"
    assert dash.short_number(1_23_45_67_89_000, column()) == "12,346 Cr"
    assert dash.short_number(99_999, column(number_format="0")) == "99,999"  # under a lakh
    assert dash.short_number(5_000_000, column("number", "p2")) == "50,00,000.00%"  # % in full
    assert dash.short_number(None, column()) == ""
    assert dash.short_number(99_99_999, column()) == "1 Cr"  # not "100 L"
    assert dash.short_number(99_94_999, column()) == "99.9 L"


def test_show_full_number_keeps_every_digit(board, monkeypatch):
    workspace, sales, _, board = board
    tile = card(board, sales, CardValue("Amount", "sum", "", "r0"))
    monkeypatch.setattr(querying, "run_query", _fake_total(12_034_500))
    assert draw(workspace, board, tile).card_value == "₹ 1.2 Cr"
    tile.full_number = True
    view = draw(workspace, board, tile)
    assert view.card_value == view.card_full == "₹ 1,20,34,500"


def _fake_total(number):
    def run(connection, plan, top_n=None, cap=None):
        row = {plan.columns[0].key: number}
        return querying.QueryResult([row], None, False, list(plan.columns))

    return run


def test_cards_follow_common_tab_and_click_filters(board):
    workspace, sales, items, board = board
    total = card(board, sales, CardValue("Amount", "sum"))
    board.filters = [FilterItem("f1", "Branch", "", "in", ["MUM"])]
    assert draw(workspace, board, total).card_value == "370"
    board.filters = []
    dash.add_tile(board, "filter", filter=FilterItem("t1", "Branch", "", "in", ["DEL"]))
    assert draw(workspace, board, total).card_value == "50"
    click = dash.Click(999, "Item", "", "text", "A1", "Item = A1")
    assert draw(workspace, board, total, [click]).card_value == "—"  # DEL sold no A1
    names = card(board, items, CardValue("Name", "count"))
    view = draw(workspace, board, names)
    assert view.card_value == "3" and view.skipped == ["Not filtered by Branch (no such field)"]


def test_a_card_whose_dataset_or_field_is_gone_says_so(board):
    workspace, sales, _, board = board
    tile = card(board, sales, CardValue("Amount", "sum"))
    sales.columns = [c for c in sales.columns if c.name != "Amount"]
    assert "Amount" in draw(workspace, board, tile).problem
    tile.dataset_id = 99
    assert "dataset was removed" in draw(workspace, board, tile).problem


# ---------- multi-row cards ----------


def test_no_group_stacks_the_numbers(board):
    workspace, sales, _, board = board
    tile = multi(board, sales, CardValue("Amount", "sum"), CardValue("Qty", "sum"))
    view = draw(workspace, board, tile)
    assert view.stacked and view.headings == ["Sum of Amount", "Sum of Qty"]
    assert [cell["text"] for cell in view.lines[0]["cells"]] == ["450", "20"]


def test_a_group_gives_lines_largest_first_and_capped(board):
    workspace, sales, _, board = board
    tile = multi(board, sales, CardValue("Amount", "sum"), group="Item", lines=2)
    view = draw(workspace, board, tile)
    assert not view.stacked
    assert [(line["label"], line["cells"][0]["text"]) for line in view.lines] == [
        ("A1", "300"),
        ("B2", "80"),
    ]
    assert "Showing the top 2 lines; there are more." in view.notes
    tile.line_count = 20
    view = draw(workspace, board, tile)
    assert len(view.lines) == 3 and not view.notes
    by_month = multi(board, sales, CardValue(dash.ROWS, "rows"), group="Date")
    labels = [line["label"] for line in draw(workspace, board, by_month).lines]
    assert labels[0] == "Apr 2026"  # a date groups per month; Apr has 2 sales


def test_clicking_a_line_filters_the_other_blocks(board):
    workspace, sales, _, board = board
    lines = multi(board, sales, CardValue("Amount", "sum"), group="Branch")
    total = card(board, sales, CardValue("Amount", "sum"))
    view = draw(workspace, board, lines)
    delhi = next(line for line in view.lines if line["label"] == "DEL")
    assert delhi["click"] == {
        "column": "Branch",
        "part": "",
        "kind": "text",
        "value": "DEL",
        "label": "Branch = DEL",
    }
    assert json.loads(delhi["click_json"]) == delhi["click"]
    picked = dash.read_clicks(json.dumps([{**delhi["click"], "tile": lines.tile_id}]))
    assert draw(workspace, board, total, picked).card_value == "50"
    still = draw(workspace, board, lines, picked)  # the card clicked keeps every line
    assert len(still.lines) == len(view.lines)


def test_a_multi_row_card_from_a_saved_query(board):
    workspace, _, _, board = board
    tile = dash.add_tile(board, "multi_card", query_id=1, line_count=2)
    view = draw(workspace, board, tile)
    assert view.headings == ["Sum of Amount", "Sum of Qty"]
    assert [line["label"] for line in view.lines] == ["MUM", "mum"]  # 300, 70 (not 50, 30)
    assert view.lines[0]["click"]["column"] == "Branch"
    assert "Showing the top 2 lines; there are more." in view.notes
    workspace.queries[1].spec.top_n = 1  # the saved query's own Top N is not the card's
    assert len(draw(workspace, board, tile).lines) == 2


def test_the_add_box_adds_cards_and_checks_them(client):
    workspace, sales = upload(client)
    with insights_settings(ALLOW_EXCEPTIONS=False):
        client.post(url("dashboard_create"), {"name": "Board"})
    board = next(iter(workspace.dashboards.values()))
    page = client.get(url("dashboard", board.dashboard_id) + "?edit=1").content.decode()
    box = page.split('id="add-tile-dialog"')[1]
    assert "Field → measure" in box and 'name="c_v0_column"' in box and 'name="m_group"' in box
    assert "Multi-row card" in page and ">Old KPI<" not in page and "# KPI" not in page
    add = url("tile_add", board.dashboard_id)
    client.post(
        add,
        {
            "kind": "card",
            "card_source": "dataset",
            "c_dataset": sales.dataset_id,
            "c_v0_column": "Amount",
            "c_v0_agg": "sum",
            "c_v0_format": "r0",
            "c_fcount": "2",
            "c_f0_column": "Branch",
            "c_f0_op": "in",
            "c_f0_values": ["MUM", "mum"],
            "c_f1_column": "Qty",
            "c_f1_op": "gt",  # nothing typed: left out
            "card_title": "Mumbai",
            "card_full": "1",
        },
    )
    client.post(
        add,
        {
            "kind": "multi_card",
            "multi_source": "dataset",
            "m_dataset": sales.dataset_id,
            "m_count": "2",
            "m_v0_column": "Amount",
            "m_v1_column": "Qty",
            "m_group": "Branch",
            "m_lines": "50",  # more than 20: 20
        },
    )
    first, second = board.tiles
    assert (first.kind, first.title, first.full_number) == ("card", "Mumbai", True)
    assert [(v.column, v.agg, v.number_format) for v in first.values] == [("Amount", "sum", "r0")]
    assert [f.column for f in first.filters] == ["Branch"]
    assert (second.kind, second.group_by, second.line_count) == ("multi_card", "Branch", 20)
    assert dash.row_of(board, first.tile_id).height == "S"
    assert dash.row_of(board, second.tile_id).height == "M"
    shown = client.get(url("dashboard_tile", board.dashboard_id, 1), headers=HTMX).content
    assert "₹ 370" in shown.decode() and "Mumbai" in shown.decode()
    lines = client.get(url("dashboard_tile", board.dashboard_id, 2), headers=HTMX).content.decode()
    assert "pickLine($el)" in lines and 'data-label="Branch = MUM"' in lines
    client.post(add, {"kind": "card", "card_source": "dataset", "c_dataset": 999})
    assert len(board.tiles) == 2  # no data picked: nothing added

    # ✎: title, small line, full number; lines to show
    client.post(
        url("dashboard_layout", board.dashboard_id),
        {"t1_title": "Bombay", "t1_subtitle": "FY", "t2_title": "Lines", "t2_lines": "3"},
        headers=HTMX,
    )
    assert (first.title, first.subtitle, first.full_number) == ("Bombay", "FY", False)
    assert (second.title, second.line_count) == ("Lines", 3)


# ---------- old blocks ----------


def test_an_old_kpi_block_asks_to_be_replaced(board):
    workspace, _, _, board = board
    old = dash.add_tile(board, "kpi", query_id=1, value_key="amt")
    assert draw(workspace, board, old).problem == dash.OLD_BLOCK
    assert dash.row_of(board, old.tile_id).height == "S"


def test_an_old_recipe_with_kpi_and_note_values_still_loads(board):
    workspace, _, _, board = board
    dash.add_tile(board, "card", query_id=1, value_key="amt")
    dash.add_tile(board, "note", text="Best [[Top]]")
    data = to_recipe(workspace, "Old")
    tiles = data["dashboards"][0]["tiles"]
    tiles[0]["kind"] = "kpi"  # as saved before B2
    tiles[1]["values"] = [{"query_id": 1, "value_key": "amt", "label": "Top"}]
    [loaded] = read_recipe(json.dumps(data).encode())["dashboards"]
    kpi, note = loaded.tiles
    assert kpi.kind == "kpi" and note.values == []
    assert "⚠ older value" in str(dash.render_note(note.text, {}))


# ---------- recipes and the HTML file ----------


def test_renamed_columns_reach_card_values_and_typed_note_values():
    from my_insights.recipe import _rename_card

    note = DashboardTile(
        1,
        "note",
        text="{Sum of Amount} {Paid} {Margin} {Sum of Amount 2}",
        values=[CardValue("Amount", "sum", "Paid", filters=[mumbai()])],
        filters=[FilterItem("f", "Amount", "", "gt", ["1"])],
        group_by="Amount",
    )
    _rename_card(note, {"Amount": "Amount (2)", "Margin": "Margin (2)", "Branch": "Branch (2)"})
    assert note.text == "{Sum of Amount (2)} {Paid} {Margin (2)} {Sum of Amount 2}"
    assert (
        note.values[0].column == "Amount (2)" and note.values[0].filters[0].column == "Branch (2)"
    )
    assert (note.filters[0].column, note.group_by) == ("Amount (2)", "Amount (2)")


def test_cards_and_notes_round_trip_in_a_recipe(board):
    workspace, sales, _, board = board
    card(board, sales, CardValue("Cost", "max"), filters=[mumbai()], full_number=True)
    multi(board, sales, CardValue("Amount", "sum"), CardValue("Qty", "avg"), group="Item", lines=4)
    dash.add_tile(
        board,
        "note",
        text="{Paid} and {Sum of Profit}",
        dataset_id=sales.dataset_id,
        values=[CardValue("Amount", "sum", "Paid", "r0", [mumbai()])],
    )
    recipe = read_recipe(json.dumps(to_recipe(workspace, "B2")).encode())
    needs = next(entry for entry in recipe["datasets"] if entry["name"] == "sales")["needs"]
    assert {"Cost", "Qty", "Item", "Branch", "Amount"} <= set(needs)  # what the cards read

    _, fresh = store.create()
    load_file(fresh, "sales.csv", SALES)
    load_file(fresh, "items.csv", ITEMS)
    apply_recipe(fresh, recipe, guess_matches(recipe, fresh))
    copy = next(iter(fresh.dashboards.values()))
    one, lines, note = copy.tiles
    assert fresh.datasets[one.dataset_id].name == "sales" and one.full_number
    assert draw(fresh, copy, one).card_value == "150"  # Max of Cost in Mumbai
    assert [line["label"] for line in draw(fresh, copy, lines).lines] == ["A1", "B2", "C3"]
    html = draw(fresh, copy, note).note_html
    assert ">₹ 370</span>" in html and ">210</span>" in html  # ƒ Profit came along


def test_the_html_file_shows_cards_lines_and_note_values(client):
    workspace, sales = upload(client)
    with insights_settings(ALLOW_EXCEPTIONS=False):
        client.post(url("dashboard_create"), {"name": "Board"})
    board = next(iter(workspace.dashboards.values()))
    card(board, sales, CardValue("Amount", "sum"), title="Total sales")
    multi(board, sales, CardValue("Amount", "sum"), group="Item")
    dash.add_tile(board, "note", text="Qty {Sum of Qty}", dataset_id=sales.dataset_id)
    html = client.post(url("dashboard_export", board.dashboard_id)).content.decode()
    assert "Total sales" in html and ">450<" in html
    assert ">A1<" in html and ">300<" in html and "pickLine" not in html.split("<body")[1]
    assert ">20</span>" in html


def test_a_card_tile_page_and_old_tile_page(client):
    workspace, _sales = upload(client)
    with insights_settings(ALLOW_EXCEPTIONS=False):
        client.post(url("dashboard_create"), {"name": "Board"})
    board = next(iter(workspace.dashboards.values()))
    board.tiles.append(DashboardTile(board.new_tile_id(), "kpi", query_id=1, value_key="x"))
    dash.fix_layout(board)
    page = client.get(url("dashboard", board.dashboard_id) + "?edit=1").content.decode()
    assert "Old KPI" in page  # listed, so it can be removed
    old = client.get(url("dashboard_tile", board.dashboard_id, 1), headers=HTMX).content.decode()
    assert "older version" in old

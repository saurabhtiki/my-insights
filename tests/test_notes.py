"""Card / note colours, note formatting and live values in notes ({Sum of Amount}, Phase B2)."""

import json

import pytest

from my_insights import dashboard as dash
from my_insights.workspace import CardValue, FilterItem
from tests.test_dashboard import board, draw  # noqa: F401  (board is a fixture)
from tests.test_dashboard_views import HTMX, add, setup, url  # noqa: F401  (setup is a fixture)

NOTE = 4  # the board fixture's note tile (index)


@pytest.fixture(autouse=True)
def _plain_dashboards(no_flags_tab):
    """New dashboards here get no Exceptions & Flags tab: these tests are about tiles."""


def shown(text, **values):
    """render_note with ready values, e.g. shown("{Avg}", Avg="₹ 5")."""
    ready = {k: dash.ShownValue(v, v, name="sales") for k, v in values.items()}
    return str(dash.render_note(text, ready))


def sales_note(workspace, dashboard):
    """The board's note, reading the Sales dataset."""
    note = dashboard.tiles[NOTE]
    note.dataset_id = workspace.queries[1].spec.dataset_id
    return note


# ---------- formatting ----------


def test_marks_become_styles():
    html = shown("**bold** _italic_ __under__")
    assert html == "<div><strong>bold</strong> <em>italic</em> <u>under</u></div>"
    assert shown("# Big") == '<div class="text-xl font-bold">Big</div>'
    assert shown("## Large") == '<div class="text-base font-semibold">Large</div>'
    assert shown("-# small") == '<div class="text-xs">small</div>'
    assert shown("- a\n- b") == '<ul class="list-disc pl-5"><li>a</li><li>b</li></ul>'
    assert shown("1. a\n2. b") == '<ol class="list-decimal pl-5"><li>a</li><li>b</li></ol>'
    # a list ends at a plain line; bullets then numbers are two lists
    assert shown("- a\n1. b\nc").count("</ul><ol") == 1 and shown("- a\nc").endswith("<div>c</div>")
    # a numbered list keeps its first number
    assert shown("5. e\n6. f").startswith('<ol start="5" class="list-decimal pl-5">')


def test_a_value_right_after_a_link_stays_out_of_it():
    html = shown("see https://x.com/r{T}", T="450")
    assert '<a href="https://x.com/r" rel="nofollow">https://x.com/r</a> <span' in html
    assert html.endswith(">450</span></div>")


def test_plain_old_notes_look_as_before():
    assert shown("Before GST\n\nsee https://x.com/a_b_c") == (
        '<div>Before GST<br><br>see <a href="https://x.com/a_b_c" rel="nofollow">'
        "https://x.com/a_b_c</a></div>"
    )
    assert shown("snake_case_name and 2*3*4") == "<div>snake_case_name and 2*3*4</div>"


def test_nothing_typed_can_run():
    html = shown('<script>alert(1)</script> **<b onclick="x">hi</b>** {<img>}', **{"<img>": "1"})
    assert "<script>" not in html and "<b " not in html and "<img>" not in html
    assert "&lt;script&gt;" in html and "<strong>&lt;b onclick=" in html
    assert shown("{A}", A='<i>"x"</i>').count("&lt;i&gt;") == 2  # the number and its hover


def test_old_values_show_a_warning():
    html = shown("Total [[Sales]] now")
    assert "⚠ older value" in html and "[[" not in html


# ---------- live values ----------


def test_values_show_their_number_or_why_not():
    assert ">₹ 1.2 Cr</span>" in shown("Sales {Total}", Total="₹ 1.2 Cr")
    assert ">₹ 5</span>" in shown("Avg is { Avg }", Avg="₹ 5")
    unknown = {"Other": dash.ShownValue(problem="No field “Amout” in sales.", unknown=True)}
    html = str(dash.render_note("x {Other} y", unknown))
    assert "⚠ unknown value {Other}" in html and "No field “Amout” in sales." in html
    broken = {"A": dash.ShownValue(problem="The query failed.")}
    assert "⚠ no value" in dash.render_note("x {A} y", broken)
    preview = str(dash.render_note("**{A}**", {"A": None}))  # the editor: a name chip
    assert (
        preview == '<div><strong><span class="badge badge-sm badge-outline">A</span></strong></div>'
    )


def test_typed_values_are_read_as_measure_of_field(board):  # noqa: F811
    workspace, board = board
    note = sales_note(workspace, board)
    note.text = "{Sum of Amount} · {average of amount} · {Count of rows} · {Distinct Count of Item}"
    html = draw(workspace, board, NOTE).note_html
    assert ">450</span>" in html and ">90.00</span>" in html
    assert ">5</span>" in html and ">3</span>" in html
    note.text = "{Sum of Amout} {Average of Branch} {Best of Amount} {customer_id}"
    html = draw(workspace, board, NOTE).note_html
    assert html.count("⚠ unknown value") == 3
    assert "No field “Amout” in sales." in html
    assert "Average doesn&#x27;t work on Branch (text). Try Count of Branch." in html
    assert "Write a value as {Measure of Field}" in html
    assert html.endswith(" {customer_id}</div>")  # braces that are no value stay text


def test_a_note_shows_at_most_ten_live_values(board):  # noqa: F811
    workspace, board = board
    note = sales_note(workspace, board)
    words = ["Sum", "Average", "Min", "Max", "Median", "Count", "Distinct Count", "First", "Last"]
    note.text = (
        " ".join(f"{{{word} of Amount}}" for word in words) + " {Range of Amount} {Sum of Qty}"
    )
    html = draw(workspace, board, NOTE).note_html
    assert html.count("⚠ unknown value") == 1 and "at most 10 live values" in html


def test_inserted_values_have_their_own_name_format_and_tests(board):  # noqa: F811
    workspace, board = board
    note = sales_note(workspace, board)
    note.text = "Mumbai {Mumbai sales}, all {Sum of Amount}"
    mumbai = FilterItem("f0", "Branch", "", "in", ["MUM", "mum"])
    note.values = [CardValue("Amount", "sum", "Mumbai sales", "r0", [mumbai])]
    html = draw(workspace, board, NOTE).note_html
    assert ">₹ 370</span>" in html and ">450</span>" in html


def test_note_values_follow_filters_and_clicks(board):  # noqa: F811
    workspace, board = board
    note = sales_note(workspace, board)
    note.text = "Sales {Sum of Amount}"
    board.filters = [FilterItem("f1", "Branch", "", "in", ["MUM"])]
    assert ">370</span>" in draw(workspace, board, NOTE).note_html

    board.filters = []
    click = dash.Click(1, "Branch", "", "text", "DEL", "Branch = DEL")
    assert ">50</span>" in draw(workspace, board, NOTE, [click]).note_html

    # a filter on a field the dataset doesn't have: counted in full, with the badge
    board.filters = [FilterItem("f1", "Name", "", "in", ["Apple"])]
    view = draw(workspace, board, NOTE)
    assert ">450</span>" in view.note_html
    assert view.skipped == ["Not filtered by Name (no such field)"]


def test_a_note_brings_its_dataset_fields_to_the_filter_bar(board):  # noqa: F811
    workspace, board = board
    board.tiles = [board.tiles[NOTE]]  # only the note is left
    assert dash.dashboard_fields(workspace, board) == {}
    board.tiles[0].dataset_id = workspace.queries[1].spec.dataset_id
    assert "Branch" in dash.dashboard_fields(workspace, board)


def test_a_removed_dataset_only_breaks_its_own_spot(board):  # noqa: F811
    workspace, board = board
    note = board.tiles[NOTE]
    note.text = "A {Sum of Amount} B"
    note.dataset_id = 99
    html = draw(workspace, board, NOTE).note_html
    assert html.startswith("<div>A ") and "⚠ unknown value" in html and html.endswith(" B</div>")
    assert "dataset was removed" in html
    note.dataset_id = None
    assert "Pick the note&#x27;s dataset" in draw(workspace, board, NOTE).note_html


# ---------- colours ----------


def test_colour_classes():
    tile = dash.DashboardTile(1, "card", color="green")
    assert dash.tile_color_class(tile) == "bg-green-500/10 border-green-500/40"
    tile.tone = "strong"
    assert dash.tile_color_class(tile) == "bg-green-600 text-white border-green-600"
    assert dash.is_strong(tile)
    assert dash.tile_color_class(dash.DashboardTile(1, "card", color="pink")) == "bg-base-100"
    assert dash.tile_color_class(dash.DashboardTile(1, "chart", color="red")) == "bg-base-100"
    assert dash.tile_color_class(dash.DashboardTile(1, "multi_card", color="red")) != "bg-base-100"


# ---------- pages ----------


def layout(client, dashboard, data):
    return client.post(url("dashboard_layout", dashboard.dashboard_id), data, headers=HTMX)


def value(label, column="Amount", agg="sum", **extra):
    return {"label": label, "column": column, "agg": agg, "number_format": "", **extra}


@pytest.mark.django_db
def test_colour_and_values_are_saved_and_shown(setup, client):  # noqa: F811
    _, query, dashboard = setup
    sales = query.spec.dataset_id
    add(
        client,
        dashboard,
        kind="card",
        card_source="query",
        card_value=f"{query.query_id}:{query.spec.values[0].key}",
    )
    add(client, dashboard, kind="note", text="first", t0_dataset=sales)
    values = [
        value("Total  {sales}"),  # spaces / braces cleaned
        value("Total sales"),  # same name again: dropped
        value("Lost", column="Nope"),  # no such field: dropped
        value("Avg", column="Branch", agg="avg"),  # a measure that doesn't fit: dropped
        value(""),  # no name: dropped
        value("Unused"),  # not in the text: dropped
    ]
    layout(
        client,
        dashboard,
        {
            "t1_color": "green",
            "t1_tone": "strong",
            "t2_color": "pink",  # not a colour: plain
            "t2_tone": "loud",
            "t2_text": "**Sales** {Total sales}",
            "t2_dataset": sales,
            "t2_values": json.dumps(values),
        },
    )
    card, note = dashboard.tiles
    assert (card.color, card.tone) == ("green", "strong")
    assert (note.color, note.tone, note.dataset_id) == ("", "soft", sales)
    assert [(v.column, v.agg, v.label) for v in note.values] == [("Amount", "sum", "Total sales")]

    page = client.get(url("dashboard", dashboard.dashboard_id) + "?edit=1").content.decode()
    assert "bg-green-600 text-white" in page and 'name="t1_color"' in page
    assert "noteEditor(" in page and url("note_preview", dashboard.dashboard_id, 2) in page
    assert "＋ Insert value" in page and 'name="t2_dataset"' in page
    assert "mode=note&prefix=n2_&dataset_field=t2_dataset" in page
    # the note reloads when a filter on its dataset's fields changes
    assert '"Item"' in page.split('data-tile="2"')[1].split(">")[0].replace("&quot;", '"')

    card_html = client.get(url("dashboard_tile", dashboard.dashboard_id, 1), headers=HTMX)
    assert "text-primary" not in card_html.content.decode().split("stat-value")[1][:80]
    note_html = client.get(url("dashboard_tile", dashboard.dashboard_id, 2), headers=HTMX)
    assert "<strong>Sales</strong>" in note_html.content.decode()
    assert ">450</span>" in note_html.content.decode()

    # bad JSON keeps nothing (logged), never an error page
    response = layout(client, dashboard, {"t2_text": "x", "t2_values": "{oops"})
    assert response.status_code == 200 and dashboard.tiles[1].values == []


@pytest.mark.django_db
def test_at_most_ten_values(setup, client):  # noqa: F811
    _, query, dashboard = setup
    add(client, dashboard, kind="note", text="x", t0_dataset=query.spec.dataset_id)
    text = " ".join(f"{{V{number}}}" for number in range(12))
    values = [value(f"V{number}") for number in range(12)]
    layout(client, dashboard, {"t1_text": text, "t1_values": json.dumps(values)})
    assert len(dashboard.tiles[0].values) == dash.MAX_NOTE_VALUES


@pytest.mark.django_db
def test_note_preview_shows_marks_chips_and_typos(setup, client):  # noqa: F811
    _, query, dashboard = setup
    add(client, dashboard, kind="note", text="x")
    response = client.post(
        url("note_preview", dashboard.dashboard_id, 1),
        {
            "t1_text": "# Hi {A} {Sum of Amount} {Sum of Amout}",
            "t1_values": json.dumps([value("A")]),
            "t1_dataset": query.spec.dataset_id,
        },
        headers=HTMX,
    )
    html = response.content.decode()
    assert html.startswith('<div class="text-xl font-bold">Hi <span class="badge')
    assert html.count('class="badge') == 2  # {A} and the typed {Sum of Amount}
    assert "⚠ unknown value {Sum of Amout}" in html and "No field “Amout”" in html
    empty = client.post(
        url("note_preview", dashboard.dashboard_id, 1), {"t1_text": ""}, headers=HTMX
    )
    assert "Nothing typed yet" in empty.content.decode()


@pytest.mark.django_db
def test_html_file_has_colours_formatting_and_values(setup, client):  # noqa: F811
    _, query, dashboard = setup
    add(client, dashboard, kind="note", text="x", t0_dataset=query.spec.dataset_id)
    layout(
        client,
        dashboard,
        {"t1_color": "red", "t1_tone": "soft", "t1_text": "__Total__ {Sum of Amount}"},
    )
    html = client.post(url("dashboard_export", dashboard.dashboard_id)).content.decode()
    assert "bg-red-500/10 border-red-500/40" in html
    assert "<u>Total</u>" in html and ">450</span>" in html


@pytest.mark.django_db
def test_add_tile_box_sets_colour_formatting_and_values(setup, client):  # noqa: F811
    _, query, dashboard = setup
    page = client.get(url("dashboard", dashboard.dashboard_id) + "?edit=1").content.decode()
    box = page.split('id="add-tile-dialog"')[1]
    assert 'name="t0_text"' in box and "＋ Insert value" in box and 'name="t0_color"' in box
    add(
        client,
        dashboard,
        kind="note",
        t0_text="**Sales** {T}",
        t0_dataset=query.spec.dataset_id,
        t0_values=json.dumps([value("T")]),
        t0_color="teal",
        t0_tone="strong",
    )
    add(
        client,
        dashboard,
        kind="card",
        card_source="query",
        card_value=f"{query.query_id}:{query.spec.values[0].key}",
        t0_color="red",
    )
    note, card = dashboard.tiles
    assert (note.color, note.tone, note.text) == ("teal", "strong", "**Sales** {T}")
    assert [value.label for value in note.values] == ["T"]
    assert (card.color, card.tone) == ("red", "soft")
    html = client.get(url("dashboard_tile", dashboard.dashboard_id, 1), headers=HTMX)
    assert (
        "<strong>Sales</strong>" in html.content.decode() and ">450</span>" in html.content.decode()
    )

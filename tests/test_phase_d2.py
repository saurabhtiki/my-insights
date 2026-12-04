"""Phase D2: a recipe replays the Transform Data steps on next month's raw files.

Nov: sales.csv (title rows, Total) + customers.csv → Transform Data (header row 3, skip last 1,
Profit = [Sales] - [Cost]) → Send → link "Sales with managers" → Save recipe.
Dec: Load recipe → raw files → Apply → the same cleaning, then the link is built again."""

import json

import pandas as pd
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils.html import escape
from transform_data.state import registry

from my_insights import transform_replay
from my_insights.linking import save_link
from my_insights.recipe import guess_matches
from my_insights.workspace import LinkSpec, LinkStep
from tests.test_phase_d1 import by_name, open_transform, workspace_of

pytestmark = pytest.mark.django_db

HX = {"HTTP_HX_REQUEST": "true"}
SALES_NOV = (
    "Sales report\nPeriod: Nov\nRegion,Sales,Cost\nNorth,100,60\nSouth,200,150\nTotal,300,210\n"
)
SALES_DEC = (
    "Sales report\nPeriod: Dec\nRegion,Sales,Cost\n"
    "North,400,100\nSouth,500,200\nEast,50,10\nTotal,950,310\n"
)
CUSTOMERS = "Region,Manager\nNorth,Asha\nSouth,Ravi\nEast,Mehta\n"
PROFIT = {
    "operation": "add_calculated_column",
    "in_source": "sales",
    "p_new_column": "Profit",
    "p_expression": "[Sales] - [Cost]",
    "p_decimals": "",
    "output_mode": "in_place",
}


def csv(name: str, text: str) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, text.encode(), content_type="text/csv")


@pytest.fixture(autouse=True)
def no_transform_work():
    registry.discard_all()
    yield
    registry.discard_all()


def november(client):
    """Clean Nov's files in Transform Data, send both, link them; returns the workspace."""
    open_transform(client)
    client.post(
        "/transform/upload/preview/",
        {"files": [csv("sales.csv", SALES_NOV), csv("customers.csv", CUSTOMERS)]},
        **HX,
    )
    upload_id = registry.for_request(client)[0].pending_files.upload_id
    client.post(
        "/transform/upload/load/",
        {"upload_id": upload_id, "header-0-0": "3", "skip-0-0": "1"},
        **HX,
    )
    assert client.post("/transform/step/save/", PROFIT).status_code in (200, 204, 302)
    response = client.post("/transform/host/return/", {"output": ["sales", "customers"]})
    assert response.url == reverse("my_insights:home")
    workspace = workspace_of(client)
    sales, customers = by_name(workspace)["sales"], by_name(workspace)["customers"]
    save_link(
        workspace,
        LinkSpec(
            main_id=sales.dataset_id,
            steps=[LinkStep(customers.dataset_id, pairs=[("Region", "Region")])],
        ),
        "Sales with managers",
    )
    return workspace


def save_and_load(client, change=None) -> dict:
    recipe = json.loads(
        client.post(reverse("my_insights:recipe_save"), {"name": "Monthly"}).content
    )
    if change:
        change(recipe)
    response = client.post(
        reverse("my_insights:recipe_upload"),
        {"recipe": SimpleUploadedFile("m.json", json.dumps(recipe).encode(), "application/json")},
    )
    assert response.url == reverse("my_insights:recipe_match")
    return recipe


def picks(workspace) -> dict:
    return {
        f"match_{rid}": pick
        for rid, pick in guess_matches(workspace.pending_recipe, workspace).items()
    }


def give_files(client, workspace, sales=SALES_DEC, customers=CUSTOMERS):
    return client.post(
        reverse("my_insights:recipe_match"),
        {
            **picks(workspace),
            "token": workspace.pending_recipe["token"],
            "raw_0_0": csv("sales_dec.csv", sales),
            "raw_0_1": csv("customers.csv", customers),
        },
    )


def apply(client, workspace):
    return client.post(
        reverse("my_insights:recipe_match"),
        {**picks(workspace), "action": "apply", "token": workspace.pending_recipe["token"]},
    )


# ---------- saving ----------


def test_the_recipe_holds_the_steps_and_where_the_raw_files_came_from(client):
    november(client)
    recipe = save_and_load(client)
    [steps] = recipe["transforms"].values()
    assert [t["source"]["file_name"] for t in steps["tables"]] == ["sales.csv", "customers.csv"]
    assert steps["tables"][0]["source"]["header_row"] == 3
    assert steps["tables"][0]["source"]["skip_bottom"] == 1
    assert steps["steps"][0]["operation"] == "add_calculated_column"
    sources = {e["name"]: e.get("transform") for e in recipe["datasets"] if e["kind"] == "source"}
    assert sources["sales"]["output"] == "sales" and sources["customers"]["output"] == "customers"


def test_secrets_of_a_database_input_follow_recipe_keep_secrets(client):
    from tests.conftest import insights_settings

    workspace = november(client)
    sales = by_name(workspace)["sales"]
    sales.transform_source.recipe["tables"][0]["source"] = {
        "type": "database", "kind": "postgres", "host": "db1", "port": 5432, "database": "erp",
        "user": "r", "password": "pa55", "require_ssl": False, "select": "SELECT 1",
        "table": "", "odd_values": {},
    }  # fmt: skip
    with insights_settings(RECIPE_KEEP_SECRETS=False):
        text = client.post(reverse("my_insights:recipe_save"), {"name": "M"}).content.decode()
    assert "pa55" not in text and '"password": ""' in text
    kept = client.post(reverse("my_insights:recipe_save"), {"name": "M"}).content.decode()
    assert "pa55" in kept  # kept by default (RECIPE_KEEP_SECRETS = True)


# ---------- applying ----------


def test_apply_reads_the_new_raw_files_the_same_way_and_builds_the_rest(client):
    workspace = november(client)
    save_and_load(client)
    page = client.get(reverse("my_insights:recipe_match")).content.decode()
    assert "Raw data for the Transform Data steps" in page
    assert "sales.csv (header row 3, skip last 1)" in page
    assert "Add the raw files above: sales.csv, customers.csv." in page
    page = give_files(client, workspace).content.decode()
    assert "✓ sales_dec.csv" in page and "⚙ On Apply" in page
    response = apply(client, workspace)
    assert response.url == reverse("my_insights:home")
    home = client.get(response.url).content.decode()
    assert "Applied the recipe “Monthly”" in home
    assert "Ran the Transform Data steps for sales, customers on the new data." in home
    combined = by_name(workspace)["Sales with managers"]
    main = workspace.datasets[combined.link.main_id]
    assert main.row_count == 3  # Dec's rows; the Total row skipped again
    rows = workspace.connection.execute(
        f'SELECT "Region", "Profit", "Manager" FROM {combined.table_name} ORDER BY 1'
    ).fetchall()
    assert rows == [("East", 40, "Mehta"), ("North", 300, "Asha"), ("South", 300, "Ravi")]
    assert main.transform_source is not None  # Change steps works on it, and the next recipe
    assert workspace.pending_recipe is None


def test_a_moved_header_is_found(client):
    workspace = november(client)
    save_and_load(client)
    moved = "Printed by Asha\n" + SALES_DEC
    give_files(client, workspace, sales=moved)
    response = apply(client, workspace)
    assert response.url == reverse("my_insights:home")
    home = client.get(response.url).content.decode()
    assert "the header is on row 4 now (was 3)" in home


def test_new_odd_values_open_transform_data_then_send_comes_back_ready(client):
    workspace = november(client)
    save_and_load(client)
    odd = SALES_DEC.replace("East,50,10", "East,N/A,10")
    give_files(client, workspace, sales=odd)
    response = apply(client, workspace)
    assert response.status_code == 302 and response.url.startswith("/transform/")
    page = client.get(response.url).content.decode()
    assert "not seen last time" in page and "Sales" in page
    transform = registry.for_request(client)[0]
    assert set(transform.uploads) == {"sales", "customers"}  # the data read, no upload again
    assert transform.uploads["sales"].input_source["odd_values"] == {"Sales": "keep"}
    assert workspace.pending_recipe is not None and not by_name(workspace).get(
        "Sales with managers (2)"
    )

    # the user fixes it there (as a step would): N/A → blank, so Sales is a number column
    fixed = transform.uploads["sales"].frame.copy()
    fixed["Sales"] = pd.to_numeric(fixed["Sales"], errors="coerce")
    sources = {n: t.input_source for n, t in transform.uploads.items()}
    tables = {"sales": fixed, "customers": transform.uploads["customers"].frame}
    transform.start_for_host(tables, transform.steps, transform.host, sources=sources)
    back = client.post("/transform/host/return/", {"output": ["sales", "customers"]})
    assert back.url == reverse("my_insights:recipe_match")
    page = client.get(back.url).content.decode()
    assert page.count("✓ Ready from Transform Data") == 2
    done = apply(client, workspace)
    assert done.url == reverse("my_insights:home")
    combined = by_name(workspace)["Sales with managers"]
    assert workspace.datasets[combined.link.main_id].row_count == 3


def test_a_failing_step_opens_transform_data_and_nothing_is_kept(client):
    workspace = november(client)
    save_and_load(client)
    before = set(workspace.datasets)
    no_cost = SALES_DEC.replace(",Cost", ",Costs")
    give_files(client, workspace, sales=no_cost)
    response = apply(client, workspace)
    assert response.url.startswith("/transform/")
    assert set(workspace.datasets) == before
    assert "Step 1" in client.get(response.url).content.decode()


def test_an_unreadable_file_is_shown_on_the_match_screen(client):
    workspace = november(client)
    save_and_load(client)
    client.post(
        reverse("my_insights:recipe_match"),
        {
            **picks(workspace),
            "token": workspace.pending_recipe["token"],
            "raw_0_0": SimpleUploadedFile("sales.csv", b"\x00\x01\x02", "text/csv"),
            "raw_0_1": csv("customers.csv", CUSTOMERS),
        },
    )
    before = set(workspace.datasets)
    page = apply(client, workspace).content.decode()
    assert "could not run" in page
    assert set(workspace.datasets) == before and workspace.pending_recipe is not None


def test_without_transform_data_the_row_falls_back_to_a_cleaned_dataset(client, monkeypatch):
    workspace = november(client)
    save_and_load(client)
    monkeypatch.setattr(transform_replay, "transform_available", lambda: False)
    page = client.get(reverse("my_insights:recipe_match")).content.decode()
    assert escape(transform_replay.NOT_INSTALLED) in page
    assert 'value="transform"' not in page
    assert set(guess_matches(workspace.pending_recipe, workspace).values()) <= set(
        workspace.datasets
    )


def test_an_old_recipe_without_steps_works_the_old_way(client):
    def old(recipe):
        recipe.pop("transforms")
        for entry in recipe["datasets"]:
            entry.pop("transform", None)

    workspace = november(client)
    save_and_load(client, old)
    page = client.get(reverse("my_insights:recipe_match")).content.decode()
    assert "Raw data for the Transform Data steps" not in page and "✓ Ready" in page
    assert apply(client, workspace).url == reverse("my_insights:home")


# ---------- review fixes ----------


@pytest.mark.parametrize(
    "damage",
    [
        lambda r: next(iter(r["transforms"].values())).update(tables=["x"]),
        lambda r: next(iter(r["transforms"].values()))["tables"][0]["source"].pop("file_name"),
        lambda r: next(iter(r["transforms"].values())).update(outputs=["other"]),
    ],
)
def test_a_damaged_transform_part_is_refused_on_load(client, damage):
    november(client)
    recipe = json.loads(client.post(reverse("my_insights:recipe_save"), {"name": "M"}).content)
    damage(recipe)
    response = client.post(
        reverse("my_insights:recipe_upload"),
        {"recipe": SimpleUploadedFile("m.json", json.dumps(recipe).encode(), "application/json")},
    )
    assert response.url == reverse("my_insights:home")
    assert "Transform Data" in client.get(response.url).content.decode()


def test_unreadable_steps_are_a_message_not_a_crash(client):
    workspace = november(client)
    save_and_load(client)
    [steps] = workspace.pending_recipe["transforms"].values()
    steps["version"] = 99  # written by a newer Transform Data
    give_files(client, workspace)
    page = apply(client, workspace).content.decode()
    assert "could not run" in page and workspace.pending_recipe is not None


def test_too_many_rows_from_the_steps_is_refused(client):
    from tests.conftest import insights_settings

    workspace = november(client)
    save_and_load(client)
    give_files(client, workspace)
    before = set(workspace.datasets)
    with insights_settings(MAX_ROWS=2):
        page = apply(client, workspace).content.decode()
    assert "more than the limit" in page and set(workspace.datasets) == before


def test_picks_survive_a_trip_to_transform_data(client):
    workspace = november(client)
    save_and_load(client)
    rows = {
        e["name"]: e["id"] for e in workspace.pending_recipe["datasets"] if e["kind"] == "source"
    }
    nov_customers = by_name(workspace)["customers"].dataset_id
    chosen = {
        f"match_{rows['sales']}": "transform",
        f"match_{rows['customers']}": str(nov_customers),  # last month's, picked by hand
        "token": workspace.pending_recipe["token"],
        "raw_0_0": csv("sales.csv", SALES_DEC.replace(",Cost", ",Costs")),
        "raw_0_1": csv("customers.csv", CUSTOMERS),  # the steps read both raw files
    }
    client.post(reverse("my_insights:recipe_match"), chosen)
    picked_only = {k: v for k, v in chosen.items() if not k.startswith("raw_")}
    response = client.post(reverse("my_insights:recipe_match"), {**picked_only, "action": "apply"})
    assert response.url.startswith("/transform/")
    from my_insights.recipe_views import _last_picks

    assert _last_picks(workspace.pending_recipe, workspace)[rows["customers"]] == nov_customers

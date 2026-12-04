"""Phase D1: Upload & transform. Transform Data opens from Step 1, the user cleans data there,
ticks tables and sends them back as datasets; "Change steps" replaces them in place."""

import pandas as pd
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from transform_data.state import registry

from my_insights import rules, transform_link
from my_insights.linking import save_link
from my_insights.workspace import SESSION_KEY, LinkSpec, LinkStep, store
from tests.conftest import csv_bytes, insights_settings

pytestmark = pytest.mark.django_db

SALES = pd.DataFrame(
    {
        "Invoice": ["INV-1", "INV-2", "INV-3"],
        "Customer ID": ["C1", "C2", "C1"],
        "Qty": [2, 5, 1],
        "Amount": [1200.5, None, 700.0],
        "Date": pd.to_datetime(["2026-04-01", "2026-04-15", "2026-05-03"]),
        "Paid": [True, False, True],
    }
)
CUSTOMERS = pd.DataFrame({"Customer ID": ["C1", "C2"], "Name": ["Asha", "Ravi"]})


@pytest.fixture(autouse=True)
def no_transform_work():
    registry.discard_all()
    yield
    registry.discard_all()


def workspace_of(client):
    return store.get(client.session[SESSION_KEY])


def open_transform(client):
    response = client.post(reverse("my_insights:transform_start"))
    assert response.status_code == 302 and response.url.startswith("/transform/")
    return response


def send(client, tables: dict, ticks=None, follow=False):
    """As if the user had added `tables` on the Transform Data page and pressed Send."""
    page, _ = registry.for_request(client)
    page.start_for_host(tables, page.steps, page.host, page.recipe_tables)
    return client.post("/transform/host/return/", {"output": ticks or list(tables)}, follow=follow)


def by_name(workspace):
    return {d.name: d for d in workspace.datasets.values()}


# ---------- the tab ----------


def test_the_tab_shows_when_installed_and_switched_on(client):
    page = client.get(reverse("my_insights:home")).content.decode()
    assert "Upload &amp; transform" in page and "Open Transform Data" in page


def test_switched_off_hides_the_tab_and_the_addresses(client):
    with insights_settings(ALLOW_TRANSFORM=False):
        page = client.get(reverse("my_insights:home")).content.decode()
        assert "Open Transform Data" not in page
        assert client.post(reverse("my_insights:transform_start")).status_code == 404
        assert client.post(reverse("my_insights:dataset_transform", args=[1])).status_code == 404


def test_open_shows_transform_data_empty_for_my_insights(client):
    open_transform(client)
    page = client.get("/transform/").content.decode()
    assert "Opened from My Insights" in page and "Start by adding your data" in page
    host = registry.for_request(client)[0].host
    assert host.several and host.return_hook == transform_link.HOOK


# ---------- sending tables ----------


def test_ticked_tables_become_datasets_with_the_right_types(client):
    open_transform(client)
    response = send(client, {"sales_clean": SALES, "customers": CUSTOMERS})
    assert response.status_code == 302 and response.url == reverse("my_insights:home")
    workspace = workspace_of(client)
    sales, customers = by_name(workspace)["sales_clean"], by_name(workspace)["customers"]
    kinds = {c.name: c.kind for c in sales.columns}
    assert kinds == {
        "Invoice": "text",
        "Customer ID": "text",
        "Qty": "integer",
        "Amount": "number",
        "Date": "date",
        "Paid": "boolean",
    }
    assert sales.row_count == 3 and customers.row_count == 2
    assert next(c for c in sales.columns if c.name == "Amount").blanks == 1
    assert sales.transform_source.output == "sales_clean"
    assert sales.transform_source.group == customers.transform_source.group
    total = workspace.connection.execute(f'SELECT sum("Amount") FROM {sales.table_name}')
    assert total.fetchall() == [(1900.5,)]
    page = client.get(reverse("my_insights:home")).content.decode()
    assert "Loaded from Transform Data: sales_clean (3 rows), customers (2 rows)." in page
    assert "🔧 Transform Data" in page and "Change steps" in page
    assert registry.for_request(client)[0] is None  # Transform Data's work is cleared


def test_only_ticked_tables_are_sent(client):
    open_transform(client)
    send(client, {"sales": SALES, "helper": CUSTOMERS}, ticks=["sales"])
    assert list(by_name(workspace_of(client))) == ["sales"]


def test_an_empty_table_keeps_its_columns_and_types(client):
    empty = pd.DataFrame(
        {"Amount": pd.Series([], dtype="float64"), "Name": pd.Series([], dtype=object)}
    )
    open_transform(client)
    send(client, {"returns": empty})
    returns = by_name(workspace_of(client))["returns"]
    assert returns.row_count == 0
    assert [(c.name, c.kind) for c in returns.columns] == [("Amount", "number"), ("Name", "text")]


def test_too_many_rows_is_refused_on_transform_data_and_nothing_is_added(client):
    open_transform(client)
    with insights_settings(MAX_ROWS=2):
        page = send(client, {"sales": SALES, "customers": CUSTOMERS}, follow=True)
    text = page.content.decode()
    assert "more than the limit of 2" in text and "Nothing was sent to My Insights" in text
    assert not workspace_of(client).datasets
    assert registry.for_request(client)[0] is not None  # still on Transform Data


def test_a_bad_table_undoes_the_ones_before_it(client):
    open_transform(client)
    no_name = pd.DataFrame({"": [1, 2], "Amount": [3, 4]})  # a column without a name
    page = send(client, {"customers": CUSTOMERS, "broken": no_name}, follow=True)
    assert "“broken”:" in page.content.decode()
    assert not workspace_of(client).datasets


def test_a_name_already_used_by_other_data_gets_a_number(client):
    client.post(
        reverse("my_insights:upload"),
        {"files": [SimpleUploadedFile("sales.csv", csv_bytes("a,b", "1,2"))]},
    )
    open_transform(client)
    send(client, {"sales": SALES})
    assert set(by_name(workspace_of(client))) == {"sales", "sales (2)"}


def test_exception_rules_run_after_a_send(client, monkeypatch):
    seen = []

    def fake_run(request, workspace, datasets):
        seen.extend(d.name for d in datasets)
        return [{"ok": False, "warn": True, "title": "Flags", "message": "1 rule ran."}]

    monkeypatch.setattr(rules, "run_after_load", fake_run)
    open_transform(client)
    send(client, {"sales": SALES})
    assert seen == ["sales"]
    assert "1 rule ran." in client.get(reverse("my_insights:home")).content.decode()


# ---------- Change steps ----------


def test_change_steps_reopens_with_the_steps_and_replaces_in_place(client):
    open_transform(client)
    send(client, {"sales": SALES, "customers": CUSTOMERS})
    workspace = workspace_of(client)
    sales, customers = by_name(workspace)["sales"], by_name(workspace)["customers"]
    combined = save_link(
        workspace,
        LinkSpec(
            main_id=sales.dataset_id,
            steps=[LinkStep(customers.dataset_id, pairs=[("Customer ID", "Customer ID")])],
        ),
        "Sales with names",
    )

    response = client.post(reverse("my_insights:dataset_transform", args=[sales.dataset_id]))
    assert response.status_code == 302 and response.url.startswith("/transform/")
    page = registry.for_request(client)[0]
    assert page.host.outputs == ["sales", "customers"]  # pre-ticked as last time
    assert [t.name for t in page.recipe_tables] == ["sales", "customers"]

    more = pd.concat([SALES, SALES.iloc[[0]]]).drop(columns=["Paid"])
    send(client, {"sales": more, "customers": CUSTOMERS})
    assert set(workspace.datasets) == {sales.dataset_id, customers.dataset_id, combined.dataset_id}
    assert sales.name == "sales" and sales.row_count == 4
    count = workspace.connection.execute(f"SELECT count(*) FROM {combined.table_name}")
    assert count.fetchall() == [(4,)]
    text = client.get(reverse("my_insights:home")).content.decode()
    assert "no longer has: Paid" in text
    assert "Updated from Transform Data: sales (4 rows), customers (2 rows)." in text
    assert "Loaded from Transform Data:" not in text


def test_no_link_hint_for_a_table_already_joined_in(client):
    """sales_clean already has the customers' columns (joined in Transform Data): no hint."""
    from my_insights.linking import suggest_links

    joined = SALES.merge(CUSTOMERS, on="Customer ID")
    open_transform(client)
    send(client, {"sales_clean": joined, "customers": CUSTOMERS})
    assert suggest_links(workspace_of(client)) == []
    open_transform(client)
    send(client, {"sales": SALES, "customers": CUSTOMERS})  # not joined: the hint is back
    hints = suggest_links(workspace_of(client))
    names = {workspace_of(client).datasets[h.main_id].name for h in hints}
    assert names == {"sales"}


def test_a_renamed_dataset_is_still_replaced(client):
    open_transform(client)
    send(client, {"sales": SALES})
    workspace = workspace_of(client)
    [sales] = workspace.datasets.values()
    sales.name = "April sales"
    client.post(reverse("my_insights:dataset_transform", args=[sales.dataset_id]))
    send(client, {"sales": SALES.head(1)})
    assert list(workspace.datasets.values()) == [sales]
    assert sales.name == "April sales" and sales.row_count == 1


def test_a_table_no_longer_sent_is_marked(client):
    open_transform(client)
    send(client, {"sales": SALES, "customers": CUSTOMERS})
    workspace = workspace_of(client)
    customers = by_name(workspace)["customers"]
    client.post(reverse("my_insights:dataset_transform", args=[customers.dataset_id]))
    send(client, {"sales": SALES}, ticks=["sales"])
    assert customers.notice == transform_link.NOT_SENT
    assert not by_name(workspace)["sales"].notice


def test_a_new_upload_and_transform_does_not_replace_earlier_datasets(client):
    open_transform(client)
    send(client, {"sales": SALES})
    open_transform(client)
    send(client, {"sales": SALES})
    assert set(by_name(workspace_of(client))) == {"sales", "sales (2)"}


def test_change_steps_on_other_data_is_refused(client):
    client.post(
        reverse("my_insights:upload"),
        {"files": [SimpleUploadedFile("sales.csv", csv_bytes("a,b", "1,2"))]},
    )
    [dataset] = workspace_of(client).datasets.values()
    response = client.post(
        reverse("my_insights:dataset_transform", args=[dataset.dataset_id]), follow=True
    )
    assert "not from Transform Data" in response.content.decode()


# ---------- end to end through Transform Data's own pages ----------


def test_upload_a_file_in_transform_data_and_send_it(client):
    open_transform(client)
    upload = SimpleUploadedFile(
        "orders.csv", csv_bytes("Order,Amount", "A1,100", "A2,250"), content_type="text/csv"
    )
    client.post("/transform/upload/", {"files": [upload]})
    page = client.get("/transform/").content.decode()
    assert "Send to My Insights" in page
    response = client.post("/transform/host/return/", {"output": ["orders"]})
    assert response.url == reverse("my_insights:home")
    orders = by_name(workspace_of(client))["orders"]
    assert orders.row_count == 2 and orders.columns[1].kind == "integer"


# ---------- review fixes ----------


def test_a_table_without_columns_gets_a_plain_message(client):
    open_transform(client)
    page = send(client, {"nothing": pd.DataFrame(index=[0, 1])}, follow=True)
    assert "“nothing”: It has no columns." in page.content.decode()
    assert not workspace_of(client).datasets


def test_a_table_of_blank_rows_is_kept_with_its_types(client):
    blank = pd.DataFrame({"Amount": [float("nan")] * 3, "Name": [None] * 3})
    open_transform(client)
    send(client, {"blank": blank})
    dataset = by_name(workspace_of(client))["blank"]
    assert dataset.row_count == 0 and dataset.columns[0].kind == "number"


def test_a_table_not_sent_gets_the_newest_steps(client):
    open_transform(client)
    send(client, {"sales": SALES, "customers": CUSTOMERS})
    workspace = workspace_of(client)
    sales, customers = by_name(workspace)["sales"], by_name(workspace)["customers"]
    client.post(reverse("my_insights:dataset_transform", args=[sales.dataset_id]))
    send(client, {"sales": SALES}, ticks=["sales"])
    assert customers.transform_source.recipe == sales.transform_source.recipe
    assert customers.transform_source.output == "customers"


def test_a_replacement_error_names_the_table_not_a_temporary_name(client):
    open_transform(client)
    send(client, {"sales": SALES})
    [sales] = workspace_of(client).datasets.values()
    client.post(reverse("my_insights:dataset_transform", args=[sales.dataset_id]))
    page = send(client, {"sales": pd.DataFrame({"": [1], "Amount": [2]})}, follow=True)
    text = page.content.decode()
    assert "“sales”:" in text and "(new)" not in text
    assert sales.row_count == 3  # the earlier data is kept


def test_no_tab_when_transform_data_has_no_address(client, monkeypatch):
    def no_address(name, *args, **kwargs):
        if name.startswith("transform_data:"):
            raise transform_link.NoReverseMatch(name)
        return reverse(name, *args, **kwargs)

    monkeypatch.setattr(transform_link, "reverse", no_address)
    assert not transform_link.transform_available()

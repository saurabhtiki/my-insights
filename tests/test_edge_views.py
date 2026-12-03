"""Edge cases through the web pages, recipes and filters with special characters."""

import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from my_insights import querying
from my_insights.loading import load_file
from my_insights.recipe import RecipeError, read_recipe
from my_insights.workspace import FilterItem, GroupItem, ValueItem
from tests.conftest import csv_bytes
from tests.test_querying import HTMX, run, spec_of
from tests.test_views import UPLOAD, stock_file, workspace_of

pytestmark = pytest.mark.django_db


def url(name, *args):
    return reverse(f"my_insights:{name}", args=args)


# ---------- 26. wrong file types ----------


@pytest.mark.parametrize(
    "file_name", ["virus.exe", "report.pdf", "notes.docx", "noextension", "old.xls"]
)
def test_wrong_file_type_is_refused_with_a_message(client, file_name):
    bad = SimpleUploadedFile(file_name, b"MZ\x90\x00junk")
    response = client.post(UPLOAD, {"files": [bad]}, headers=HTMX)
    assert response.status_code == 200
    assert b"Only CSV" in response.content or b"Save As" in response.content
    assert workspace_of(client).datasets == {}


def test_a_pdf_renamed_to_csv_is_refused(client):
    fake_csv = SimpleUploadedFile("report.csv", b"%PDF-1.4\n\x00\x01\x02binary")
    response = client.post(UPLOAD, {"files": [fake_csv]}, headers=HTMX)
    assert response.status_code == 200
    assert workspace_of(client).datasets == {}


def test_upload_with_no_file_does_not_crash(client):
    response = client.post(UPLOAD, {}, headers=HTMX)
    assert response.status_code in (200, 400)


# ---------- 25. things that do not exist ----------


@pytest.mark.parametrize(
    "name",
    ["dataset", "dataset_fields", "dashboard", "query_remove", "chart_remove", "dashboard_remove"],
)
def test_unknown_id_is_a_clean_answer_not_a_crash(client, name):
    client.post(UPLOAD, {"files": [stock_file()]}, headers=HTMX)
    target = url(name, 9999)
    for response in (client.get(target, headers=HTMX), client.post(target, headers=HTMX)):
        assert response.status_code in (200, 204, 302, 404, 405), response.status_code


def test_unknown_tile_is_a_clean_answer(client):
    client.post(UPLOAD, {"files": [stock_file()]}, headers=HTMX)
    client.post(url("dashboard_create"), {"name": "Board"})
    board = next(iter(workspace_of(client).dashboards.values()))
    response = client.get(url("dashboard_tile", board.dashboard_id, 9999), headers=HTMX)
    assert response.status_code in (200, 204, 404)


def test_pages_without_any_data_still_open(client):
    for name in ("home", "fields", "queries", "dashboards", "query", "link"):
        assert client.get(url(name)).status_code in (200, 302), name


# ---------- 27. blank or silly names ----------


def test_blank_dashboard_name_gets_a_default_name(client):
    client.post(UPLOAD, {"files": [stock_file()]}, headers=HTMX)
    client.post(url("dashboard_create"), {"name": "   "})
    boards = list(workspace_of(client).dashboards.values())
    assert len(boards) == 1 and boards[0].name.strip()


def test_blank_dataset_rename_is_refused_with_a_message(client):
    client.post(UPLOAD, {"files": [stock_file()]}, headers=HTMX)
    dataset = next(iter(workspace_of(client).datasets.values()))
    response = client.post(url("dataset_rename", dataset.dataset_id), {"name": "  "}, headers=HTMX)
    assert response.status_code == 400
    assert workspace_of(client).datasets[dataset.dataset_id].name == "stock"


def test_rename_to_an_existing_name_is_refused(client):
    client.post(UPLOAD, {"files": [stock_file("a.csv"), stock_file("b.csv")]}, headers=HTMX)
    first, second = workspace_of(client).datasets.values()
    response = client.post(
        url("dataset_rename", second.dataset_id), {"name": first.name}, headers=HTMX
    )
    assert response.status_code == 400
    assert workspace_of(client).datasets[second.dataset_id].name == "b"


# ---------- 22. hand-edited recipe files ----------


@pytest.mark.parametrize(
    ("raw", "says"),
    [
        (b"", "not a My Insights recipe|not valid JSON"),
        (b"{not json", "not valid JSON"),
        (b"[]", "not a My Insights recipe"),
        (b"null", "not a My Insights recipe"),
        (b'{"hello": 1}', "not a My Insights recipe"),
        (b"\xff\xfe\x00bad", "not valid JSON|not a My Insights recipe"),
        (b"[" * 100_000, "nested too deeply|not valid JSON|larger"),
    ],
)
def test_garbage_recipe_is_refused_with_a_message(raw, says):
    with pytest.raises(RecipeError, match=says):
        read_recipe(raw)


def test_recipe_from_a_newer_version_is_refused():
    from my_insights.recipe import MARKER

    with pytest.raises(RecipeError, match="newer My Insights"):
        read_recipe(json.dumps({MARKER: 999}))


def test_recipe_with_a_wrong_version_type_is_refused():
    from my_insights.recipe import MARKER

    for bad_version in ("2", None, True, [1]):
        with pytest.raises(RecipeError, match="version"):
            read_recipe(json.dumps({MARKER: bad_version}))


def test_recipe_that_is_not_bytes_or_text_is_refused():
    with pytest.raises(RecipeError):
        read_recipe(12345)


# ---------- 21. filters with % and _ and quotes ----------


@pytest.fixture
def codes(workspace):
    data = csv_bytes("Code,Qty", '"100%",1', "1000,2", "A_B,3", "AxB,4", "\"it's\",5", "plain,6")
    return workspace, load_file(workspace, "codes.csv", data)[0]


def matching(workspace, dataset, op, value):
    spec = spec_of(
        dataset,
        groups=[GroupItem("c", "Code")],
        filters=[FilterItem("f", "Code", "", op, [value])],
    )
    _, rows, _, _ = run(workspace, dataset, spec)
    return sorted(row[0] for row in rows)


def test_percent_sign_is_matched_literally_not_as_a_wildcard(codes):
    workspace, dataset = codes
    assert matching(workspace, dataset, "contains", "%") == ["100%"]


def test_underscore_is_matched_literally_not_as_a_wildcard(codes):
    workspace, dataset = codes
    assert matching(workspace, dataset, "contains", "_") == ["A_B"]


def test_equals_a_value_with_percent_and_quote(codes):
    workspace, dataset = codes
    assert matching(workspace, dataset, "in", "100%") == ["100%"]
    assert matching(workspace, dataset, "in", "it's") == ["it's"]


def test_filter_value_that_looks_like_sql_is_just_text(codes):
    workspace, dataset = codes
    assert matching(workspace, dataset, "in", "x'; DROP TABLE codes;--") == []
    assert len(workspace.datasets) == 1
    spec = spec_of(dataset, values=[ValueItem("n", "*", "rows")])
    _, rows, _, _ = run(workspace, dataset, spec)
    assert rows == [[6]]
    assert querying.BLANK  # module still sane

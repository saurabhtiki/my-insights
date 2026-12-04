"""Edge cases when reading files: odd headers, odd characters, odd numbers, ragged rows."""

import pytest

from my_insights import querying
from my_insights.loading import UploadRejected, load_file
from my_insights.workspace import QuerySpec, ValueItem
from tests.conftest import csv_bytes, excel_bytes


def names(dataset) -> list[str]:
    return [column.name for column in dataset.columns]


def kinds(dataset) -> dict:
    return {column.name: column.kind for column in dataset.columns}


def all_rows(workspace, dataset):
    return workspace.connection.execute(f"SELECT * FROM {dataset.table_name}").fetchall()


# ---------- 1. duplicate headers ----------


def test_duplicate_header_is_refused_and_nothing_is_kept(workspace):
    with pytest.raises(UploadRejected, match="“Amount” is used twice"):
        load_file(workspace, "d.csv", csv_bytes("Amount,Amount,Region", "1,2,N"))
    assert workspace.datasets == {}


# ---------- 2 + 3. odd column names (today: loaded as typed, no rename step yet) ----------


def test_symbol_only_headers_load_as_typed(workspace):
    [dataset] = load_file(workspace, "s.csv", csv_bytes("#,%,Name", "1,50,Asha", "2,60,Ravi"))
    assert names(dataset) == ["#", "%", "Name"]
    assert all_rows(workspace, dataset) == [(1, 50, "Asha"), (2, 60, "Ravi")]


@pytest.mark.parametrize("header", ["select", "order", 'Sales"; DROP TABLE x;--', "a b'c"])
def test_sql_looking_header_loads_and_can_be_queried(workspace, header):
    [dataset] = load_file(
        workspace, "q.csv", csv_bytes(f'"{header.replace(chr(34), chr(34) * 2)}",Qty', "1,5", "2,7")
    )
    assert header in names(dataset)
    spec = QuerySpec(dataset.dataset_id, [], [ValueItem("v1", header, "sum")], [], [], None)
    plan = querying.plan_query(spec, dataset)
    assert not plan.problems, plan.problems
    result = querying.run_query(workspace.connection, plan, None)
    assert list(result.rows[0].values()) == [3]
    assert len(workspace.datasets) == 1  # nothing was dropped


# ---------- 4. unicode, BOM, emoji ----------


def test_unicode_and_bom_survive(workspace):
    data = "﻿नाम,Note\nअमित 😀,café\n".encode()
    [dataset] = load_file(workspace, "u.csv", data)
    assert names(dataset) == ["नाम", "Note"]  # BOM is not glued to the first name
    assert all_rows(workspace, dataset) == [("अमित 😀", "café")]


# ---------- 5. header only ----------


def test_header_only_csv_says_no_data_rows(workspace):
    with pytest.raises(UploadRejected, match="no data rows"):
        load_file(workspace, "h.csv", csv_bytes("Name,Amount"))
    assert workspace.datasets == {}


def test_header_only_excel_sheet_names_the_sheet_and_keeps_nothing(workspace):
    data = excel_bytes({"Empty": [["A", "B"]], "Full": [["A"], [1]]})
    with pytest.raises(UploadRejected, match="Sheet “Empty”.*no data rows"):
        load_file(workspace, "h.xlsx", data)
    assert workspace.datasets == {}


# ---------- 6. ragged rows ----------


def test_short_and_long_rows_do_not_crash(workspace):
    try:
        [dataset] = load_file(workspace, "r.csv", csv_bytes("a,b,c", "1,2,3", "1,2", "1,2,3,4"))
    except UploadRejected as problem:
        # a plain refusal is fine; a crash is not
        assert str(problem)
        assert workspace.datasets == {}
        return
    assert names(dataset) == ["a", "b", "c"]
    assert dataset.row_count == 3


# ---------- 7. odd numbers (today: guessed, not asked) ----------


def test_indian_grouping_is_a_number(workspace):
    [dataset] = load_file(workspace, "n.csv", csv_bytes("Amt", '"1,00,000"', '"2,50,000"'))
    assert kinds(dataset)["Amt"] == "integer"
    assert [row[0] for row in all_rows(workspace, dataset)] == [100000, 250000]


@pytest.mark.parametrize("junk", ["-", "NA", "n/a"])
def test_placeholder_in_a_number_column_does_not_crash(workspace, junk):
    data = csv_bytes("Amt", "10", "20", junk, "30", "40", "50", "60", "70", "80", "90")
    [dataset] = load_file(workspace, "p.csv", data)
    assert dataset.row_count == 10
    assert kinds(dataset)["Amt"] in {"integer", "number", "text"}


def test_currency_symbol_and_brackets_do_not_crash(workspace):
    data = csv_bytes("Amt", '"₹1,200"', "(500)", "300", "400", "500", "600", "700", "800", "900")
    [dataset] = load_file(workspace, "c.csv", data)
    assert dataset.row_count == 9


# ---------- 8. same file twice ----------


def test_same_file_twice_gets_two_names(workspace):
    data = csv_bytes("A", "1")
    first = load_file(workspace, "sales.csv", data)[0]
    second = load_file(workspace, "sales.csv", data)[0]
    assert first.name != second.name
    assert len(workspace.datasets) == 2
    assert all_rows(workspace, first) == all_rows(workspace, second)


# ---------- extra: very long cell ----------


def test_very_long_text_cell_is_kept_whole(workspace):
    long_text = "x" * 10_000
    [dataset] = load_file(workspace, "l.csv", csv_bytes("Note", long_text))
    assert all_rows(workspace, dataset) == [(long_text,)]

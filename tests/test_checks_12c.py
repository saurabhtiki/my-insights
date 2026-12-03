"""Phase 12c: New value, Quiet then active, Opposite entry, Same value in two columns, Shared
value and Similar names, plus "outside working hours" in the Date check."""

import html

import pytest

from my_insights import checks, rules
from my_insights.checks import CheckProblem
from my_insights.models import Rule
from my_insights.workspace import SESSION_KEY, store
from tests.test_checks import BUILD, HTMX, PAYMENTS, flagged, form_for, save, upload

pytestmark = pytest.mark.django_db

LEDGER = (
    "Date,Vendor,Amount",
    "2026-01-05,Acme,1000",
    "2026-01-20,Beta,500",
    "2026-03-10,Gamma,200000",
    "2026-03-15,Gamma,500",
    "2026-05-01,Gamma,300",
    "2026-08-10,Acme,90000",
    "2026-08-12,Beta,100",
    "2026-01-06,ACME,50",
)
MOVES = (
    "Date,Party,Amount,Type",
    "2026-03-01,Acme,5000,Dr",
    "2026-03-03,Acme,-5000,Cr",
    "2026-03-20,Acme,-5000,Cr",
    "2026-03-01,Beta,700,Dr",
    "2026-03-01,Beta,700,Cr",
)
ENTRIES = (
    "Entry,Maker,Approver,Bill state,Ship state",
    "E1,Ravi,ravi ,MH,MH",
    "E2,Ravi,Sita,MH,GJ",
    "E3,,Sita,MH,",
)
VENDORS = (
    "Vendor,Bank account",
    "Acme,111",
    "Beta,111",
    "Acme,222",
    "Gamma,333",
    "acme ,222",
    "ACME,111",
)
EMPLOYEES = ("Name,Account", "Ram Kumar,333", "Sita Devi,444")
NAMES = (
    "Name",
    "Sharma Traders",
    "Sharma Tradres",
    "Sharma Traders Pvt Ltd",
    "ABC",
    "Sita Devi",
)
AMOUNTS = ("Amount,Approved", "100,100.0", "200,250.5")
LOGINS = ("When,User", "2026-03-02 10:15,A", "2026-03-02 22:30,B", "2026-03-03 07:00,C")


@pytest.fixture
def loaded(client):
    for name, lines in (
        ("Payments.csv", PAYMENTS),
        ("Ledger.csv", LEDGER),
        ("Moves.csv", MOVES),
        ("Entries.csv", ENTRIES),
        ("Vendors.csv", VENDORS),
        ("Employees.csv", EMPLOYEES),
        ("Names.csv", NAMES),
        ("Logins.csv", LOGINS),
        ("Amounts.csv", AMOUNTS),
    ):
        upload(client, name, lines)
    return store.get(client.session.get(SESSION_KEY))


def test_new_value(loaded):
    found = flagged(loaded, "new_value", "Ledger", value="Vendor", date="Date", days="30")
    assert set(found) == {"3", "4"}  # Acme (also as ACME) and Beta were there in the first month
    assert "Gamma: new, first seen 10 Mar 2026, this row on day 6" in found["4"]
    found = flagged(
        loaded,
        "new_value",
        "Ledger",
        value="Vendor",
        date="Date",
        days="30",
        amount="Amount",
        at_least="1,00,000",
    )
    assert set(found) == {"3"} and "2,00,000" not in found["3"] and "200,000" in found["3"]
    found = flagged(
        loaded, "new_value", "Ledger", value="Vendor", date="Date", days="30", since="2026-01-01"
    )
    assert set(found) == {"1", "2", "3", "4", "8"}
    with pytest.raises(CheckProblem, match="Amount at stake"):
        checks.build(
            "new_value",
            form_for("new_value", "Ledger", value="Vendor", date="Date", at_least="5"),
            loaded,
        )


def test_quiet_then_active(loaded):
    found = flagged(loaded, "quiet", "Ledger", value="Vendor", date="Date", months="6")
    assert set(found) == {"6", "7"}
    assert found["6"] == "Acme: nothing for 7 months (last on 06 Jan 2026), then 10 Aug 2026"
    found = flagged(
        loaded, "quiet", "Ledger", value="Vendor", date="Date", amount="Amount", at_least="1000"
    )
    assert set(found) == {"6"} and found["6"].endswith("10 Aug 2026, 90,000")
    assert not flagged(loaded, "quiet", "Ledger", value="Vendor", date="Date", months="8")
    with pytest.raises(CheckProblem, match="whole number"):
        checks.build(
            "quiet", form_for("quiet", "Ledger", value="Vendor", date="Date", months="1.5"), loaded
        )


def test_opposite_entry(loaded):
    found = flagged(loaded, "opposite", "Moves", match=["Party"], value="Amount", date="Date")
    assert set(found) == {"1", "2"}
    assert found["1"] == "Opposite of row 2 (2 days later)"
    assert found["2"] == "Opposite of row 1 (2 days earlier)"
    found = flagged(loaded, "opposite", "Moves", match=["Party"], value="Amount")
    assert set(found) == {"1", "2", "3"} and found["1"] == "Opposite of row 2, 3"
    found = flagged(
        loaded, "opposite", "Moves", match=["Party"], value="Amount", how="type", type="Type"
    )
    assert set(found) == {"4", "5"}
    with pytest.raises(CheckProblem, match="Type column"):
        checks.build(
            "opposite",
            form_for("opposite", "Moves", match=["Party"], value="Amount", how="type"),
            loaded,
        )


def test_same_value_in_two_columns(loaded):
    found = flagged(loaded, "two_columns", "Entries", column_a="Maker", column_b="Approver")
    assert set(found) == {"1"} and "Maker and Approver are both Ravi" in found["1"]
    assert not flagged(
        loaded, "two_columns", "Entries", column_a="Maker", column_b="Approver", loose=False
    )
    found = flagged(
        loaded,
        "two_columns",
        "Entries",
        column_a="Bill state",
        column_b="Ship state",
        test="different",
    )
    assert set(found) == {"2"} and "Bill state MH ≠ Ship state GJ" in found["2"]
    with pytest.raises(CheckProblem, match="different column"):
        checks.build(
            "two_columns",
            form_for("two_columns", "Entries", column_a="Maker", column_b="Maker"),
            loaded,
        )


def test_shared_value_here_and_in_other_data(loaded):
    found = flagged(loaded, "shared", "Vendors", shared="Bank account", owner="Vendor")
    assert set(found) == {"111"}  # 222 is Acme twice ("acme " counts as Acme)
    assert found["111"] == "111 is used by 2 Vendor values: ACME, Beta"  # Acme and ACME are one
    found = flagged(
        loaded,
        "shared",
        "Vendors",
        shared="Bank account",
        owner="Vendor",
        other="Employees",
        other_shared="Account",
        other_owner="Name",
    )
    assert found == {"333": "333: Gamma (Vendors) ↔ Ram Kumar (Employees)"}
    with pytest.raises(CheckProblem, match="Its value column"):
        checks.build(
            "shared",
            form_for("shared", "Vendors", shared="Bank account", owner="Vendor", other="Employees"),
            loaded,
        )
    for_query = checks.build(
        "shared",
        form_for(
            "shared",
            "Vendors",
            shared="Bank account",
            owner="Vendor",
            other="Employees",
            other_shared="Account",
            other_owner="Name",
        ),
        loaded,
        for_query=True,
    )
    assert '_row_key FROM "Employees"' in for_query.sql


def test_similar_names(loaded):
    found = flagged(loaded, "fuzzy", "Names", name="Name")
    assert found == {
        "Sharma Traders ↔ Sharma Tradres": "Sharma Traders ↔ Sharma Tradres: 86% alike"
    }
    found = flagged(loaded, "fuzzy", "Names", name="Name", ignore="Pvt. Ltd")
    assert len(found) == 3
    assert "100% alike" in found["Sharma Traders ↔ Sharma Traders Pvt Ltd"]
    found = flagged(loaded, "fuzzy", "Names", name="Name", other="Employees", other_name="Name")
    assert set(found) == {"Sita Devi ↔ Sita Devi"}  # the very same name across datasets counts
    with pytest.raises(CheckProblem, match="100 or less"):
        checks.build("fuzzy", form_for("fuzzy", "Names", name="Name", similarity="120"), loaded)


def test_similar_names_ask_for_a_filter_when_there_are_too_many(loaded, monkeypatch):
    monkeypatch.setattr(checks, "MAX_FUZZY_NAMES", 3)
    built = checks.build("fuzzy", form_for("fuzzy", "Names", name="Name"), loaded)
    draft = rules.RuleDraft("t", built.datasets, sql=built.sql, settings=built.settings)
    draft.columns = built.columns
    assert "Add a test under" in rules.preview(loaded, draft).problem


def test_outside_working_hours(loaded):
    found = flagged(
        loaded, "date", "Logins", date="When", test="time", time_from="09:00", time_to="21:00"
    )
    assert (
        set(found) == {"2", "3"}
        and "When 02 Mar 2026 22:30 is outside 09:00 to 21:00" in found["2"]
    )
    found = flagged(loaded, "date", "Logins", date="When", test="time", time_from="21", time_to="6")
    assert set(found) == {"1", "3"}  # a night shift: 21:00 to 06:00
    with pytest.raises(CheckProblem, match="dates only"):
        checks.build(
            "date",
            form_for("date", "Ledger", date="Date", test="time", time_from="9", time_to="21"),
            loaded,
        )
    with pytest.raises(CheckProblem, match="type a time"):
        checks.build(
            "date",
            form_for("date", "Logins", date="When", test="time", time_from="soon", time_to="21"),
            loaded,
        )


def test_a_new_check_builds_saves_and_reopens_from_the_page(client, loaded):
    data = {
        "kind": "opposite",
        "page": "check",
        "dataset": "Moves",
        "match": ["Party"],
        "value": "Amount",
        "how": "sign",
        "within_amount": "0",
        "date": "Date",
        "days": "7",
    }
    page = html.unescape(client.post(BUILD, data, headers=HTMX).content.decode())
    assert "Opposite of row 2 (2 days later)" in page
    save(client, page, name="Reversals")
    rule = Rule.objects.get(name="Reversals")
    assert rule.check_kind == "opposite" and rule.check_form["match"] == ["Party"]


def test_two_number_columns_compare_as_numbers(loaded):
    found = flagged(
        loaded, "two_columns", "Amounts", column_a="Amount", column_b="Approved", test="different"
    )
    assert set(found) == {"2"}  # 100 and 100.0 are the same


def test_times_can_be_typed_loosely_but_not_with_a_zone(loaded):
    found = flagged(
        loaded, "date", "Logins", date="When", test="time", time_from="9:30", time_to="21.00"
    )
    assert set(found) == {"2", "3"} and "outside 09:30 to 21:00" in found["2"]
    with pytest.raises(CheckProblem, match="type a time"):
        checks.build(
            "date",
            form_for(
                "date", "Logins", date="When", test="time", time_from="9", time_to="21:00+05:30"
            ),
            loaded,
        )


def test_preview_keeps_numbers_and_dates_so_they_sort_right():
    from datetime import date

    kinds, rows = rules._typed_rows(
        [("A", 98513, date(2026, 3, 1), True, "x"), ("B", 731101.861, None, False, 5)], 5
    )
    assert kinds == ["text", "number", "date", "boolean", "text"]  # "x" and 5 mixed: text
    assert rows[1] == ["B", 731101.861, None, False, "5"]


def test_long_names_are_cut_before_comparing(loaded):
    built = checks.build("fuzzy", form_for("fuzzy", "Names", name="Name"), loaded)
    assert f"{checks.MAX_FUZZY_LETTERS})" in built.sql and "first 60 letters" in built.explanation

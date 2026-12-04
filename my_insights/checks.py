"""Ready-made checks (phase 12): a small form writes a rule's SQL, with no AI and no SQL typing.

Each check kind has a title, examples and form fields. `build(kind, form, workspace)` turns the
filled-in form into the same thing the AI gives (SQL with $settings, the columns it needs, a plain
explanation and a suggested name), so preview, save, runs, flags and playbooks work as for any rule.

The checks are general purpose: they work on any dataset and column. Audit words ("vendor",
"cash") only appear in the examples. The form is kept with the rule (Rule.check_form) so the rule
opens as its form again; numbers become $settings, column names are always quoted.

Every SQL reads the main dataset through a `base` block that applies the "Only rows where" filter:

    WITH base AS (SELECT * FROM "Sales" WHERE <filter>)
    SELECT row_id, group_value, amount, message, details FROM … base …
"""

import csv
import itertools
import json
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date, time

import duckdb

from . import querying
from .formula import Fields, FormulaError, compile_formula
from .querying import FILTER_OPS, FieldInfo, QueryPlan, kind_class
from .sql_check import PARAMETER, quote
from .workspace import ColumnProfile, FilterItem

logger = logging.getLogger(__name__)

MAX_FILTERS = 10
MAX_PAIRS = 3
MAX_LISTED_GAP = 50  # a gap of up to this many numbers flags each number; a bigger one, the range
SAME_AS_SHOWN = 5  # other rows named in a duplicate's message
COLUMN_MARK = "\x00column\x00"  # stands for the column in a filter's SQL until it is quoted
MAIN_MARK = "\x00main\x00"  # stands for the main dataset in a check's SQL until build() ends
MAX_FORMULA_COPIES = 50  # calculated fields a rule keeps its own copy of
FIELD_REF = re.compile(r"\[((?:[^\]]|\]\])+)\]")  # [Field] in a formula; ]] is a ] in a name
RELATIVE_DATE_OPS = {"today", "this_month", "last_month", "this_fy", "last_fy", "last_days"}
FORMATS = {
    "gstin": ("GSTIN", r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$"),
    "pan": ("PAN", r"^[A-Z]{5}[0-9]{4}[A-Z]$"),
    "ifsc": ("IFSC", r"^[A-Z]{4}0[A-Z0-9]{6}$"),
    "email": ("Email", r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
    "mobile": ("Mobile number", r"^(\+91[\-\s]?|0)?[6-9][0-9]{9}$"),
}


class CheckProblem(Exception):
    """The form can't make a check yet. The message is shown to the user as it is."""


@dataclass
class FormField:
    """One box of a check's form."""

    name: str
    label: str
    kind: str  # column | columns | pairs | number | text | choice | tick | other_dataset | formula
    #            | company_list (a list of list_kind) | limit_item (a limit in a Limits list)
    help: str = ""
    columns: str = "any"  # which columns a picker offers: number | date | text | any
    source: str = "main"  # main | other: whose columns a picker offers
    required: bool = False
    default: object = ""
    choices: tuple = ()  # ((value, label), …) for a choice
    placeholder: str = ""
    show_if: tuple = ()  # (other field, (values…)): shown only when that field has one of them
    # (column field, (kinds…)): shown only when the column picked there is of one of these
    # kinds (number | text | date), e.g. Allowed difference only for a number column
    show_kind: tuple = ()
    list_kind: str = ""  # holidays | keywords, for a company_list box


@dataclass
class Check:
    kind: str
    title: str
    summary: str
    examples: str  # general purpose first, then audit words
    fields: list[FormField]
    filter_label: str = "Only rows where"  # Custom filter uses its filter as the test itself
    has_amount: bool = True  # offer the common "Amount" column (the money at stake)
    has_group: bool = True  # offer the common "Belongs to" column (group checks have their own)


@dataclass
class Built:
    """What a filled-in form makes: like the AI's answer for a rule."""

    sql: str
    settings: dict
    columns: dict  # {dataset name: [columns it reads]}
    datasets: list[str]  # names; the first is the main one
    explanation: str
    name: str
    # {calculated field: formula} the rule keeps its own copy of (the fields it uses, and the
    # fields those use), so it runs the same after the session and its fields are gone
    formulas: dict = field(default_factory=dict)


@dataclass
class CalcColumn:
    """A per-row calculated field a check can pick like a column, e.g. Gross = [Basic] + [DA]."""

    name: str
    formula: str
    sql: str  # reads the dataset as "src"
    kind: str  # a column kind: integer | number | date | boolean | text
    columns: set  # the real columns it reads


def calc_columns(dataset, copies: dict | None = None) -> dict[str, CalcColumn]:
    """The dataset's per-row calculated fields, by name. A rule's own copies (kept in its form)
    win over the dataset's fields, and are offered even when the dataset no longer has them.
    Fields that don't work, and per-group fields (SUM…), are left out."""
    real = {column.name.casefold() for column in dataset.columns}
    formulas = {calc.name: calc.formula for calc in dataset.calculated}
    for name, text in (copies or {}).items():
        formulas = {
            key: value for key, value in formulas.items() if key.casefold() != name.casefold()
        }
        formulas[name] = text
    formulas = {name: text for name, text in formulas.items() if name.casefold() not in real}
    fields = Fields({column.name: column.kind for column in dataset.columns}, formulas)
    found = {}
    for name, text in formulas.items():
        try:
            compiled = compile_formula(text, fields, (name,))
        except FormulaError as error:
            logger.info("Calculated field %r left out of checks: %s", name, error)
            continue
        if compiled.is_total:
            continue
        found[name] = CalcColumn(
            name, text, f"({compiled.sql})", querying._profile_kind(compiled), set(compiled.columns)
        )
    return found


def read_copies(raw) -> dict:
    """A rule's formula copies from the form (JSON text or a dict), kept as plain text."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            logger.info("Formula copies in the form were not JSON: ignored")
            return {}
    if not isinstance(raw, dict):
        return {}
    if len(raw) > MAX_FORMULA_COPIES:  # a saved rule never has more (formula_copies refuses)
        logger.info("Form sent %s formula copies: only %s kept", len(raw), MAX_FORMULA_COPIES)
    return {
        str(name)[:60]: str(text)[:2000]
        for name, text in list(raw.items())[:MAX_FORMULA_COPIES]
        if str(name).strip() and str(text).strip()
    }


# ---------- the checks ----------

DIRECTIONS = (("below", "below"), ("above", "above"), ("either", "below or above"))
GROUP = FormField(
    "group",
    "Belongs to",
    "column",
    "Who or what each flagged row belongs to, e.g. Customer, Vendor or Item. "
    "Shown as the Group of each flag and used by playbooks “per group”.",
)
AMOUNT = FormField(
    "amount",
    "Amount at stake",
    "column",
    "The money each flagged row is about, e.g. Invoice amount. Added up as “amount at risk”.",
    columns="number",
)
PCT = FormField(
    "pct",
    "By more than %",
    "number",
    "Leave empty to ignore. If both this and the amount are filled in, both must be crossed.",
    placeholder="e.g. 15",
)
BY_AMOUNT = FormField(
    "by_amount",
    "By more than (amount)",
    "number",
    "Leave empty to ignore. Stops tiny differences from being flagged.",
    placeholder="e.g. 1,000",
)

CHECKS: dict[str, Check] = {}


def _add(check: Check) -> None:
    CHECKS[check.kind] = check


_add(
    Check(
        "custom",
        "Custom filter",
        "Flags each row that passes your tests.",
        "Stock below zero (Stock < 0); amount above 20,000 paid in cash "
        "(Amount > 20,000 and Mode is one of Cash).",
        [],
        filter_label="Flag rows where",
    )
)
_add(
    Check(
        "calculation",
        "Wrong calculation",
        "Works out what a column should be from a formula and flags rows where it is not. "
        "Amount at stake is the difference, unless you pick a column.",
        "Total amount ≠ Amount + Tax; Gross ≠ Basic + DA; commission not 5% for product X, "
        "10% for Y, 2% for the rest; due date ≠ bill date + 30 days.",
        [
            FormField(
                "check_column",
                "Column to check",
                "column",
                "The value in the file that may be wrong, e.g. Total amount. A number, text or "
                "date column.",
                required=True,
            ),
            FormField(
                "expected",
                "Should equal",
                "formula",
                'Fields go in [brackets], text in "quotes". Worked out on each row.',
                required=True,
            ),
            FormField(
                "allowed",
                "Allowed difference",
                "number",
                "Rows off by this much or less are fine, e.g. 1 for rounding. Empty = must match.",
                default=1,
                placeholder="e.g. 1",
                show_kind=("check_column", ("number",)),
            ),
            FormField(
                "allowed_pct",
                "or %",
                "number",
                "Of the expected value, e.g. 2 → up to 20 off on 1,000. If both are filled in, a "
                "row must be off by more than both.",
                placeholder="e.g. 2",
                show_kind=("check_column", ("number",)),
            ),
            FormField(
                "allowed_days",
                "Allowed difference (days)",
                "number",
                "Dates off by this many days or less are fine. 0 = must be the same day.",
                default=0,
                placeholder="e.g. 0",
                show_kind=("check_column", ("date",)),
            ),
            FormField(
                "blanks",
                "Treat blanks as 0",
                "tick",
                "Ticked: a blank counts as 0, so an empty Total is flagged. Not ticked: rows "
                "with a blank are skipped.",
                default=True,
                show_kind=("check_column", ("number",)),
            ),
            FormField(
                "blanks_text",
                "Treat blanks as empty",
                "tick",
                "Ticked: a blank counts as empty text, so an empty City is flagged. Not ticked: "
                "rows with a blank are skipped.",
                default=True,
                show_kind=("check_column", ("text",)),
            ),
            FormField(
                "save_field",
                "Also save as a calculated field",
                "tick",
                "Saved to the dataset when you save the rule, so queries can use it too.",
                default=False,
            ),
            FormField(
                "save_name",
                "Field name",
                "text",
                "What the calculated field is called, e.g. Expected total.",
                placeholder="e.g. Expected total",
                show_if=("save_field", (True,)),
            ),
        ],
    )
)
_add(
    Check(
        "row",
        "Wrong format",
        "Flags each row whose value is not in the right format.",
        "GSTIN or PAN not valid; email or mobile number that looks wrong; a code that does not "
        "match your own pattern.",
        [
            FormField(
                "format_column",
                "Check the format of",
                "column",
                "A column whose values must look right, e.g. GSTIN.",
                required=True,
            ),
            FormField(
                "format",
                "Format",
                "choice",
                "Rows whose value does not match this format are flagged.",
                required=True,
                default="gstin",
                choices=tuple((key, label) for key, (label, _) in FORMATS.items())
                + (("custom", "My own pattern"),),
            ),
            FormField(
                "pattern",
                "Pattern",
                "text",
                "A regular expression the whole value must match, e.g. ^[A-Z]{3}[0-9]{4}$",
                placeholder="^[A-Z]{3}[0-9]{4}$",
                show_if=("format", ("custom",)),
            ),
            FormField(
                "blank_ok",
                "Blank values are fine",
                "tick",
                "Untick to flag blank values too.",
                default=True,
                show_if=("format", tuple(FORMATS) + ("custom",)),
            ),
        ],
    )
)
_add(
    Check(
        "compare",
        "Compare with the usual value",
        "Compares each row's value with what it usually is: its own history per group, "
        "or a value in other data.",
        "Price more than 15% below the item's 3-month average; rate above the last rate; "
        "price different from the price list.",
        [
            FormField(
                "value",
                "Value to check",
                "column",
                "The number on each row, e.g. Price.",
                columns="number",
                required=True,
            ),
            FormField(
                "mode",
                "Compare with",
                "choice",
                "History: earlier rows of the same group. Other data: a value looked up in "
                "another dataset (e.g. a price list).",
                choices=(("history", "its own history"), ("other", "a value in other data")),
                default="history",
            ),
            FormField(
                "stat",
                "Usual value",
                "choice",
                "What the earlier rows are boiled down to.",
                choices=(
                    ("avg", "average"),
                    ("median", "median"),
                    ("min", "lowest"),
                    ("max", "highest"),
                    ("mode", "most common value"),
                    ("last", "last value"),
                ),
                default="avg",
                show_if=("mode", ("history",)),
            ),
            FormField(
                "per",
                "Per",
                "column",
                "Compare within each value of this column, e.g. Item. Leave empty for all rows.",
                show_if=("mode", ("history",)),
            ),
            FormField(
                "date",
                "Date",
                "column",
                "Which rows came earlier.",
                columns="date",
                required=True,
                show_if=("mode", ("history",)),
            ),
            FormField(
                "months",
                "Over the last … months",
                "number",
                "Rows from this many months before each row's date (not the last value).",
                default=3,
                show_if=("mode", ("history",)),
            ),
            FormField(
                "other",
                "Other data",
                "other_dataset",
                "The dataset with the value to compare with, e.g. Price list.",
                required=True,
                show_if=("mode", ("other",)),
            ),
            FormField(
                "match",
                "Match rows on",
                "pairs",
                "This column of the main data = that column of the other data, e.g. Item = Item code.",
                show_if=("mode", ("other",)),
            ),
            FormField(
                "other_value",
                "Its value",
                "column",
                "The number to compare with, e.g. List price. If a match has several rows, their "
                "average is used.",
                columns="number",
                source="other",
                required=True,
                show_if=("mode", ("other",)),
            ),
            FormField(
                "direction",
                "Flag when it is",
                "choice",
                "",
                choices=DIRECTIONS,
                default="below",
            ),
            PCT,
            BY_AMOUNT,
        ],
    )
)
_add(
    Check(
        "duplicate",
        "Duplicate",
        "Finds rows that repeat on the columns you pick, optionally with nearly the same "
        "amount or date.",
        "Same bill number entered twice; same party + amount + date (a possible double payment).",
        [
            FormField(
                "same",
                "Rows are the same when these match",
                "columns",
                "e.g. Party + Bill no. Blank values never count as a match.",
                required=True,
            ),
            FormField(
                "near_amount",
                "And this amount is close",
                "column",
                "Optional, e.g. Amount.",
                columns="number",
            ),
            FormField(
                "within_amount",
                "Within (amount)",
                "number",
                "e.g. 100: amounts 5,000 and 5,080 count as the same.",
                default=0,
            ),
            FormField(
                "near_date",
                "And this date is close",
                "column",
                "Optional, e.g. Bill date.",
                columns="date",
            ),
            FormField(
                "within_days",
                "Within (days)",
                "number",
                "e.g. 7: dates up to a week apart count as the same.",
                default=0,
            ),
        ],
    )
)
_add(
    Check(
        "gap",
        "Sequence gap",
        "Finds numbers missing from a series. Each missing number is flagged (a very big gap "
        "is flagged once).",
        "Invoices INV-110 to INV-115 missing; skipped cheque or voucher numbers.",
        [
            FormField(
                "number",
                "Number column",
                "column",
                "e.g. Invoice no. Text like INV-0112 works: the number at its end is used.",
                required=True,
            ),
            FormField(
                "prefix",
                "Only numbers starting with",
                "text",
                "Optional, e.g. INV-. Each different prefix is its own series anyway.",
                placeholder="INV-",
            ),
        ],
        has_amount=False,
    )
)
_add(
    Check(
        "missing_match",
        "Missing match in other data",
        "Finds rows with no matching row in another dataset (or in either direction).",
        "Sale with no dispatch entry; payment to a party not in the vendor list; "
        "goods received with no bill.",
        [
            FormField(
                "other",
                "Other data",
                "other_dataset",
                "The dataset to look in, e.g. Dispatches.",
                required=True,
            ),
            FormField(
                "match",
                "Match rows on",
                "pairs",
                "This column = that column, e.g. Invoice no = Invoice no.",
                required=True,
            ),
            FormField(
                "both_ways",
                "Both ways",
                "tick",
                "Also flag rows of the other data with no match here.",
                default=False,
            ),
            FormField(
                "loose",
                "Ignore case and spaces",
                "tick",
                "“ABC 1” matches “abc1”.",
                default=True,
            ),
        ],
    )
)
_add(
    Check(
        "limit",
        "Limit",
        "Flags amounts just below (or above) a limit, and amounts split up to stay under it.",
        "Cash payments of 19,800 when the limit is 20,000; three payments of 15,000 to one "
        "party on one day.",
        [
            FormField(
                "value",
                "Amount",
                "column",
                "The amount to test, e.g. Payment amount.",
                columns="number",
                required=True,
            ),
            FormField(
                "limit_from",
                "Company limit",
                "limit_item",
                "Pick a limit from Company lists, e.g. Cash limit. The rule reads its amount "
                "on every run, so a change there reaches this rule too.",
            ),
            FormField(
                "limit",
                "Or type the limit",
                "number",
                "e.g. 20,000. Used when no company limit is picked.",
            ),
            FormField(
                "test",
                "Flag amounts",
                "choice",
                "",
                choices=(("below", "just below the limit"), ("above", "above the limit")),
                default="below",
            ),
            FormField(
                "within_pct",
                "Within %",
                "number",
                "How close counts as “just below”, e.g. 5 = from 19,000 to 20,000. "
                "If both boxes are filled in, an amount must be within both.",
                default=5,
                show_if=("test", ("below",)),
            ),
            FormField(
                "within_amount",
                "Within (amount)",
                "number",
                "e.g. 500 = from 19,500 to 20,000.",
                show_if=("test", ("below",)),
            ),
            FormField(
                "split_by",
                "Splitting: same",
                "column",
                "Optional, e.g. Party: amounts under the limit to the same party that add up "
                "to more than it.",
            ),
            FormField("split_date", "On the date", "column", "e.g. Payment date.", columns="date"),
            FormField(
                "split_period",
                "Within the same",
                "choice",
                "",
                choices=(("day", "day"), ("week", "week"), ("month", "month")),
                default="day",
            ),
        ],
        has_amount=False,
    )
)
_add(
    Check(
        "missing",
        "Missing value",
        "Flags rows where any of the columns you pick is blank.",
        "Sale without GSTIN; payment without cheque or UTR number; entry without approver.",
        [
            FormField(
                "columns",
                "These must not be blank",
                "columns",
                "Pick one or more columns.",
                required=True,
            )
        ],
    )
)
_add(
    Check(
        "date",
        "Date check",
        "Flags odd dates: weekends, the last days of a period, one date before another, "
        "outside a period, or outside working hours.",
        "Entries on Sundays; bills in the last 2 days of the month (cut-off); payment "
        "before the invoice date.",
        [
            FormField(
                "date", "Date", "column", "e.g. Voucher date.", columns="date", required=True
            ),
            FormField(
                "test",
                "Flag when it is",
                "choice",
                "",
                choices=(
                    ("weekend", "on a weekend"),
                    ("holiday", "on a holiday"),
                    ("period_end", "in the last days of a period"),
                    ("before", "before another date"),
                    ("outside", "outside a period"),
                    ("time", "outside working hours"),
                ),
                default="weekend",
            ),
            FormField(
                "time_from",
                "Hours from",
                "text",
                "The first allowed time, e.g. 09:00. The Date column must hold times too.",
                placeholder="09:00",
                show_if=("test", ("time",)),
            ),
            FormField(
                "time_to",
                "Hours to",
                "text",
                "The last allowed time, e.g. 21:00. A range may cross midnight, e.g. 21:00 to "
                "06:00 for a night shift.",
                placeholder="21:00",
                show_if=("test", ("time",)),
            ),
            FormField(
                "weekend",
                "Weekend",
                "choice",
                "",
                choices=(("sun", "Sunday"), ("sat_sun", "Saturday and Sunday")),
                default="sat_sun",
                show_if=("test", ("weekend",)),
            ),
            FormField(
                "holidays",
                "Holidays list",
                "company_list",
                "A Holidays list from Company lists. On a weekend test it is optional: "
                "pick one to flag holidays too.",
                show_if=("test", ("weekend", "holiday")),
                list_kind="holidays",
            ),
            FormField(
                "period",
                "Period",
                "choice",
                "",
                choices=(
                    ("month", "month"),
                    ("quarter", "quarter"),
                    ("fy", "financial year (April to March)"),
                    ("year", "calendar year"),
                ),
                default="month",
                show_if=("test", ("period_end",)),
            ),
            FormField(
                "days",
                "Last … days",
                "number",
                "e.g. 2 = the last 2 days of each period.",
                default=2,
                show_if=("test", ("period_end",)),
            ),
            FormField(
                "other_date",
                "Other date",
                "column",
                "Flag when Date is before this one, e.g. Invoice date.",
                columns="date",
                show_if=("test", ("before",)),
            ),
            FormField(
                "start",
                "From",
                "text",
                "The first allowed date, e.g. 2026-04-01.",
                placeholder="2026-04-01",
                show_if=("test", ("outside",)),
            ),
            FormField(
                "end",
                "To",
                "text",
                "The last allowed date, e.g. 2027-03-31.",
                placeholder="2027-03-31",
                show_if=("test", ("outside",)),
            ),
        ],
    )
)


MEASURES = (
    ("sum", "total of a column"),
    ("count", "number of rows"),
    ("avg", "average of a column"),
    ("ratio", "A ÷ B (totals)"),
    ("margin", "margin % = (A − B) ÷ A"),
)
SENSITIVITY = {"low": 4, "medium": 3, "high": 2.5}  # how many typical spreads from the median
MIN_OUTLIER_ROWS = 5  # a smaller group has no reliable "normal range"
MAX_RUNS = 12  # "falling N periods in a row": up to this many
MAX_TREND_MONTHS = 240  # a Trend's dates may span up to 20 years
NOT_FOR_RUNS = ("previous", "last_year", "budget")

_add(
    Check(
        "round",
        "Round amount",
        "Flags amounts that are an exact multiple of a round figure, e.g. 10,000.",
        "Payments of exactly 50,000 or 1,00,000; round-figure journal entries.",
        [
            FormField(
                "value",
                "Amount",
                "column",
                "The amount to test, e.g. Payment amount. It is also the amount at stake.",
                columns="number",
                required=True,
            ),
            FormField(
                "multiple",
                "A multiple of",
                "number",
                "e.g. 1,000 or 10,000.",
                required=True,
                default=1000,
            ),
            FormField(
                "at_least",
                "Only amounts of at least",
                "number",
                "Optional, e.g. 10,000: ignores small round amounts.",
                placeholder="e.g. 10,000",
            ),
        ],
        has_amount=False,
    )
)
_add(
    Check(
        "ratio",
        "Ratio",
        "Divides one column by another, on each row or on totals per group, and flags ratios "
        "outside the range you set.",
        "Discount ÷ sale above 10%; freight ÷ purchase above 5% per vendor; tax ÷ amount "
        "not near 18%.",
        [
            FormField(
                "top", "Column A", "column", "e.g. Discount.", columns="number", required=True
            ),
            FormField(
                "bottom",
                "Divided by column B",
                "column",
                "e.g. Sale amount. Rows (or groups) where B is 0 or blank are skipped.",
                columns="number",
                required=True,
            ),
            FormField(
                "per",
                "Totals per",
                "column",
                "Optional, e.g. Vendor: adds up A and B per vendor first, and each vendor is "
                "one flag (its group; Belongs to is then not used). Empty: each row on its own.",
            ),
            FormField(
                "as_pct",
                "Show as %",
                "tick",
                "Ticked: 0.12 is shown and typed as 12%.",
                default=True,
            ),
            FormField(
                "test",
                "Flag when the ratio is",
                "choice",
                "",
                choices=(("above", "above"), ("below", "below"), ("outside", "outside a range")),
                default="above",
            ),
            FormField(
                "low",
                "Below",
                "number",
                "The lowest ratio that is fine, e.g. 5.",
                show_if=("test", ("below", "outside")),
            ),
            FormField(
                "high",
                "Above",
                "number",
                "The highest ratio that is fine, e.g. 10.",
                show_if=("test", ("above", "outside")),
            ),
        ],
    )
)
_add(
    Check(
        "ageing",
        "Ageing",
        "Flags rows whose date is more than N days before an as-on date.",
        "Bills unpaid for more than 90 days; advances older than 180 days; stock not "
        "moved for a year.",
        [
            FormField("date", "Date", "column", "e.g. Bill date.", columns="date", required=True),
            FormField(
                "days",
                "Older than (days)",
                "number",
                "e.g. 90.",
                required=True,
                default=90,
            ),
            FormField(
                "as_on",
                "As on",
                "text",
                "Empty = the latest date in that column. Or type a date, e.g. 2027-03-31. "
                "To skip settled rows, add a test below, e.g. Paid date is blank.",
                placeholder="latest date",
            ),
        ],
    )
)
_add(
    Check(
        "keyword",
        "Keyword",
        "Flags rows whose text contains any of your words (upper or lower case does not matter).",
        "Narration with “write off”, “adjustment” or “suspense”; item names with “sample”.",
        [
            FormField(
                "columns",
                "Look in",
                "columns",
                "One or more text columns, e.g. Narration.",
                columns="text",
                required=True,
            ),
            FormField(
                "words_list",
                "Keywords list",
                "company_list",
                "A Keywords list from Company lists (optional if you type words).",
                list_kind="keywords",
            ),
            FormField(
                "words",
                "Also these words",
                "text",
                "Separated by commas, e.g. write off, adjustment.",
                placeholder="write off, adjustment",
            ),
            FormField(
                "part",
                "Part of a word counts too",
                "tick",
                "Not ticked: whole words only (“cash” does not match “cashew”).",
                default=False,
            ),
        ],
    )
)
_add(
    Check(
        "top",
        "Top N / share",
        "Adds up a measure per group and flags the biggest groups, or any group above a "
        "share of the total.",
        "One vendor above 50% of purchases; the top 10 customers making 80% of sales.",
        [
            FormField(
                "by",
                "Group by",
                "column",
                "e.g. Vendor. Each value is one group (and one flag).",
                required=True,
            ),
            FormField(
                "measure",
                "Measure",
                "choice",
                "",
                choices=MEASURES[:2],
                default="sum",
            ),
            FormField(
                "measure_a",
                "Of",
                "column",
                "e.g. Amount.",
                columns="number",
                required=True,
                show_if=("measure", ("sum",)),
            ),
            FormField(
                "mode",
                "Flag",
                "choice",
                "",
                choices=(("share", "any group above a share"), ("top", "the top N groups")),
                default="share",
            ),
            FormField(
                "share",
                "Share above %",
                "number",
                "e.g. 50.",
                required=True,
                default=50,
                show_if=("mode", ("share",)),
            ),
            FormField(
                "n",
                "N",
                "number",
                "e.g. 10.",
                required=True,
                default=10,
                show_if=("mode", ("top",)),
            ),
            FormField(
                "together",
                "Only if together above %",
                "number",
                "Optional, e.g. 80: flag them only when the top N together pass this share.",
                show_if=("mode", ("top",)),
            ),
        ],
        has_amount=False,
        has_group=False,
    )
)
_add(
    Check(
        "outlier",
        "Outlier",
        "Works out the normal range of a value from the data itself and flags values far "
        "outside it. Groups with fewer than 5 rows are skipped.",
        "A purchase rate far above the item's usual rate; an unusually big expense.",
        [
            FormField(
                "value",
                "Value",
                "column",
                "e.g. Rate.",
                columns="number",
                required=True,
            ),
            FormField(
                "per",
                "Per",
                "column",
                "Optional, e.g. Item: each item gets its own normal range.",
            ),
            FormField(
                "sensitivity",
                "Sensitivity",
                "choice",
                "High flags more rows (smaller differences).",
                choices=(("low", "Low (fewest flags)"), ("medium", "Medium"), ("high", "High")),
                default="medium",
            ),
            FormField(
                "direction",
                "Flag values",
                "choice",
                "",
                choices=(("either", "below or above"), ("above", "above"), ("below", "below")),
                default="either",
            ),
        ],
    )
)
_add(
    Check(
        "trend",
        "Trend",
        "Adds up a measure per group and period (month, quarter, year) and compares each "
        "period with the one before, the same period last year, or a budget.",
        "Sales down more than 20% vs last month; expense 15% over budget; margin falling "
        "3 months in a row.",
        [
            FormField("by", "Group by", "column", "Optional, e.g. Item. Empty: all rows together."),
            FormField(
                "date", "Date", "column", "e.g. Invoice date.", columns="date", required=True
            ),
            FormField(
                "period",
                "Period",
                "choice",
                "",
                choices=(
                    ("month", "month"),
                    ("quarter", "quarter"),
                    ("fy", "financial year (April to March)"),
                    ("year", "calendar year"),
                ),
                default="month",
            ),
            FormField(
                "measure",
                "Measure",
                "choice",
                "A period with no rows counts as 0 for a total or a count.",
                choices=MEASURES,
                default="sum",
            ),
            FormField(
                "measure_a",
                "Column A",
                "column",
                "e.g. Sales amount.",
                columns="number",
                required=True,
                show_if=("measure", ("sum", "avg", "ratio", "margin")),
            ),
            FormField(
                "measure_b",
                "Column B",
                "column",
                "e.g. Cost.",
                columns="number",
                required=True,
                show_if=("measure", ("ratio", "margin")),
            ),
            FormField(
                "compare",
                "Compare with",
                "choice",
                "",
                choices=(
                    ("previous", "the period before"),
                    ("last_year", "the same period last year"),
                    ("budget", "a budget in other data"),
                    ("runs", "itself: falling or rising N periods in a row"),
                ),
                default="previous",
            ),
            FormField(
                "other",
                "Budget data",
                "other_dataset",
                "An uploaded budget, e.g. Budget: a group column, a date in the period, an amount.",
                required=True,
                show_if=("compare", ("budget",)),
            ),
            FormField(
                "budget_group",
                "Its group column",
                "column",
                "e.g. Item. Needed when Group by is picked.",
                source="other",
                show_if=("compare", ("budget",)),
            ),
            FormField(
                "budget_date",
                "Its date column",
                "column",
                "Any date in the period, e.g. 2026-08-01 for August.",
                columns="date",
                source="other",
                required=True,
                show_if=("compare", ("budget",)),
            ),
            FormField(
                "budget_value",
                "Its amount column",
                "column",
                "e.g. Budget.",
                columns="number",
                source="other",
                required=True,
                show_if=("compare", ("budget",)),
            ),
            FormField(
                "runs",
                "Periods in a row",
                "number",
                f"e.g. 3 (2 to {MAX_RUNS}).",
                default=3,
                show_if=("compare", ("runs",)),
            ),
            FormField(
                "way",
                "Flag when it is",
                "choice",
                "",
                choices=(("falling", "falling"), ("rising", "rising")),
                default="falling",
                show_if=("compare", ("runs",)),
            ),
            FormField(
                "direction",
                "Flag when it is",
                "choice",
                "",
                choices=DIRECTIONS,
                default="below",
                show_if=("compare", NOT_FOR_RUNS),
            ),
            replace(PCT, show_if=("compare", NOT_FOR_RUNS)),
            replace(BY_AMOUNT, show_if=("compare", NOT_FOR_RUNS)),
        ],
        has_amount=False,
        has_group=False,
    )
)


# ---------- 12c: values over time, pairs of rows, two columns, shared and similar values ----------

MAX_FUZZY_NAMES = 5000  # more different names than this: pairs get too many, so ask for a filter
MIN_FUZZY_LETTERS = 4  # shorter cleaned names match too easily
MAX_FUZZY_LETTERS = 60  # longer names are cut to this before comparing
SHARED_SHOWN = 5  # owners named in a shared value's message

AT_LEAST = FormField(
    "at_least",
    "Amount at least",
    "number",
    "Optional: only rows whose Amount at stake is at least this, e.g. 1,00,000. "
    "Leave empty to flag every such row.",
    placeholder="e.g. 100000",
)
LOOSE = FormField(
    "loose", "Ignore case and spaces", "tick", "“ABC 1” counts as “abc1”.", default=True
)

_add(
    Check(
        "new_value",
        "New value",
        "Flags rows in the first days of a value that was not seen before, e.g. a big amount "
        "for something new.",
        "A new item sold in bulk; a new account used at once; a new vendor paid 5 L in its "
        "first week.",
        [
            FormField(
                "value",
                "Value",
                "column",
                "What is new, e.g. Vendor, Item or Account.",
                required=True,
            ),
            FormField(
                "date", "Date", "column", "e.g. Voucher date.", columns="date", required=True
            ),
            FormField(
                "days",
                "Its first … days",
                "number",
                "e.g. 30: rows in the first 30 days after the value was first seen.",
                default=30,
            ),
            FormField(
                "since",
                "Only values first seen on or after",
                "text",
                "Optional date, e.g. 2026-04-01. Empty: values seen in the data's first month "
                "don't count as new (they were there when the data starts).",
                placeholder="2026-04-01",
            ),
            AT_LEAST,
        ],
    )
)
_add(
    Check(
        "quiet",
        "Quiet then active",
        "Flags the first row after a value had no rows for some months.",
        "An item sold again after a year; a dormant vendor or customer suddenly active.",
        [
            FormField(
                "value",
                "Value",
                "column",
                "Whose rows to follow, e.g. Vendor, Customer or Account.",
                required=True,
            ),
            FormField(
                "date", "Date", "column", "e.g. Voucher date.", columns="date", required=True
            ),
            FormField(
                "months",
                "Quiet for … months",
                "number",
                "e.g. 6: no rows for at least 6 months before this row.",
                default=6,
            ),
            AT_LEAST,
        ],
    )
)
_add(
    Check(
        "opposite",
        "Opposite entry",
        "Flags pairs of rows that cancel each other out, within a few days.",
        "A sale and its return; money in and out on the same day; an entry and its reversal "
        "or credit note.",
        [
            FormField(
                "match",
                "Same in both rows",
                "columns",
                "e.g. Party. Blank values never count as the same.",
                required=True,
            ),
            FormField(
                "value",
                "Amount",
                "column",
                "e.g. Amount.",
                columns="number",
                required=True,
            ),
            FormField(
                "how",
                "Opposite means",
                "choice",
                "Minus: 5,000 and −5,000. Type column: same amount, different type "
                "(e.g. Dr and Cr, Receipt and Payment).",
                choices=(("sign", "the amounts cancel out"), ("type", "a type column differs")),
                default="sign",
            ),
            FormField(
                "type",
                "Type column",
                "column",
                "e.g. Dr/Cr. The two rows must have different values in it.",
                required=True,
                show_if=("how", ("type",)),
            ),
            FormField(
                "within_amount",
                "Amounts within (±)",
                "number",
                "e.g. 10: 5,000 and −4,995 still count. 0 = exactly.",
                default=0,
            ),
            FormField(
                "date",
                "Date",
                "column",
                "Optional, e.g. Voucher date. Empty: any dates.",
                columns="date",
            ),
            FormField(
                "days",
                "Within … days",
                "number",
                "e.g. 7. 0 = the same day.",
                default=7,
            ),
        ],
        has_amount=False,
    )
)
_add(
    Check(
        "two_columns",
        "Same value in two columns",
        "Flags rows where two columns hold the same value (or different values).",
        "Maker = approver; billing state ≠ shipping state; payee = the employee who entered it.",
        [
            FormField("column_a", "Column", "column", "e.g. Entered by.", required=True),
            FormField("column_b", "And column", "column", "e.g. Approved by.", required=True),
            FormField(
                "test",
                "Flag when they are",
                "choice",
                "Rows where either column is blank are skipped.",
                choices=(("same", "the same"), ("different", "different")),
                default="same",
            ),
            LOOSE,
        ],
    )
)
_add(
    Check(
        "shared",
        "Shared value",
        "Flags a value used by two or more different owners, here or in other data.",
        "One phone number for two customers; the same bank account for two vendors, or for a "
        "vendor and an employee.",
        [
            FormField(
                "shared",
                "Value",
                "column",
                "What should not be shared, e.g. Bank account.",
                required=True,
            ),
            FormField(
                "owner",
                "Owner",
                "column",
                "Who it belongs to, e.g. Vendor.",
                required=True,
            ),
            FormField(
                "other",
                "Also look in",
                "other_dataset",
                "Optional, e.g. Employees. Then only values found in both are flagged.",
            ),
            FormField(
                "other_shared",
                "Its value column",
                "column",
                "e.g. Bank account.",
                source="other",
            ),
            FormField(
                "other_owner",
                "Its owner column",
                "column",
                "e.g. Employee name.",
                source="other",
            ),
        ],
        has_amount=False,
        has_group=False,
    )
)
_add(
    Check(
        "fuzzy",
        "Similar names",
        "Flags pairs of names that are nearly the same, here or across two datasets.",
        "“Sharma Traders” and “Sharma Tradres”; a vendor whose name is close to an employee's.",
        [
            FormField("name", "Name", "column", "e.g. Vendor name.", required=True),
            FormField(
                "other",
                "Compare with",
                "other_dataset",
                "Optional, e.g. Employees. Empty: names are compared with each other.",
            ),
            FormField(
                "other_name",
                "Its name column",
                "column",
                "e.g. Employee name.",
                source="other",
            ),
            FormField(
                "similarity",
                "At least … % alike",
                "number",
                "The share of letters that are the same, e.g. 85.",
                default=85,
            ),
            FormField(
                "ignore",
                "Words to ignore",
                "text",
                "Optional, separated by commas, e.g. ltd, pvt, limited. Each word is dropped "
                "wherever it appears.",
                placeholder="ltd, pvt, limited",
            ),
        ],
        has_amount=False,
        has_group=False,
    )
)


@dataclass
class CheckGroup:
    """A heading on the Pick a check page, grouping checks by what the user looks for."""

    key: str
    icon: str
    title: str
    hint: str
    kinds: tuple[str, ...]


CHECK_GROUPS = (
    CheckGroup(
        "row",
        "🔍",
        "Wrong or missing data in a row",
        "e.g. a bad GSTIN, an empty field, a weekend date, maker = approver",
        ("custom", "calculation", "row", "missing", "keyword", "date", "two_columns"),
    ),
    CheckGroup(
        "amounts",
        "💰",
        "Amounts that stand out",
        "e.g. just below a limit, round amounts, far above the usual",
        ("limit", "round", "outlier", "compare", "ratio"),
    ),
    CheckGroup(
        "repeats",
        "👯",
        "Repeats and look-alikes",
        "e.g. the same bill twice, one bank account for two vendors",
        ("duplicate", "fuzzy", "shared", "opposite"),
    ),
    CheckGroup(
        "missing",
        "🔗",
        "Something missing",
        "e.g. a skipped bill number, an order with no invoice",
        ("gap", "missing_match"),
    ),
    CheckGroup(
        "time",
        "📈",
        "Over time and big players",
        "e.g. a sudden rise, old unpaid bills, a new or dormant vendor",
        ("trend", "ageing", "new_value", "quiet", "top"),
    ),
)


def grouped_checks() -> list[tuple[CheckGroup, list[Check]]]:
    """Each group with its checks; any check not in a group lands in a last "Other" group."""
    placed = {kind for group in CHECK_GROUPS for kind in group.kinds}
    groups = [(group, [CHECKS[kind] for kind in group.kinds]) for group in CHECK_GROUPS]
    if rest := [check for kind, check in CHECKS.items() if kind not in placed]:
        groups.append((CheckGroup("other", "🧩", "Other checks", "", ()), rest))
    return groups


def form_fields(check: Check) -> list[FormField]:
    """The check's own fields, then Belongs to and Amount at stake (unless it has its own)."""
    return (
        check.fields + ([GROUP] if check.has_group else []) + ([AMOUNT] if check.has_amount else [])
    )


def filter_ops() -> dict[str, list]:
    """The tests a filter offers per kind of column (dates: fixed dates only, since a rule
    runs again later and “this month” would mean another month then)."""
    return {
        kind: [(op, label) for op, label in ops if op not in RELATIVE_DATE_OPS]
        for kind, ops in FILTER_OPS.items()
        if kind != "total"
    }


# ---------- reading the form ----------


def _number(text) -> float | int | None:
    if text is None or str(text).strip() == "":
        return None
    try:
        value = float(str(text).replace(",", "").strip())
    except ValueError:
        return None
    return int(value) if value.is_integer() else value


def read_form(check: Check, data) -> dict:
    """The form's values from a POST or GET (a QueryDict) as plain JSON-friendly values."""
    form = {"dataset": data.get("dataset", "").strip()}
    for item in form_fields(check):
        if item.kind == "columns":
            form[item.name] = [value for value in data.getlist(item.name) if value][:20]
        elif item.kind == "pairs":
            main_names, other_names = data.getlist(f"{item.name}_a"), data.getlist(f"{item.name}_b")
            form[item.name] = [
                [main_sql, other_sql]
                for main_sql, other_sql in zip(main_names, other_names, strict=False)
                if main_sql and other_sql
            ][:MAX_PAIRS]
        elif item.kind == "tick":
            form[item.name] = data.get(item.name) == "on"
        elif item.kind == "formula":
            form[item.name] = data.get(item.name, "").strip()[:2000]
        else:
            form[item.name] = data.get(item.name, "").strip()[:500]
    columns, ops = data.getlist("filter_column"), data.getlist("filter_op")
    starts, ends = data.getlist("filter_a"), data.getlist("filter_b")
    # each line's box: "any" = in "Any one of these", anything else = "All of these must match"
    groups = data.getlist("filter_group")
    if not groups and data.get("filter_any") == "on":  # a page opened before the two boxes
        groups = ["any"] * len(columns)
    groups += [""] * (len(columns) - len(groups))
    form["filters"] = [
        {
            "column": column,
            "op": op,
            "a": main_sql.strip()[:500],
            "b": other_sql.strip()[:500],
            "any": group == "any",
        }
        for column, op, main_sql, other_sql, group in zip(
            columns, ops, starts, ends, groups, strict=False
        )
        if column
    ][:MAX_FILTERS]
    form["filter_any"] = False  # the old one-tick switch; each line now says "any"
    # the copies belong to the dataset they were made on: none after picking other data
    made_for = data.get("calculated_for", "").strip()
    same_data = not made_for or made_for.casefold() == form["dataset"].casefold()
    form["calculated"] = read_copies(data.get("calculated", "")) if same_data else {}
    return form


def typed_values(text: str) -> list[str]:
    """Values typed for "is one of": separated by commas; a value with a comma goes in
    double quotes, e.g. Pune, "Mumbai, West"."""
    try:
        parts = next(csv.reader([text], skipinitialspace=True), [])
    except csv.Error:
        parts = text.split(",")
    return [part.strip() for part in parts if part.strip()]


def initial_form(check: Check, dataset_name: str) -> dict:
    form = {"dataset": dataset_name, "filters": [], "filter_any": False, "calculated": {}}
    for item in form_fields(check):
        form[item.name] = [] if item.kind in ("columns", "pairs") else item.default
    return form


# ---------- writing the SQL ----------


def lit(text: str) -> str:
    """A text as an SQL literal. A $ is spelled with chr(36) so it is never read as a setting."""
    return "'" + str(text).replace("'", "''").replace("$", "' || chr(36) || '") + "'"


def fmt(expression: str) -> str:
    """A number as readable text: 19,800 or 1,234.56 ('?' when empty)."""
    value = f"CAST({expression} AS DOUBLE)"
    return (
        f"coalesce(CASE WHEN {value} = trunc({value}) THEN format('{{:,}}', CAST({value} AS BIGINT)) "
        f"ELSE format('{{:,.2f}}', {value}) END, '?')"
    )


def text_of(expression: str) -> str:
    return f"coalesce(CAST({expression} AS VARCHAR), '(blank)')"


def blank(expression: str) -> str:
    return f"({expression} IS NULL OR trim(CAST({expression} AS VARCHAR)) = '')"


def _plain(value) -> str:
    number = _number(value)
    return f"{number:,}" if number is not None else str(value)


class Writer:
    """Collects what an SQL needs while a check writes it: settings, the columns it reads
    and how datasets are reached. `for_query` writes values in place (no $settings) and adds
    each row's _row_key itself, for the SQL query screen."""

    def __init__(self, workspace, check: Check, form: dict, for_query: bool = False):
        self.check, self.form, self.for_query = check, form, for_query
        self.settings: dict = {}
        self.columns: dict[str, list[str]] = {}
        by_name = {d.name.casefold(): d for d in workspace.datasets.values()}
        self.main = by_name.get(str(form.get("dataset", "")).casefold())
        if self.main is None:
            raise CheckProblem("Pick the dataset to check.")
        self._safe(self.main.name, "Data to check")
        self.columns[self.main.name] = []
        self.calcs = calc_columns(self.main, read_copies(form.get("calculated") or {}))
        self.used_calcs: list[str] = []
        # the main dataset's columns, then its calculated fields (picked like columns)
        self.main_columns = [*self.main.columns] + [
            ColumnProfile(calc.name, calc.kind, 0) for calc in self.calcs.values()
        ]
        self.other = None
        other_field = next(
            (f for f in form_fields(check) if f.kind == "other_dataset" and self.shown(f)), None
        )
        if other_field is not None:
            name = str(form.get(other_field.name) or "")
            self.other = by_name.get(name.casefold())
            if self.other is None and (other_field.required or name):
                raise CheckProblem(f"{other_field.label}: pick a loaded dataset.")
            if self.other is not None:
                if self.other.name == self.main.name:
                    raise CheckProblem(f"{other_field.label}: pick a different dataset.")
                self._safe(self.other.name, other_field.label)
                self.columns[self.other.name] = []

    @staticmethod
    def _safe(name: str, label: str) -> None:
        """A name like "Amount $USD" would be read as the setting $USD when the rule runs."""
        if PARAMETER.search(name):
            logger.info("Check refused the name %r: it looks like a setting", name)
            raise CheckProblem(
                f"{label}: “{name}” has a $ followed by letters, which rules read as a setting. "
                "Rename it first (e.g. without the $)."
            )

    def field(self, name: str) -> FormField:
        return next(f for f in form_fields(self.check) if f.name == name)

    def shown(self, item: FormField) -> bool:
        if item.show_kind:
            other, kinds = item.show_kind
            if self.picked_kind(other) not in kinds:
                return False
        if not item.show_if:
            return True
        other, values = item.show_if
        value = self.form.get(other)
        if value in (None, ""):
            value = self.field(other).default
        return value in values

    def picked_kind(self, name: str) -> str:
        """number | text | date | boolean of the column picked in a box ("number" when none)."""
        picked = str(self.form.get(name) or "")
        found = next((c for c in self.main_columns if c.name == picked), None)
        return kind_class(found.kind) if found is not None else "number"

    def value(self, name: str):
        item = self.field(name)
        return self.form.get(name, item.default) if self.shown(item) else item.default

    # columns

    def column(self, name: str, required: bool | None = None, source: str = "") -> str | None:
        """The picked column as SQL (quoted), or None when left empty."""
        item = self.field(name)
        picked = str(self.value(name) or "")
        return self._column(item, picked, required, source or item.source)

    def _column(self, item, picked, required, source) -> str | None:
        dataset = self.other if source == "other" else self.main
        if not picked:
            if item.required if required is None else required:
                raise CheckProblem(f"{item.label}: pick a column.")
            return None
        offered = (
            self.main_columns if dataset is self.main else (dataset.columns if dataset else [])
        )
        found = next((c for c in offered if c.name == picked), None)
        if found is None:
            raise CheckProblem(f"{item.label}: “{picked}” is not a column of {dataset.name}.")
        wanted = item.columns
        kind = kind_class(found.kind)
        if wanted == "number" and kind != "number":
            raise CheckProblem(f"{item.label}: “{picked}” is not a number column.")
        if wanted == "date" and kind != "date":
            raise CheckProblem(f"{item.label}: “{picked}” is not a date column.")
        self._use(dataset, found.name)
        self._safe(found.name, item.label)
        quoted = quote(found.name)
        return f"CAST({quoted} AS DATE)" if wanted == "date" else quoted

    def _use(self, dataset, name: str) -> None:
        """Note a column the SQL reads: for a calculated field, the real columns behind it."""
        calc = self.calcs.get(name) if dataset is self.main else None
        if calc is not None and name not in self.used_calcs:
            for column in sorted(calc.columns):
                self._safe(column, f"“{name}”")
            if PARAMETER.search(calc.sql):  # e.g. IF([Mode] = "$cash", …): read as a setting
                logger.info("Calculated field %r refused: its formula has a $name", name)
                raise CheckProblem(
                    f'“{name}”: its formula has a $ followed by letters (e.g. "$cash"), which '
                    "rules read as a setting. Change the formula first (e.g. without the $)."
                )
            self.used_calcs.append(name)
        used = self.columns[dataset.name]
        for column in sorted(calc.columns) if calc is not None else [name]:
            if column not in used:
                used.append(column)

    def formula_copies(self) -> dict:
        """{field: formula} of the calculated fields used, and of the fields those use."""
        copies, waiting = {}, list(self.used_calcs)
        lookup = {name.casefold(): name for name in self.calcs}
        while waiting:
            name = waiting.pop(0)
            if name in copies:
                continue
            copies[name] = self.calcs[name].formula
            for typed in FIELD_REF.findall(copies[name]):
                inner = lookup.get(typed.replace("]]", "]").casefold())
                if inner and inner not in copies:
                    waiting.append(inner)
        if len(copies) > MAX_FORMULA_COPIES:  # the form keeps only so many: refuse, don't drop
            logger.info("Check refused: it needs %s calculated fields", len(copies))
            raise CheckProblem(
                f"This check uses {len(copies)} calculated fields (counting the fields they are "
                f"made from). A rule can keep at most {MAX_FORMULA_COPIES}: use fewer, or write "
                "a field's formula without other calculated fields."
            )
        return copies

    def main_source(self) -> str:
        """The main dataset as the SQL reads it, with the used calculated fields as columns."""
        table = quote(self.main.name)
        if self.used_calcs:
            extra = ", ".join(
                f"{self.calcs[name].sql} AS {quote(name)}" for name in self.used_calcs
            )
            table = f"(SELECT src.*, {extra} FROM {table} AS src)"
        return self._with_row_key(self.main, table)

    def columns_of(self, name: str) -> list[tuple[str, str]]:
        """[(column name, SQL)] for a many-columns box."""
        item = self.field(name)
        picked = [picked_name for picked_name in (self.value(name) or []) if picked_name]
        if not picked and item.required:
            raise CheckProblem(f"{item.label}: pick at least one column.")
        return [
            (picked_name, self._column(item, picked_name, True, item.source))
            for picked_name in dict.fromkeys(picked)
        ]

    def pairs(self, name: str) -> list[tuple[str, str, str, str]]:
        """[(main name, main SQL, other name, other SQL)] for a "this = that" box."""
        item = self.field(name)
        pairs = [
            picked_name
            for picked_name in (self.value(name) or [])
            if len(picked_name) == 2 and picked_name[0] and picked_name[1]
        ]
        if not pairs:
            raise CheckProblem(f"{item.label}: pick at least one pair of columns.")
        main_item = FormField(item.name, item.label, "column")
        return [
            (
                main_sql,
                self._column(main_item, main_sql, True, "main"),
                other_sql,
                self._column(main_item, other_sql, True, "other"),
            )
            for main_sql, other_sql in pairs
        ]

    def label(self, name: str) -> str:
        return str(self.value(name) or "")

    def formula(self, name: str):
        """(the text, the compiled formula) of a formula box, worked out on each row of the
        main dataset. Its columns and calculated fields are noted like picked ones."""
        item = self.field(name)
        text = str(self.value(name) or "").strip()
        if not text:
            logger.info("Check formula box left empty")
            raise CheckProblem(f"{item.label}: type a formula, e.g. [Amount] + [Tax].")
        fields = Fields(
            {column.name: column.kind for column in self.main.columns},
            {calc.name: calc.formula for calc in self.calcs.values()},
        )
        try:
            compiled = compile_formula(text, fields)
        except FormulaError as error:
            logger.info("Check formula refused: %s", error)
            raise CheckProblem(f"{item.label}: {error}") from error
        if compiled.is_total:
            logger.info("Check formula refused: it adds up many rows")
            raise CheckProblem(
                f"{item.label}: SUM, AVG, COUNT… add up many rows, but this check works on each "
                "row. Take them out, e.g. [Amount] + [Tax]."
            )
        if PARAMETER.search(compiled.sql):  # e.g. "$cash": read as a setting when the rule runs
            logger.info("Check formula refused: it has a $name")
            raise CheckProblem(
                f'{item.label}: it has a $ followed by letters (e.g. "$cash"), which rules read '
                "as a setting. Change the formula (e.g. without the $)."
            )
        lookup = {calc_name.casefold(): calc_name for calc_name in self.calcs}
        for typed in FIELD_REF.findall(text):
            if found := lookup.get(typed.replace("]]", "]").casefold()):
                self._use(self.main, found)  # the rule keeps its own copy of the field
        for column in sorted(compiled.columns):
            self._safe(column, item.label)
            self._use(self.main, column)
        return text, compiled

    # numbers and text

    def number(self, name: str, required: bool | None = None, low=None) -> str | None:
        """$name for a typed number (kept as a setting), or None when left empty."""
        item = self.field(name)
        raw = self.value(name)
        number = _number(raw)
        if number is None:
            if str(raw or "").strip():
                raise CheckProblem(f"{item.label}: “{raw}” is not a number.")
            if item.required if required is None else required:
                raise CheckProblem(f"{item.label}: type a number.")
            return None
        if low is not None and number < low:
            raise CheckProblem(f"{item.label}: type {low} or more.")
        return self.setting(name, number)

    def setting(self, name: str, value) -> str:
        if self.for_query:
            return lit(value) if isinstance(value, str) else repr(value)
        self.settings[name] = value
        return f"${name}"

    def source(self, dataset) -> str:
        """How the SQL reaches a dataset (with its _row_key). The main one is a mark until the
        end, when it is known which calculated fields the check used (main_source)."""
        if dataset is self.main:
            return MAIN_MARK
        return self._with_row_key(dataset, quote(dataset.name))

    def _with_row_key(self, dataset, table: str) -> str:
        if not self.for_query:
            return table
        from .rules import key_columns  # rules imports this module

        keys = [k for k in key_columns(dataset.name) if k in {c.name for c in dataset.columns}]
        key = (
            "concat_ws(' | ', " + ", ".join(f"CAST({quote(k)} AS VARCHAR)" for k in keys) + ")"
            if keys
            else "CAST(row_number() OVER () AS VARCHAR)"
        )
        return f"(SELECT *, {key} AS _row_key FROM {table})"

    # the filter

    def filter_sql(self) -> tuple[str, str]:
        """(condition, words) for the form's filter; ("TRUE", "") when there is none."""
        parts, words = [], []
        catalog = {c.name: c for c in self.main_columns}
        ops = filter_ops()
        filters = self.form.get("filters") or []
        for position, entry in enumerate(filters, start=1):
            column = catalog.get(entry.get("column", ""))
            if column is None:
                raise CheckProblem(
                    f"{self.check.filter_label}: “{entry.get('column')}” is not a column of "
                    f"{self.main.name}."
                )
            kind = kind_class(column.kind)
            op = entry.get("op", "")
            if op not in {key for key, _ in ops.get(kind, [])}:
                raise CheckProblem(f"{self.check.filter_label}: pick a test for {column.name}.")
            self._safe(column.name, self.check.filter_label)
            start_text, end_text = entry.get("a", ""), entry.get("b", "")
            if op in ("in", "not_in"):
                values = typed_values(start_text)
                if not values:
                    raise CheckProblem(
                        f"{self.check.filter_label}: type the values for {column.name}, "
                        "separated by commas."
                    )
            else:
                values = [start_text, end_text]
            plan = QueryPlan()
            item = FilterItem(f"f{position}", column.name, op=op, values=values)
            info = FieldInfo(column.name, column.kind, sql=COLUMN_MARK)
            made = querying._row_condition(item, info, date.today(), plan)
            problem = (plan.problems or plan.notes or [""])[0]
            if made is None or problem:
                raise CheckProblem(
                    problem or f"{self.check.filter_label}: fill in the test on {column.name}."
                )
            sql, params = made
            sql = self._bind(sql, params, f"f{position}")
            parts.append(sql.replace(COLUMN_MARK, quote(column.name)))
            self._use(self.main, column.name)
            words.append(_filter_words(column.name, op, values, dict(ops[kind])))
        if not parts:
            return "TRUE", ""
        return _join_filters(parts, words, [is_any_filter(self.form, entry) for entry in filters])

    def _bind(self, sql: str, params: list, prefix: str) -> str:
        """Each ? of a filter becomes a setting ($f1_1 …); a date stays a date."""
        pieces = sql.split("?")
        out = pieces[0]
        for number, (param, piece) in enumerate(zip(params, pieces[1:], strict=True), start=1):
            if isinstance(param, date):
                out += f"CAST({self.setting(f'{prefix}_{number}', param.isoformat())} AS DATE)"
            else:
                out += self.setting(f"{prefix}_{number}", param)
            out += piece
        return out

    def base(self) -> tuple[str, str]:
        """(the WITH block __base, the filter in words)."""
        condition, words = self.filter_sql()
        return f"__base AS (SELECT * FROM {self.source(self.main)} WHERE {condition})", words

    # company lists

    def company_list(self, name: str, required: bool | None = None):
        """(the list, how the SQL reads it) for a picked company list, or None when left empty."""
        from .company_lists import named  # company_lists → models; kept lazy like rules

        item = self.field(name)
        picked = str(self.value(name) or "")
        if not picked:
            if item.required if required is None else required:
                raise CheckProblem(
                    f"{item.label}: pick a list (make one on the Company lists page)."
                )
            return None
        found = named(picked, item.list_kind)
        if found is None:
            raise CheckProblem(f"{item.label}: there is no company list called “{picked}”.")
        return found, self.list_table(found)

    def list_table(self, company_list) -> str:
        """How the SQL reads a company list: its table at run time, or (query screen) its
        items written in place."""
        from .company_lists import source_name, source_sql

        if self.for_query:
            return f"({source_sql(company_list)})"
        return quote(source_name(company_list.name))

    def group_and_amount(self) -> tuple[str, str]:
        group = self.column("group") if self.check.has_group else None
        amount = self.column("amount") if self.check.has_amount else None
        group_sql = f"coalesce(CAST({group} AS VARCHAR), '')" if group else "''"
        amount_sql = f"CAST({amount} AS DOUBLE)" if amount else "CAST(NULL AS DOUBLE)"
        return group_sql, amount_sql


def is_any_filter(form: dict, entry: dict) -> bool:
    """Is this filter line in "Any one of these"? A rule saved before the two boxes has no
    "any" on its lines: its one "Any one is enough" tick (filter_any) decides for all."""
    return bool(entry["any"]) if "any" in entry else bool(form.get("filter_any"))


def _join_filters(parts: list[str], words: list[str], any_of: list[bool]) -> tuple[str, str]:
    """(SQL, words): every "All" line must pass, and at least one "Any" line, e.g.
    Status is Open and City is Pune, and one of: Phone is blank, Email is blank."""
    all_sql = [f"({sql})" for sql, is_any in zip(parts, any_of, strict=True) if not is_any]
    any_sql = [f"({sql})" for sql, is_any in zip(parts, any_of, strict=True) if is_any]
    all_words = [word for word, is_any in zip(words, any_of, strict=True) if not is_any]
    any_words = [word for word, is_any in zip(words, any_of, strict=True) if is_any]
    if any_sql:
        all_sql.append("(" + " OR ".join(any_sql) + ")")
    text = " and ".join(all_words)
    if len(any_words) == 1:
        text = f"{text} and {any_words[0]}" if text else any_words[0]
    elif any_words:
        text = f"{text}, and one of: {', '.join(any_words)}" if text else " or ".join(any_words)
    return "(" + " AND ".join(all_sql) + ")", text


def _filter_words(column: str, op: str, values: list[str], labels: dict) -> str:
    shown = [part for part in values if part]
    if op in ("blank", "not_blank"):
        return f"{column} {labels[op]}"
    if op in ("in", "not_in"):
        return f"{column} {labels[op]} {', '.join(shown)}"
    if op == "between":
        return f"{column} between {' and '.join(_plain(part) for part in shown)}"
    return f"{column} {labels[op]} {_plain(shown[0]) if shown else ''}".strip()


def _output(row_id: str, group: str, amount: str, message: str, details: str) -> str:
    return (
        f"{row_id} AS row_id, {group} AS group_value, {amount} AS amount, "
        f"{message} AS message, {details} AS details"
    )


def _with_filter(text: str, words: str) -> str:
    return f"{text} Only rows where {words}." if words else text


# ---------- each check's SQL ----------
# Blocks are named __base, __cmp … so they never clash with a dataset called "base".


def on(alias: str, sql: str) -> str:
    """A column's SQL read from a table alias: "x" → a."x", CAST("d" AS DATE) → CAST(a."d" AS DATE)."""
    if sql.startswith("CAST("):
        return f"CAST({alias}.{sql[5:]}"
    return f"{alias}.{sql}"


def _sql(blocks: list[str], select: str) -> str:
    return "WITH " + ",\n".join(blocks) + "\n" + select


def _custom(writer: Writer) -> tuple[str, str, str]:
    if not writer.form.get("filters"):
        raise CheckProblem("Flag rows where: add a test, e.g. Amount > 20000.")
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    message = lit(f"Matches: {words}")
    sql = _sql(
        [base],
        f"SELECT {_output('_row_key', group, amount, message, lit(words))}\nFROM __base",
    )
    return sql, f"Flags each row where {words}.", words[:200]


def _row(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    format_key = writer.label("format")
    if not format_key:
        raise CheckProblem("Format: pick the format the values must have, e.g. GSTIN.")
    if format_key not in FORMATS and format_key != "custom":
        raise CheckProblem("Format: pick one of the choices.")
    column = writer.column("format_column", required=True)
    name = writer.label("format_column")
    value = f"trim(CAST({column} AS VARCHAR))"
    if format_key == "custom":
        pattern = writer.label("pattern")
        if not pattern:
            raise CheckProblem("Pattern: type the pattern the values must match.")
        try:
            re.compile(pattern)
        except re.error as error:
            raise CheckProblem(f"Pattern: it is not a valid pattern ({error}).") from error
        format_words = f"{name} does not match the pattern {pattern}"
        message = f"{lit(name + ' does not match the pattern: ')} || {text_of(column)}"
    else:
        label, pattern = FORMATS[format_key]
        if format_key != "email":
            value = f"upper({value})"
        format_words = f"{name} is not a valid {label}"
        message = f"{lit(name + ' is not a valid ' + label + ': ')} || {text_of(column)}"
    bad = f"NOT regexp_full_match({value}, {writer.setting('pattern', pattern)})"
    if writer.value("blank_ok"):
        where = f"NOT {blank(column)} AND {bad}"
    else:
        where = f"({blank(column)} OR {bad})"
        format_words += " or is blank"
    details = lit(words) if words else "''"
    sql = _sql(
        [base],
        f"SELECT {_output('_row_key', group, amount, message, details)}\nFROM __base\nWHERE {where}",
    )
    explanation = _with_filter(f"Flags each row where {format_words}.", words)
    return sql, explanation, format_words[:200]


STAT_SQL = {"avg": "avg", "median": "median", "min": "min", "max": "max", "mode": "mode"}
STAT_WORDS = {
    "avg": "average",
    "median": "median",
    "min": "lowest",
    "max": "highest",
    "mode": "most common value",
    "last": "last value",
}


def _thresholds(writer: Writer, diff: str, pct: str) -> tuple[str, str]:
    """(SQL, words) for the direction with the optional % and amount (both must be crossed)."""
    direction = writer.label("direction") or "below"
    if direction not in dict(DIRECTIONS):
        raise CheckProblem("Flag when it is: pick one of the choices.")
    pct_value = writer.number("pct", low=0)
    by_amount = writer.number("by_amount", low=0)
    sign = {"below": "-", "above": "", "either": ""}[direction]
    wrap_abs = direction == "either"

    def side(expression: str) -> str:
        return f"abs({expression})" if wrap_abs else f"{sign}{expression}"

    parts = [{"below": f"{diff} < 0", "above": f"{diff} > 0", "either": f"{diff} <> 0"}[direction]]
    parts += [f"{side(pct)} > {pct_value}"] if pct_value else []
    parts += [f"{side(diff)} > {by_amount}"] if by_amount else []
    words = dict(DIRECTIONS)[direction]
    extra = []
    if pct_value:
        extra.append(f"{_plain(writer.form.get('pct'))}%")
    if by_amount:
        extra.append(_plain(writer.form.get("by_amount")))
    if extra:
        words = f"more than {' and more than '.join(extra)} {words}"
    return " AND ".join(parts), words


def _compare(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    value = writer.column("value")
    value_name = writer.label("value")
    mode = writer.label("mode") or "history"
    blocks = [base]
    if mode == "history":
        stat = writer.label("stat") or "avg"
        if stat not in STAT_WORDS:
            raise CheckProblem("Usual value: pick one of the choices.")
        when = writer.column("date", required=True)
        per = writer.column("per")
        partition = f"PARTITION BY {per} " if per else ""
        if stat == "last":
            expected = f"lag({value}) OVER ({partition}ORDER BY {when}, _row_key)"
            usual = "the last value"
        else:
            months = writer.number("months", required=True, low=1)
            expected = (
                f"{STAT_SQL[stat]}({value}) OVER ({partition}ORDER BY {when} RANGE BETWEEN "
                f"to_months(CAST({months} AS INTEGER)) PRECEDING AND INTERVAL 1 DAY PRECEDING)"
            )
            usual = (
                f"the {STAT_WORDS[stat]} of the {_plain(writer.form.get('months'))} months before"
            )
        if per:
            usual += f", per {writer.label('per')}"
        blocks.append(
            f"__cmp AS (SELECT *, {value} AS __value, {expected} AS __expected FROM __base "
            f"WHERE {when} IS NOT NULL)"
        )
        short = STAT_WORDS[stat]
    elif mode == "other":
        if writer.other is None:
            raise CheckProblem("Other data: pick a loaded dataset.")
        pairs = writer.pairs("match")
        other_value = writer.column("other_value", required=True, source="other")
        keys = ", ".join(
            f"CAST({other_sql} AS VARCHAR) AS __k{n}"
            for n, (_, _, _, other_sql) in enumerate(pairs)
        )
        groups = ", ".join(f"__k{n}" for n in range(len(pairs)))
        joined = " AND ".join(
            f"CAST({on('b', main_sql)} AS VARCHAR) = l.__k{n}"
            for n, (_, main_sql, _, _) in enumerate(pairs)
        )
        blocks.append(
            f"__lookup AS (SELECT {keys}, avg({other_value}) AS __expected "
            f"FROM {writer.source(writer.other)} GROUP BY {groups})"
        )
        blocks.append(
            f"__cmp AS (SELECT b.*, {on('b', value)} AS __value, l.__expected FROM __base b "
            f"LEFT JOIN __lookup l ON {joined})"
        )
        usual = f"{writer.label('other_value')} in {writer.other.name}"
        short = writer.label("other_value")
    else:
        raise CheckProblem("Compare with: pick one of the choices.")
    blocks.append(
        "__diffs AS (SELECT *, __value - __expected AS __diff, CASE WHEN __expected <> 0 "
        "THEN (__value - __expected) / abs(__expected) * 100 END AS __pct FROM __cmp)"
    )
    condition, rule_words = _thresholds(writer, "__diff", "__pct")
    message = (
        f"{lit(value_name + ' ')} || {fmt('__value')} || {lit(' vs ' + short + ' ')} || "
        f"{fmt('__expected')} || CASE WHEN __pct IS NULL THEN '' ELSE ' (' || "
        f"{fmt('round(__pct, 1)')} || '%)' END"
    )
    details = f"'Expected ' || {fmt('__expected')} || ', actual ' || {fmt('__value')}"
    sql = _sql(
        blocks,
        f"SELECT {_output('_row_key', group, amount, message, details)}\nFROM __diffs\n"
        f"WHERE __value IS NOT NULL AND __expected IS NOT NULL AND {condition}",
    )
    explanation = _with_filter(f"Flags rows whose {value_name} is {rule_words} {usual}.", words)
    return sql, explanation, f"{value_name} {rule_words} {short}"[:200]


def _duplicate(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    same = writer.columns_of("same")
    near_amount = writer.column("near_amount")
    near_date = writer.column("near_date")
    names = " + ".join(name for name, _ in same)
    not_blank = " AND ".join(f"NOT {blank(sql)}" for _, sql in same)
    shown = SAME_AS_SHOWN
    if near_amount is None and near_date is None:
        partition = ", ".join(sql for _, sql in same)
        blocks = [
            base,
            (
                f"__keyed AS (SELECT *, count(*) OVER (PARTITION BY {partition}) AS __n, "
                f"list(_row_key) OVER (PARTITION BY {partition} "
                "ORDER BY TRY_CAST(_row_key AS BIGINT), _row_key "
                f"ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS __rows "
                f"FROM __base WHERE {not_blank})"
            ),
        ]
        message = (
            f"{lit(names + ' repeat in ')} || CAST(__n AS VARCHAR) || ' rows: ' || "
            f"array_to_string(list_slice(__rows, 1, {shown + 1}), ', ') || "
            f"CASE WHEN __n > {shown + 1} THEN ' …' ELSE '' END"
        )
        where, near_words = "__n > 1", ""
    else:
        joined = [f"{on('a', sql)} = {on('b', sql)}" for _, sql in same]
        near = []
        if near_amount is not None:
            within = writer.number("within_amount", required=True, low=0)
            joined.append(f"abs({on('a', near_amount)} - {on('b', near_amount)}) <= {within}")
            near.append(
                f"{writer.label('near_amount')} within {_plain(writer.form.get('within_amount'))}"
            )
        if near_date is not None:
            days = writer.number("within_days", required=True, low=0)
            joined.append(
                f"abs(date_diff('day', {on('a', near_date)}, {on('b', near_date)})) <= {days}"
            )
            near.append(
                f"{writer.label('near_date')} within {_plain(writer.form.get('within_days'))} days"
            )
        near_words = ", with " + " and ".join(near)
        blocks = [
            base,
            f"__kept AS (SELECT * FROM __base WHERE {not_blank})",
            (
                f"__pairs AS (SELECT a._row_key AS __id, b._row_key AS __other FROM __kept a "
                f"JOIN __kept b ON {' AND '.join(joined)} AND a._row_key <> b._row_key)"
            ),
            (
                "__found AS (SELECT __id, count(*) AS __n, list(__other ORDER BY "
                "TRY_CAST(__other AS BIGINT), __other) AS __rows FROM __pairs GROUP BY __id)"
            ),
            (
                "__keyed AS (SELECT k.*, f.__n, f.__rows FROM __kept k JOIN __found f "
                "ON k._row_key = f.__id)"
            ),
        ]
        message = (
            f"'Like ' || CAST(__n AS VARCHAR) || ' other row(s): ' || "
            f"array_to_string(list_slice(__rows, 1, {shown}), ', ') || "
            f"CASE WHEN __n > {shown} THEN ' …' ELSE '' END"
        )
        where = "TRUE"
    details = " || ' | ' || ".join(f"{lit(name + ': ')} || {text_of(sql)}" for name, sql in same)
    sql = _sql(
        blocks,
        f"SELECT {_output('_row_key', group, amount, message, details)}\nFROM __keyed\nWHERE {where}",
    )
    explanation = _with_filter(
        f"Flags rows that have the same {names}{near_words} as another row. "
        "Blank values never count as the same.",
        words,
    )
    return sql, explanation, f"Duplicate {names}"[:200]


def _gap(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    number = writer.column("number")
    group = writer.column("group")
    name = writer.label("number")
    prefix = writer.label("prefix")
    text = f"trim(CAST({number} AS VARCHAR))"
    starting = f" WHERE starts_with({text}, {writer.setting('prefix', prefix)})" if prefix else ""
    group_sql = f"coalesce(CAST({group} AS VARCHAR), '')" if group else "''"
    digits = f"regexp_extract({text}, '([0-9]+)$', 1)"
    blocks = [
        base,
        (
            f"__nums AS (SELECT DISTINCT {group_sql} AS __g, "
            f"regexp_extract({text}, '^(.*?)[0-9]+$', 1) AS __pre, "
            f"TRY_CAST({digits} AS BIGINT) AS __n, CAST(length({digits}) AS INTEGER) AS __w FROM __base{starting})"
        ),
        (
            "__steps AS (SELECT *, lead(__n) OVER (PARTITION BY __g, __pre ORDER BY __n) AS __next "
            "FROM __nums WHERE __n IS NOT NULL)"
        ),
        "__gaps AS (SELECT * FROM __steps WHERE __next - __n > 1)",
        (
            f"__listed AS (SELECT *, unnest(range(__n + 1, __next)) AS __m FROM __gaps "
            f"WHERE __next - __n - 1 <= {MAX_LISTED_GAP})"
        ),
    ]

    def label(expression: str) -> str:
        digits_text = f"CAST({expression} AS VARCHAR)"
        return (
            f"(__pre || CASE WHEN length({digits_text}) >= __w THEN {digits_text} "
            f"ELSE lpad({digits_text}, __w, '0') END)"
        )

    in_group = "CASE WHEN __g = '' THEN '' ELSE __g || ': ' END || "
    nothing = "CAST(NULL AS DOUBLE)"
    one = _output(
        in_group + label("__m"),
        "__g",
        nothing,
        f"'Missing between ' || {label('__n')} || ' and ' || {label('__next')}",
        "''",
    )
    many = _output(
        in_group + label("__n + 1") + " || ' … ' || " + label("__next - 1"),
        "__g",
        nothing,
        f"CAST(__next - __n - 1 AS VARCHAR) || ' numbers missing between ' || {label('__n')} "
        f"|| ' and ' || {label('__next')}",
        "''",
    )
    sql = _sql(
        blocks,
        f"SELECT {one} FROM __listed\nUNION ALL\nSELECT {many} FROM __gaps "
        f"WHERE __next - __n - 1 > {MAX_LISTED_GAP}",
    )
    per = f" within each {writer.label('group')}" if group else ""
    from_prefix = f" starting with “{prefix}”" if prefix else ""
    explanation = _with_filter(
        f"Flags numbers missing from the series in {name}{from_prefix}{per}. The number at the "
        "end of each value is used, and each different prefix is its own series.",
        words,
    )
    return sql, explanation, f"Gaps in {name}"[:200]


def _missing_match(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    pairs = writer.pairs("match")
    loose = bool(writer.value("loose"))
    other = writer.other

    def key(expression: str) -> str:
        text = f"CAST({expression} AS VARCHAR)"
        return f"lower(replace({text}, ' ', ''))" if loose else text

    blocks = [base, f"__other AS (SELECT * FROM {writer.source(other)})"]
    match = " AND ".join(
        f"{key(on('__other', other_sql))} = {key(on('__base', main_sql))}"
        for _, main_sql, _, other_sql in pairs
    )
    main_ok = " AND ".join(f"NOT {blank(on('__base', main_sql))}" for _, main_sql, _, _ in pairs)
    shown = " || ', ' || ".join(
        f"{lit(main_name + ' ')} || {text_of(on('__base', main_sql))}"
        for main_name, main_sql, _, _ in pairs
    )
    message = f"{lit('No match in ' + other.name + ' for ')} || {shown}"
    select = (
        f"SELECT {_output('_row_key', group, amount, message, "''")}\nFROM __base\n"
        f"WHERE {main_ok} AND NOT EXISTS (SELECT 1 FROM __other WHERE {match})"
    )
    both = ""
    if writer.value("both_ways"):
        other_ok = " AND ".join(
            f"NOT {blank(on('__other', other_sql))}" for _, _, _, other_sql in pairs
        )
        shown_back = " || ', ' || ".join(
            f"{lit(other_name + ' ')} || {text_of(on('__other', other_sql))}"
            for _, _, other_name, other_sql in pairs
        )
        message_back = f"{lit('No match in ' + writer.main.name + ' for ')} || {shown_back}"
        row_id = f"{lit(other.name + ': ')} || __other._row_key"
        select += (
            f"\nUNION ALL\nSELECT {_output(row_id, "''", 'CAST(NULL AS DOUBLE)', message_back, "''")}"
            f"\nFROM __other\nWHERE {other_ok} AND NOT EXISTS (SELECT 1 FROM __base WHERE {match})"
        )
        both = f" It also flags rows of {other.name} with no match in {writer.main.name}."
    names = ", ".join(f"{main_name} = {other_name}" for main_name, _, other_name, _ in pairs)
    case = " Case and spaces are ignored." if loose else ""
    explanation = _with_filter(
        f"Flags rows of {writer.main.name} with no row in {other.name} where {names}.{both}{case}",
        words,
    )
    return _sql(blocks, select), explanation, f"No match in {other.name}"[:200]


PERIOD_SQL = {
    "day": "{}",
    "week": "CAST(date_trunc('week', {}) AS DATE)",
    "month": "CAST(date_trunc('month', {}) AS DATE)",
}


def _limit(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group = writer.column("group")
    value = writer.column("value")
    value_name = writer.label("value")
    limit, shown_limit = _limit_value(writer)
    limit_text = fmt(limit)
    test = writer.label("test") or "below"
    if test == "below":
        within_pct = writer.number("within_pct", low=0)
        within_amount = writer.number("within_amount", low=0)
        if within_pct is None and within_amount is None:
            raise CheckProblem("Type how close counts as “just below”: a % or an amount.")
        near = [f"__v < {limit}"]
        near += [f"__v >= {limit} * (1 - {within_pct} / 100)"] if within_pct else []
        near += [f"__v >= {limit} - {within_amount}"] if within_amount else []
        close = [f"{_plain(writer.form.get('within_pct'))}%"] if within_pct else []
        close += [_plain(writer.form.get("within_amount"))] if within_amount else []
        near_words = f"just below {shown_limit} (within {' and '.join(close)})"
        near_text = " is just below the limit "
    elif test == "above":
        near = [f"__v > {limit}"]
        near_words = f"above {shown_limit}"
        near_text = " is above the limit "
    else:
        raise CheckProblem("Flag amounts: pick one of the choices.")
    near_sql = "(" + " AND ".join(near) + ")"
    near_message = f"{lit(value_name + ' ')} || {fmt('__v')} || {lit(near_text)} || {limit_text}"
    split_by = writer.column("split_by")
    split_words = ""
    if split_by is not None:
        when = writer.column("split_date", required=True)
        period = writer.label("split_period") or "day"
        if period not in PERIOD_SQL:
            raise CheckProblem("Within the same: pick day, week or month.")
        bucket = PERIOD_SQL[period].format(when)
        window = f"OVER (PARTITION BY {split_by}, {bucket})"
        known = f"{split_by} IS NOT NULL AND {when} IS NOT NULL"
        extra = (
            f", CASE WHEN {known} THEN count(*) {window} ELSE 1 END AS __cnt, "
            f"sum({value}) {window} AS __sum, max({value}) {window} AS __max"
        )
        split_sql = f"(__cnt > 1 AND __max < {limit} AND __sum >= {limit})"
        split_message = (
            f"CAST(__cnt AS VARCHAR) || ' amounts to ' || {text_of(split_by)} || "
            f"{lit(f' in the same {period} add up to ')} || {fmt('__sum')} || "
            f"' (limit ' || {limit_text} || ')'"
        )
        split_words = (
            f" It also flags amounts under the limit to the same {writer.label('split_by')} in the "
            f"same {period} that together reach it (possible splitting)."
        )
    else:
        extra, split_sql, split_message = "", "FALSE", "''"
    blocks = [
        base,
        f"__u AS (SELECT *, {value} AS __v{extra} FROM __base WHERE {value} IS NOT NULL)",
    ]
    group_sql = f"coalesce(CAST({group} AS VARCHAR), '')" if group else "''"
    message = f"CASE WHEN {near_sql} THEN {near_message} ELSE {split_message} END"
    sql = _sql(
        blocks,
        f"SELECT {_output('_row_key', group_sql, 'CAST(__v AS DOUBLE)', message, "''")}"
        f"\nFROM __u\nWHERE {near_sql} OR {split_sql}",
    )
    explanation = _with_filter(
        f"Flags rows whose {value_name} is {near_words}.{split_words}", words
    )
    return sql, explanation, f"{value_name} {near_words.split(' (')[0]}"[:200]


def _limit_value(writer: Writer) -> tuple[str, str]:
    """(the limit as SQL, the limit in words): a company limit read on every run, else the
    typed number (a setting)."""
    from .company_lists import find_limit

    picked = str(writer.value("limit_from") or "")
    if not picked:
        limit = writer.number("limit")
        if limit is None:
            raise CheckProblem("Limit: pick a company limit or type the limit.")
        return limit, f"the limit of {_plain(writer.form.get('limit'))}"
    found = find_limit(picked)
    if found is None:
        raise CheckProblem("Company limit: that limit is no longer in Company lists. Pick again.")
    company_list, item_name, amount = found
    shown = f"the company limit “{item_name}” (now {_plain(amount)})"
    if writer.for_query:
        return repr(amount), shown
    table = writer.list_table(company_list)
    gone = lit(f"The company limit “{item_name}” is no longer in the list “{company_list.name}”.")
    amount_now = (
        f"(SELECT max(__l.amount) FROM {table} __l WHERE lower(__l.name) = lower({lit(item_name)}))"
    )
    return f"coalesce({amount_now}, error({gone}))", shown


def _missing(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    columns = writer.columns_of("columns")
    names = ", ".join(name for name, _ in columns)
    which = ", ".join(f"CASE WHEN {blank(sql)} THEN {lit(name)} END" for name, sql in columns)
    message = f"'Blank: ' || concat_ws(', ', {which})"
    where = " OR ".join(blank(sql) for _, sql in columns)
    sql = _sql(
        [base],
        f"SELECT {_output('_row_key', group, amount, message, "''")}\nFROM __base\nWHERE {where}",
    )
    explanation = _with_filter(f"Flags rows where any of these is blank: {names}.", words)
    return sql, explanation, f"Blank {names}"[:200]


PERIOD_END = {
    "month": "last_day({0})",
    "quarter": "last_day(CAST(date_trunc('quarter', {0}) AS DATE) + INTERVAL 2 MONTH)",
    "fy": "make_date(year({0}) + CASE WHEN month({0}) >= 4 THEN 1 ELSE 0 END, 3, 31)",
    "year": "make_date(year({0}), 12, 31)",
}
PERIOD_WORDS = {"month": "month", "quarter": "quarter", "fy": "financial year", "year": "year"}


def _parse_date(writer: Writer, name: str) -> date:
    try:
        return date.fromisoformat(writer.label(name))
    except ValueError as error:
        raise CheckProblem(f"{writer.field(name).label}: type a date like 2026-04-01.") from error


def _parse_time(writer: Writer, name: str) -> time:
    """9, 9:30, 09.30 or 21:00 → a time (no seconds, no time zone)."""
    found = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?", writer.label(name))
    try:
        if found is None:
            raise ValueError(writer.label(name))
        return time(int(found[1]), int(found[2] or 0))
    except ValueError as error:
        raise CheckProblem(
            f"{writer.field(name).label}: type a time like 9:00 or 21:30."
        ) from error


def _date(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    when = writer.column("date")
    name = writer.label("date")
    test = writer.label("test") or "weekend"
    day = f"strftime({when}, '%a %d %b %Y')"
    holidays = None
    if test in ("weekend", "holiday"):
        holidays = writer.company_list("holidays", required=test == "holiday")
    holiday_name = (
        f'(SELECT min(__h.name) FROM {holidays[1]} __h WHERE __h."date" = {on("__base", when)})'
        if holidays
        else "NULL"
    )
    holiday_message = f"{lit(name + ' is a holiday (')} || {holiday_name} || '), ' || {day}"
    if test == "weekend":
        sunday_only = writer.label("weekend") == "sun"
        condition = f"dayofweek({when}) IN {'(0)' if sunday_only else '(0, 6)'}"
        message = f"{lit(name + ' is a ')} || strftime({when}, '%A') || ', ' || {day}"
        what = "on a Sunday" if sunday_only else "on a Saturday or Sunday"
        short = f"{name} on a weekend"
        if holidays:
            condition = f"({condition} OR {holiday_name} IS NOT NULL)"
            message = (
                f"CASE WHEN {holiday_name} IS NOT NULL THEN {holiday_message} ELSE {message} END"
            )
            what += f" or a holiday in “{holidays[0].name}”"
            short += " or holiday"
    elif test == "holiday":
        condition = f"{holiday_name} IS NOT NULL"
        message = holiday_message
        what = f"a holiday in “{holidays[0].name}”"
        short = f"{name} on a holiday"
    elif test == "period_end":
        period = writer.label("period") or "month"
        if period not in PERIOD_END:
            raise CheckProblem("Period: pick one of the choices.")
        days = writer.number("days", required=True, low=1)
        condition = f"date_diff('day', {when}, {PERIOD_END[period].format(when)}) < {days}"
        shown = _plain(writer.form.get("days"))
        words_end = f" is in the last {shown} days of the {PERIOD_WORDS[period]}"
        message = f"{lit(name + ' ')} || {day} || {lit(words_end)}"
        what = f"in the last {shown} days of a {PERIOD_WORDS[period]}"
        short = f"{name} near the {PERIOD_WORDS[period]} end"
    elif test == "before":
        other = writer.column("other_date", required=True)
        other_name = writer.label("other_date")
        condition = f"{when} < {other}"
        message = (
            f"{lit(name + ' ')} || {day} || {lit(' is before ' + other_name + ' ')} || "
            f"strftime({other}, '%d %b %Y')"
        )
        what = f"before {other_name}"
        short = f"{name} before {other_name}"
    elif test == "outside":
        start, end = _parse_date(writer, "start"), _parse_date(writer, "end")
        if end < start:
            raise CheckProblem("To: the last date must not be before the first one.")
        low = f"CAST({writer.setting('start', start.isoformat())} AS DATE)"
        high = f"CAST({writer.setting('end', end.isoformat())} AS DATE)"
        condition = f"({when} < {low} OR {when} > {high})"
        period_words = f"outside {start:%d %b %Y} to {end:%d %b %Y}"
        message = f"{lit(name + ' ')} || {day} || {lit(' is ' + period_words)}"
        what = period_words
        short = f"{name} outside the period"
    elif test == "time":
        column = next(c for c in writer.main_columns if c.name == name)
        if column.kind != "datetime":
            raise CheckProblem(
                f"Date: “{name}” holds dates only, with no time. Pick a column with times, "
                "e.g. 2026-03-02 21:30."
            )
        start, end = _parse_time(writer, "time_from"), _parse_time(writer, "time_to")
        if start == end:
            raise CheckProblem("Hours to: type a different time from Hours from.")
        clock = f"CAST({quote(name)} AS TIME)"
        low = f"CAST({writer.setting('time_from', start.isoformat())} AS TIME)"
        high = f"CAST({writer.setting('time_to', end.isoformat())} AS TIME)"
        joiner = "AND" if start < end else "OR"  # 21:00 to 06:00 crosses midnight
        condition = f"NOT ({clock} >= {low} {joiner} {clock} <= {high})"
        hours = f"{start:%H:%M} to {end:%H:%M}"
        message = (
            f"{lit(name + ' ')} || strftime({quote(name)}, '%d %b %Y %H:%M') || "
            f"{lit(' is outside ' + hours)}"
        )
        what = f"at a time outside {hours}"
        short = f"{name} outside {hours}"
    else:
        raise CheckProblem("Flag when it is: pick one of the choices.")
    sql = _sql(
        [base],
        f"SELECT {_output('_row_key', group, amount, message, "''")}\nFROM __base\n"
        f"WHERE {when} IS NOT NULL AND {condition}",
    )
    explanation = _with_filter(f"Flags rows where {name} is {what}.", words)
    return sql, explanation, short[:200]


def _group_label(group: str) -> str:
    """ "Acme, " before a message when there is a group ('' otherwise)."""
    return f"CASE WHEN {group} = '' THEN '' ELSE {group} || ', ' END"


def _round(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, _ = writer.group_and_amount()
    value = writer.column("value")
    value_name = writer.label("value")
    multiple = writer.number("multiple", required=True, low=0.01)
    at_least = writer.number("at_least", low=0)
    shown = _plain(writer.form.get("multiple"))
    # a tolerance, since 0.3 % 0.1 is not exactly 0 in floating point
    condition = f"__v <> 0 AND abs(__v / {multiple} - round(__v / {multiple})) < 1e-9"
    small = ""
    if at_least:
        condition += f" AND abs(__v) >= {at_least}"
        small = f" of at least {_plain(writer.form.get('at_least'))}"
    message = f"{lit(value_name + ' ')} || {fmt('__v')} || {lit(' is a multiple of ' + shown)}"
    sql = _sql(
        [
            base,
            f"__u AS (SELECT *, CAST({value} AS DOUBLE) AS __v FROM __base WHERE {value} IS NOT NULL)",
        ],
        f"SELECT {_output('_row_key', group, '__v', message, "''")}\nFROM __u\nWHERE {condition}",
    )
    explanation = _with_filter(
        f"Flags rows whose {value_name}{small} is an exact multiple of {shown}.", words
    )
    return sql, explanation, f"{value_name} a multiple of {shown}"[:200]


def _ratio(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    top, bottom = writer.column("top"), writer.column("bottom")
    top_name, bottom_name = writer.label("top"), writer.label("bottom")
    per = writer.column("per")
    as_pct = bool(writer.value("as_pct"))
    scale = " * 100" if as_pct else ""
    unit = "%" if as_pct else ""
    test = writer.label("test") or "above"
    if test not in ("above", "below", "outside"):
        raise CheckProblem("Flag when the ratio is: pick one of the choices.")
    low = writer.number("low", required=test in ("below", "outside"))
    high = writer.number("high", required=test in ("above", "outside"))
    if test == "outside" and _number(writer.form.get("low")) > _number(writer.form.get("high")):
        raise CheckProblem("Below must not be more than Above.")
    parts, limits = [], []
    if low is not None:
        parts.append(f"__r < {low}")
        limits.append(f"below {_plain(writer.form.get('low'))}{unit}")
    if high is not None:
        parts.append(f"__r > {high}")
        limits.append(f"above {_plain(writer.form.get('high'))}{unit}")
    condition = "(" + " OR ".join(parts) + ")"
    limit_words = " or ".join(limits)
    ratio_words = f"{top_name} ÷ {bottom_name}"
    if per:
        per_name = writer.label("per")
        key = f"coalesce(CAST({per} AS VARCHAR), '(blank)')"
        amount_sum = f"sum({amount})" if amount != "CAST(NULL AS DOUBLE)" else amount
        blocks = [
            base,
            (
                f"__sums AS (SELECT {key} AS __k, sum({top}) AS __a, sum({bottom}) AS __b, "
                f"{amount_sum} AS __amount FROM __base GROUP BY 1)"
            ),
            f"__u AS (SELECT *, __a / __b{scale} AS __r FROM __sums WHERE __b IS NOT NULL AND __b <> 0)",
        ]
        row_id, group_sql, amount_sql = "__k", "__k", "__amount"
        start = f"__k || {lit(': ' + ratio_words + ' = ')}"
        what, short = f"the totals of {ratio_words} per {per_name}", f"{ratio_words} per {per_name}"
    else:
        blocks = [
            base,
            (
                f"__u AS (SELECT *, {top} / {bottom}{scale} AS __r FROM __base "
                f"WHERE {top} IS NOT NULL AND {bottom} IS NOT NULL AND {bottom} <> 0)"
            ),
        ]
        row_id, group_sql, amount_sql = "_row_key", group, amount
        start = lit(ratio_words + " = ")
        what, short = ratio_words, ratio_words
    message = f"{start} || {fmt('round(__r, 2)')} || {lit(unit + ' (' + limit_words + ')')}"
    sql = _sql(
        blocks,
        f"SELECT {_output(row_id, group_sql, amount_sql, message, "''")}\nFROM __u\nWHERE {condition}",
    )
    explanation = _with_filter(
        f"Flags where {what} is {limit_words}. Where {bottom_name} is 0 or blank it is skipped.",
        words,
    )
    return sql, explanation, f"{short} {limit_words}"[:200]


def _ageing(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    when = writer.column("date")
    name = writer.label("date")
    days = writer.number("days", required=True, low=0)
    if writer.label("as_on"):
        as_on_date = _parse_date(writer, "as_on")
        as_on = f"CAST({writer.setting('as_on', as_on_date.isoformat())} AS DATE)"
        as_on_words = f"{as_on_date:%d %b %Y}"
    else:
        as_on = f"(SELECT max({when}) FROM {writer.source(writer.main)})"
        as_on_words = f"the latest {name}"
    blocks = [
        base,
        (
            f"__u AS (SELECT *, {as_on} AS __as_on, date_diff('day', {when}, {as_on}) AS __age "
            f"FROM __base WHERE {when} IS NOT NULL)"
        ),
    ]
    message = (
        f"{lit(name + ' ')} || strftime({when}, '%d %b %Y') || ' is ' || CAST(__age AS VARCHAR) || "
        f"' days old (as on ' || strftime(__as_on, '%d %b %Y') || ')'"
    )
    sql = _sql(
        blocks,
        f"SELECT {_output('_row_key', group, amount, message, "''")}\nFROM __u\nWHERE __age > {days}",
    )
    shown = _plain(writer.form.get("days"))
    explanation = _with_filter(
        f"Flags rows whose {name} is more than {shown} days before {as_on_words}.", words
    )
    return sql, explanation, f"{name} older than {shown} days"[:200]


def _keyword(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    columns = writer.columns_of("columns")
    names = ", ".join(name for name, _ in columns)
    keywords = writer.company_list("words_list")
    typed = typed_values(writer.label("words"))
    if keywords is None and not typed:
        raise CheckProblem("Pick a Keywords list or type some words.")
    sources = []
    if keywords is not None:
        sources.append(f"SELECT CAST(word AS VARCHAR) AS word FROM {keywords[1]}")
    if typed:
        sources.append("SELECT unnest([" + ", ".join(lit(word) for word in typed) + "]) AS word")
    part = bool(writer.value("part"))

    def clean(expression: str) -> str:
        return f"trim(regexp_replace(lower(CAST({expression} AS VARCHAR)), {lit(r'[^\pL\pN]+')}, ' ', 'g'))"

    if part:
        tests = [
            f"contains(lower(CAST({on('b', sql)} AS VARCHAR)), lower(__w.word))"
            for _, sql in columns
        ]
    else:
        tests = [
            f"contains(' ' || {clean(on('b', sql))} || ' ', ' ' || {clean('__w.word')} || ' ')"
            for _, sql in columns
        ]
    word_test = "trim(coalesce(word, '')) <> ''"
    if not part:  # "-" or "%" is nothing once cleaned, and would match blank text
        word_test += f" AND {clean('word')} <> ''"
    blocks = [
        base,
        (
            f"__words AS (SELECT DISTINCT trim(word) AS word FROM ({' UNION ALL '.join(sources)}) "
            f"WHERE {word_test})"
        ),
        (
            "__found AS (SELECT b.*, (SELECT string_agg(DISTINCT __w.word, ', ' ORDER BY __w.word) "
            f"FROM __words __w WHERE {' OR '.join(tests)}) AS __hit FROM __base b)"
        ),
    ]
    message = f"'Found: ' || __hit || {lit(' in ' + names)}"
    sql = _sql(
        blocks,
        f"SELECT {_output('_row_key', group, amount, message, "''")}\nFROM __found\nWHERE __hit IS NOT NULL",
    )
    sources_words = []
    if keywords is not None:
        sources_words.append(f"a word of the list “{keywords[0].name}”")
    if typed:
        sources_words.append(", ".join(typed))
    how = "anywhere (even inside a word)" if part else "as a whole word"
    explanation = _with_filter(
        f"Flags rows where {names} contains {' or '.join(sources_words)}, {how}. "
        "Upper or lower case does not matter.",
        words,
    )
    return sql, explanation, f"Keywords in {names}"[:200]


MEASURE_SQL = {
    "sum": "sum({a})",
    "count": "count(*)",
    "avg": "avg({a})",
    "ratio": "sum({a}) / NULLIF(sum({b}), 0)",
    "margin": "(sum({a}) - sum({b})) / NULLIF(sum({a}), 0) * 100",
}


def _measure(writer: Writer) -> tuple[str, str]:
    """(the measure as an aggregate SQL, its words) for the measure boxes."""
    measure = writer.label("measure") or "sum"
    choices = dict(writer.field("measure").choices)
    if measure not in choices:
        raise CheckProblem("Measure: pick one of the choices.")
    column_a = writer.column("measure_a") if measure != "count" else None
    column_b = writer.column("measure_b") if measure in ("ratio", "margin") else None
    a_name = writer.label("measure_a")
    b_name = writer.label("measure_b") if column_b else ""
    sql = MEASURE_SQL[measure].format(a=column_a, b=column_b)
    words = {
        "sum": f"the total of {a_name}",
        "count": "the number of rows",
        "avg": f"the average of {a_name}",
        "ratio": f"{a_name} ÷ {b_name}",
        "margin": f"the margin % of {a_name} over {b_name}",
    }[measure]
    return sql, words


def _top(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    by = writer.column("by")
    by_name = writer.label("by")
    measure, measure_words = _measure(writer)
    mode = writer.label("mode") or "share"
    blocks = [
        base,
        (
            f"__g AS (SELECT coalesce(CAST({by} AS VARCHAR), '(blank)') AS __k, {measure} AS __m "
            "FROM __base GROUP BY 1)"
        ),
        (
            "__t AS (SELECT *, sum(__m) OVER () AS __total, "
            "__m / NULLIF(sum(__m) OVER (), 0) * 100 AS __share, "
            "row_number() OVER (ORDER BY __m DESC, __k) AS __rank FROM __g)"
        ),
    ]
    amount = "__m" if writer.label("measure") != "count" else "CAST(NULL AS DOUBLE)"
    share_text = f"{fmt('round(__share, 1)')} || '% of the total (' || {fmt('__m')} || ' of ' || {fmt('__total')} || ')'"
    if mode == "share":
        share = writer.number("share", required=True, low=0)
        shown = _plain(writer.form.get("share"))
        message = f"__k || ': ' || {share_text}"
        select = f"SELECT {_output('__k', '__k', amount, message, "''")}\nFROM __t\nWHERE __share > {share}"
        explanation = f"Flags any {by_name} whose share of {measure_words} is above {shown}%."
        short = f"{by_name} above {shown}% of the total"
    elif mode == "top":
        top_count = writer.number("n", required=True, low=1)
        together = writer.number("together", low=0)
        shown_n = _plain(writer.form.get("n"))
        blocks.append(
            f"__top AS (SELECT sum(__share) AS __together FROM __t WHERE __rank <= {top_count})"
        )
        message = (
            f"'Rank ' || CAST(__rank AS VARCHAR) || ': ' || __k || ', ' || {share_text} || "
            f"{lit('; the top ' + shown_n + ' together: ')} || {fmt('round(__together, 1)')} || '%'"
        )
        condition = f"__rank <= {top_count}" + (f" AND __together > {together}" if together else "")
        select = f"SELECT {_output('__k', '__k', amount, message, "''")}\nFROM __t, __top\nWHERE {condition}"
        explanation = f"Flags the top {shown_n} {by_name} values by {measure_words}"
        if together:
            explanation += f", when together they are above {_plain(writer.form.get('together'))}% of the total"
        explanation += "."
        short = f"Top {shown_n} {by_name}"
    else:
        raise CheckProblem("Flag: pick one of the choices.")
    return _sql(blocks, select), _with_filter(explanation, words), short[:200]


def _outlier(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    value = writer.column("value")
    value_name = writer.label("value")
    per = writer.column("per")
    sensitivity = writer.label("sensitivity") or "medium"
    if sensitivity not in SENSITIVITY:
        raise CheckProblem("Sensitivity: pick one of the choices.")
    direction = writer.label("direction") or "either"
    reach_factor = writer.setting("k", SENSITIVITY[sensitivity])
    per_sql = f"coalesce(CAST({per} AS VARCHAR), '(blank)')" if per else "''"
    blocks = [
        base,
        (
            f"__v AS (SELECT *, CAST({value} AS DOUBLE) AS __x, {per_sql} AS __g FROM __base "
            f"WHERE {value} IS NOT NULL)"
        ),
        (
            "__m AS (SELECT *, median(__x) OVER (PARTITION BY __g) AS __med, "
            "count(*) OVER (PARTITION BY __g) AS __n FROM __v)"
        ),
        (
            "__s AS (SELECT *, median(abs(__x - __med)) OVER (PARTITION BY __g) AS __mad, "
            "avg(abs(__x - __med)) OVER (PARTITION BY __g) AS __mean_dev FROM __m)"
        ),
        # the typical spread: from the median distance; when that is 0 (most values the
        # same), from the average distance instead
        (
            f"__r AS (SELECT *, CASE WHEN __mad > 0 THEN 1.4826 * __mad ELSE 1.2533 * __mean_dev END "
            f"* {reach_factor} AS __reach FROM __s)"
        ),
    ]
    test = {
        "either": "abs(__x - __med) > __reach",
        "above": "__x > __med + __reach",
        "below": "__x < __med - __reach",
    }.get(direction)
    if test is None:
        raise CheckProblem("Flag values: pick one of the choices.")
    where = f"__n >= {MIN_OUTLIER_ROWS} AND __reach > 0 AND {test}"
    in_group = " || CASE WHEN __g = '' THEN '' ELSE ' for ' || __g END" if per else ""
    message = (
        f"{lit(value_name + ' ')} || {fmt('__x')} || ' is outside the usual range ' || "
        f"{fmt('round(__med - __reach, 2)')} || ' to ' || {fmt('round(__med + __reach, 2)')}"
        f"{in_group} || ' (median ' || {fmt('__med')} || ')'"
    )
    group_sql = "__g" if per else group
    sql = _sql(
        blocks,
        f"SELECT {_output('_row_key', group_sql, amount, message, "''")}\nFROM __r\nWHERE {where}",
    )
    per_words = f" per {writer.label('per')}" if per else ""
    side = {"either": "far above or below", "above": "far above", "below": "far below"}[direction]
    explanation = _with_filter(
        f"Works out the normal range of {value_name}{per_words} from the median and the typical "
        f"spread, and flags values {side} it (sensitivity {sensitivity}). Groups with fewer than "
        f"{MIN_OUTLIER_ROWS} rows are skipped.",
        words,
    )
    return sql, explanation, f"Unusual {value_name}{per_words}"[:200]


TREND_PERIODS = {
    # (period start from a date, one step, label, words)
    "month": (
        "CAST(date_trunc('month', {0}) AS DATE)",
        "INTERVAL 1 MONTH",
        "strftime(__p, '%b %Y')",
        "month",
    ),
    "quarter": (
        "CAST(date_trunc('quarter', {0}) AS DATE)",
        "INTERVAL 3 MONTH",
        "strftime(__p, '%b') || '–' || strftime(__p + INTERVAL 2 MONTH, '%b %Y')",
        "quarter",
    ),
    "fy": (
        "make_date(year({0}) - CASE WHEN month({0}) < 4 THEN 1 ELSE 0 END, 4, 1)",
        "INTERVAL 1 YEAR",
        "'FY ' || CAST(year(__p) AS VARCHAR) || '-' || right(CAST(year(__p) + 1 AS VARCHAR), 2)",
        "financial year",
    ),
    "year": ("make_date(year({0}), 1, 1)", "INTERVAL 1 YEAR", "strftime(__p, '%Y')", "year"),
}


def _too_long(writer: Writer) -> str:
    name = writer.label("date")
    return (
        f"The dates in {name} span more than {MAX_TREND_MONTHS // 12} years, maybe because of a "
        f"wrong date such as 1900-01-01. Add a test under “Only rows where”, e.g. {name} "
        "between two dates."
    )


def _trend(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    by = writer.column("by")
    by_name = writer.label("by")
    when = writer.column("date")
    period = writer.label("period") or "month"
    if period not in TREND_PERIODS:
        raise CheckProblem("Period: pick one of the choices.")
    start, step, label, period_words = TREND_PERIODS[period]
    measure, measure_words = _measure(writer)
    zero_fill = writer.label("measure") in ("", "sum", "count")
    group_sql = f"coalesce(CAST({by} AS VARCHAR), '(blank)')" if by else "''"
    filled = "coalesce(a.__m, 0)" if zero_fill else "a.__m"
    blocks = [
        base,
        (
            f"__agg AS (SELECT {group_sql} AS __g, {start.format(when)} AS __p, {measure} AS __m "
            f"FROM __base WHERE {when} IS NOT NULL GROUP BY 1, 2)"
        ),
        # one wrong date (e.g. 1900) would make a huge grid of empty periods: stop with a message
        (
            f"__span AS (SELECT min(__p) AS __first, CASE WHEN date_diff('month', min(__p), "
            f"max(__p)) > {MAX_TREND_MONTHS} THEN error({lit(_too_long(writer))}) "
            "ELSE max(__p) END AS __last FROM __agg)"
        ),
        (
            "__periods AS (SELECT CAST(unnest(generate_series(CAST(__first AS TIMESTAMP), "
            f"CAST(__last AS TIMESTAMP), {step})) AS DATE) AS __p FROM __span)"
        ),
        "__groups AS (SELECT DISTINCT __g FROM __agg)",
        (
            f"__grid AS (SELECT g.__g, p.__p, {filled} AS __m FROM __groups g CROSS JOIN __periods p "
            "LEFT JOIN __agg a ON a.__g = g.__g AND a.__p = p.__p)"
        ),
    ]
    compare = writer.label("compare") or "previous"
    row_id = f"CASE WHEN __g = '' THEN '' ELSE __g || ' · ' END || {label}"
    amount = "__m" if writer.label("measure") in ("", "sum") else "CAST(NULL AS DOUBLE)"
    lead = f"{_group_label('__g')} || {label} || ': '"
    per = f" per {by_name}" if by else ""
    if compare == "runs":
        runs = _number(writer.form.get("runs"))
        if runs is None or not 2 <= runs <= MAX_RUNS or runs != int(runs):
            raise CheckProblem(f"Periods in a row: type a whole number from 2 to {MAX_RUNS}.")
        runs = int(runs)
        way = writer.label("way") or "falling"
        if way not in ("falling", "rising"):
            raise CheckProblem("Flag when it is: pick falling or rising.")
        lags = ", ".join(
            f"lag(__m, {n}) OVER (PARTITION BY __g ORDER BY __p) AS __l{n}"
            for n in range(1, runs + 1)
        )
        blocks.append(f"__runs AS (SELECT *, {lags} FROM __grid)")
        sign = "<" if way == "falling" else ">"
        chain = ["__m"] + [f"__l{n}" for n in range(1, runs + 1)]
        condition = " AND ".join(
            f"{newer} {sign} {older}" for newer, older in itertools.pairwise(chain)
        )
        steps = " || ' → ' || ".join(fmt(f"round({name}, 2)") for name in reversed(chain))
        message = f"{lead} || {lit(f'{way} {runs} {period_words}s in a row: ')} || {steps}"
        select = f"SELECT {_output(row_id, '__g', amount, message, "''")}\nFROM __runs\nWHERE {condition}"
        explanation = (
            f"Works out {measure_words}{per} for each {period_words} and flags a {period_words} "
            f"when it has been {way} {runs} {period_words}s in a row."
        )
        short = f"{measure_words.capitalize()} {way} {runs} {period_words}s in a row"
        return _sql(blocks, select), _with_filter(explanation, words), short[:200]
    if compare == "previous":
        blocks.append(
            "__cmp AS (SELECT c.*, p.__m AS __expected FROM __grid c LEFT JOIN __grid p "
            f"ON p.__g = c.__g AND p.__p = CAST(c.__p - {step} AS DATE))"
        )
        against = f"the {period_words} before"
    elif compare == "last_year":
        blocks.append(
            "__cmp AS (SELECT c.*, p.__m AS __expected FROM __grid c LEFT JOIN __grid p "
            "ON p.__g = c.__g AND p.__p = CAST(c.__p - INTERVAL 1 YEAR AS DATE))"
        )
        against = f"the same {period_words} last year"
    elif compare == "budget":
        if writer.other is None:
            raise CheckProblem("Budget data: pick a loaded dataset.")
        budget_group = writer.column("budget_group", source="other")
        if bool(budget_group) != bool(by):
            raise CheckProblem(
                "Pick both Group by and the budget's group column, or leave both empty."
            )
        budget_date = writer.column("budget_date", required=True, source="other")
        budget_value = writer.column("budget_value", required=True, source="other")
        budget_key = (
            f"coalesce(CAST({budget_group} AS VARCHAR), '(blank)')" if budget_group else "''"
        )
        blocks.append(
            f"__budget AS (SELECT {budget_key} AS __g, {start.format(budget_date)} AS __p, "
            f"sum({budget_value}) AS __b FROM {writer.source(writer.other)} "
            f"WHERE {budget_date} IS NOT NULL GROUP BY 1, 2)"
        )
        blocks.append(
            "__cmp AS (SELECT c.*, b.__b AS __expected FROM __grid c JOIN __budget b "
            "ON lower(trim(c.__g)) = lower(trim(b.__g)) AND c.__p = b.__p)"
        )
        against = f"the budget in {writer.other.name}"
    else:
        raise CheckProblem("Compare with: pick one of the choices.")
    blocks.append(
        "__diffs AS (SELECT *, __m - __expected AS __diff, CASE WHEN __expected <> 0 "
        "THEN (__m - __expected) / abs(__expected) * 100 END AS __pct FROM __cmp)"
    )
    condition, rule_words = _thresholds(writer, "__diff", "__pct")
    short_against = {"previous": "before", "last_year": "last year", "budget": "budget"}[compare]
    message = (
        f"{lead} || {fmt('round(__m, 2)')} || {lit(' vs ' + short_against + ' ')} || "
        f"{fmt('round(__expected, 2)')} || CASE WHEN __pct IS NULL THEN '' ELSE ' (' || "
        f"{fmt('round(__pct, 1)')} || '%)' END"
    )
    select = (
        f"SELECT {_output(row_id, '__g', amount, message, "''")}\nFROM __diffs\n"
        f"WHERE __m IS NOT NULL AND __expected IS NOT NULL AND {condition}"
    )
    explanation = (
        f"Works out {measure_words}{per} for each {period_words} and flags a {period_words} that "
        f"is {rule_words} {against}."
    )
    if zero_fill:
        explanation += f" A {period_words} with no rows counts as 0."
    short = f"{measure_words.capitalize()} {rule_words} {against}"
    return _sql(blocks, select), _with_filter(explanation, words), short[:200]


def loose_text(expression: str) -> str:
    """A value as text with case and spaces ignored: "ABC 1" → "abc1"."""
    return f"lower(regexp_replace(CAST({expression} AS VARCHAR), '\\s+', '', 'g'))"


def _at_least(writer: Writer, amount: str) -> tuple[str, str]:
    """(the condition, its words) for the optional "Amount at least" box."""
    at_least = writer.number("at_least", low=0)
    if at_least is None:
        return "TRUE", ""
    if amount == "CAST(NULL AS DOUBLE)":
        raise CheckProblem("Amount at least: also pick the column under “Amount at stake”.")
    return f"{amount} >= {at_least}", f" of at least {_plain(writer.form.get('at_least'))}"


def _amount_text(amount: str) -> str:
    """ ", 3,10,000" after a message when there is an amount ('' otherwise)."""
    if amount == "CAST(NULL AS DOUBLE)":
        return "''"
    return f"CASE WHEN {amount} IS NULL THEN '' ELSE ', ' || {fmt(amount)} END"


def _new_value(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    value, when = writer.column("value"), writer.column("date")
    value_name = writer.label("value")
    days = writer.number("days", required=True, low=1)
    big, big_words = _at_least(writer, amount)
    if writer.label("since"):
        since_date = _parse_date(writer, "since")
        since = f"CAST({writer.setting('since', since_date.isoformat())} AS DATE)"
        since_words = f"first seen on or after {since_date:%d %b %Y}"
    else:
        since = "CAST(date_trunc('month', (SELECT min(__d) FROM __u)) + INTERVAL 1 MONTH AS DATE)"
        since_words = "first seen after the data's first month"
    blocks = [
        base,
        (
            f"__u AS (SELECT *, {loose_text(value)} AS __k, trim(CAST({value} AS VARCHAR)) AS __name, "
            f"{when} AS __d FROM __base WHERE NOT {blank(value)} AND {when} IS NOT NULL)"
        ),
        "__f AS (SELECT *, min(__d) OVER (PARTITION BY __k) AS __first FROM __u)",
    ]
    message = (
        f"__name || ': new, first seen '|| strftime(__first, '%d %b %Y') || "
        f"', this row on day ' || CAST(date_diff('day', __first, __d) + 1 AS VARCHAR) || "
        f"{_amount_text(amount)}"
    )
    condition = f"__first >= {since} AND date_diff('day', __first, __d) < {days} AND {big}"
    group_sql = group if group != "''" else "__name"
    sql = _sql(
        blocks,
        f"SELECT {_output('_row_key', group_sql, amount, message, "''")}\nFROM __f\nWHERE {condition}",
    )
    shown = _plain(writer.form.get("days"))
    explanation = _with_filter(
        f"Flags rows{big_words} in the first {shown} days of each {value_name} value, for values "
        f"{since_words}.",
        words,
    )
    return sql, explanation, f"New {value_name}"[:200]


def _quiet(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    value, when = writer.column("value"), writer.column("date")
    value_name = writer.label("value")
    months = writer.number("months", required=True, low=1)
    if not float(_number(writer.form.get("months"))).is_integer():
        raise CheckProblem("Quiet for … months: type a whole number, e.g. 6.")
    big, big_words = _at_least(writer, amount)
    blocks = [
        base,
        (
            f"__u AS (SELECT *, {loose_text(value)} AS __k, trim(CAST({value} AS VARCHAR)) AS __name, "
            f"{when} AS __d FROM __base WHERE NOT {blank(value)} AND {when} IS NOT NULL)"
        ),
        "__p AS (SELECT *, lag(__d) OVER (PARTITION BY __k ORDER BY __d, _row_key) AS __prev FROM __u)",
    ]
    message = (
        "__name || ': nothing for ' || CAST(date_diff('month', __prev, __d) AS VARCHAR) || "
        "' months (last on ' || strftime(__prev, '%d %b %Y') || '), then ' || "
        f"strftime(__d, '%d %b %Y') || {_amount_text(amount)}"
    )
    condition = (
        f"__prev IS NOT NULL AND __d >= __prev + to_months(CAST({months} AS INTEGER)) AND {big}"
    )
    group_sql = group if group != "''" else "__name"
    sql = _sql(
        blocks,
        f"SELECT {_output('_row_key', group_sql, amount, message, "''")}\nFROM __p\nWHERE {condition}",
    )
    shown = _plain(writer.form.get("months"))
    explanation = _with_filter(
        f"Flags the first row{big_words} of a {value_name} after it had no rows for at least "
        f"{shown} months.",
        words,
    )
    return sql, explanation, f"{value_name} active after {shown} quiet months"[:200]


def _opposite(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, _ = writer.group_and_amount()
    match = writer.columns_of("match")
    value = writer.column("value")
    value_name = writer.label("value")
    how = writer.label("how") or "sign"
    within = writer.number("within_amount", required=True, low=0)
    names = " + ".join(name for name, _ in match)
    joined = [f"{on('a', sql)} = {on('b', sql)}" for _, sql in match]
    joined.append("a._row_key <> b._row_key")
    if how == "sign":
        joined.append(f"a.__v * b.__v < 0 AND abs(a.__v + b.__v) <= {within}")
        how_words = f"{value_name} cancels out (e.g. 5,000 and −5,000)"
    elif how == "type":
        kind = writer.column("type", required=True)
        type_name = writer.label("type")
        joined.append(
            f"NOT {blank(on('a', kind))} AND NOT {blank(on('b', kind))} AND "
            f"{loose_text(on('a', kind))} <> {loose_text(on('b', kind))} AND "
            f"abs(a.__v - b.__v) <= {within}"
        )
        how_words = f"{value_name} is the same and {type_name} differs"
    else:
        raise CheckProblem("Opposite means: pick one of the choices.")
    when = writer.column("date")
    if when is not None:
        days = writer.number("days", required=True, low=0)
        joined.append(f"abs(date_diff('day', {on('a', when)}, {on('b', when)})) <= {days}")
        gap = f"date_diff('day', {on('a', when)}, {on('b', when)})"
        later = (
            f"CASE WHEN {gap} = 0 THEN 'same day' WHEN {gap} > 0 THEN CAST({gap} AS VARCHAR) || "
            f"' days later' ELSE CAST(-{gap} AS VARCHAR) || ' days earlier' END"
        )
        other = f"b._row_key || ' (' || {later} || ')'"
        day_words = f" within {_plain(writer.form.get('days'))} days"
    else:
        other, day_words = "b._row_key", ""
    if _number(writer.form.get("within_amount")):
        how_words += f" (within ±{_plain(writer.form.get('within_amount'))})"
    not_blank = " AND ".join(f"NOT {blank(sql)}" for _, sql in match)
    shown = SAME_AS_SHOWN
    blocks = [
        base,
        (
            f"__kept AS (SELECT *, CAST({value} AS DOUBLE) AS __v FROM __base "
            f"WHERE {not_blank} AND {value} IS NOT NULL AND {value} <> 0)"
        ),
        (
            f"__pairs AS (SELECT a._row_key AS __id, b._row_key AS __other_key, {other} AS __other "
            f"FROM __kept a JOIN __kept b ON {' AND '.join(joined)})"
        ),
        (
            "__found AS (SELECT __id, count(*) AS __n, list(__other ORDER BY "
            "TRY_CAST(__other_key AS BIGINT), __other_key) AS __rows FROM __pairs GROUP BY __id)"
        ),
        "__keyed AS (SELECT k.*, f.__n, f.__rows FROM __kept k JOIN __found f ON k._row_key = f.__id)",
    ]
    message = (
        "'Opposite of row ' || array_to_string(list_slice(__rows, 1, "
        f"{shown}), ', ') || CASE WHEN __n > {shown} THEN ' …' ELSE '' END"
    )
    details = " || ' | ' || ".join(f"{lit(name + ': ')} || {text_of(sql)}" for name, sql in match)
    sql = _sql(
        blocks,
        f"SELECT {_output('_row_key', group, 'abs(__v)', message, details)}\nFROM __keyed",
    )
    explanation = _with_filter(
        f"Flags pairs of rows with the same {names} where {how_words}{day_words}. Both rows of "
        "a pair are flagged.",
        words,
    )
    return sql, explanation, f"Opposite entries per {names}"[:200]


def _two_columns(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    first, second = writer.column("column_a"), writer.column("column_b")
    first_name, second_name = writer.label("column_a"), writer.label("column_b")
    if first_name == second_name:
        raise CheckProblem("And column: pick a different column.")
    loose = bool(writer.value("loose"))
    kinds = {kind_class(c.kind) for c in writer.main_columns if c.name in (first_name, second_name)}

    def key(expression: str) -> str:
        if kinds == {"number"}:  # 100 and 100.0 are the same number
            return f"CAST({expression} AS DOUBLE)"
        return loose_text(expression) if loose else f"CAST({expression} AS VARCHAR)"

    test = writer.label("test") or "same"
    both = f"NOT {blank(first)} AND NOT {blank(second)}"
    if test == "same":
        condition = f"{both} AND {key(first)} = {key(second)}"
        message = f"{lit(first_name + ' and ' + second_name + ' are both ')} || {text_of(first)}"
        what, short = "the same", f"{first_name} = {second_name}"
    elif test == "different":
        condition = f"{both} AND {key(first)} <> {key(second)}"
        message = (
            f"{lit(first_name + ' ')} || {text_of(first)} || {lit(' ≠ ' + second_name + ' ')} || "
            f"{text_of(second)}"
        )
        what, short = "different", f"{first_name} ≠ {second_name}"
    else:
        raise CheckProblem("Flag when they are: pick one of the choices.")
    sql = _sql(
        [base],
        f"SELECT {_output('_row_key', group, amount, message, "''")}\nFROM __base\nWHERE {condition}",
    )
    case = " Case and spaces are ignored." if loose else ""
    explanation = _with_filter(
        f"Flags rows where {first_name} and {second_name} are {what}. Rows where either is blank "
        f"are skipped.{case}",
        words,
    )
    return sql, explanation, short[:200]


def _owners(column: str) -> str:
    """The first few different owners of a value, joined: "Acme, Beta …"."""
    return (
        f"array_to_string(list_slice(list(DISTINCT {column} ORDER BY {column}) "
        f"FILTER (WHERE {column} IS NOT NULL), 1, {SHARED_SHOWN}), ', ') || "
        f"CASE WHEN count(DISTINCT {column}) > {SHARED_SHOWN} THEN ' …' ELSE '' END"
    )


def _owner_rows(shared: str, owner: str, side: int, source: str) -> str:
    """The rows of one dataset as (shared value, owner, which dataset)."""
    return (
        f"SELECT {loose_text(shared)} AS __k, trim(CAST({shared} AS VARCHAR)) AS __shown, "
        f"trim(CAST({owner} AS VARCHAR)) AS __o, {loose_text(owner)} AS __ok, {side} AS __src "
        f"FROM {source} WHERE NOT {blank(shared)} AND NOT {blank(owner)}"
    )


def _shared(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    shared, owner = writer.column("shared"), writer.column("owner")
    shared_name, owner_name = writer.label("shared"), writer.label("owner")
    other = writer.other
    if other is None:
        blocks = [base, f"__rows AS ({_owner_rows(shared, owner, 1, '__base')})"]
        message = (
            f"min(__shown) || ' is used by ' || CAST(count(DISTINCT __ok) AS VARCHAR) || "
            f"{lit(' ' + owner_name + ' values: ')} || {_owners('__o')}"
        )
        having = "count(DISTINCT __ok) > 1"
        explanation = (
            f"Flags each {shared_name} used by two or more different {owner_name} values. "
            "Case and spaces are ignored."
        )
        short = f"{shared_name} shared by {owner_name}"
    else:
        other_shared = writer.column("other_shared", required=True)
        other_owner = writer.column("other_owner", required=True)
        mine_rows = _owner_rows(shared, owner, 1, "__base")
        other_rows = _owner_rows(other_shared, other_owner, 2, writer.source(other))
        blocks = [base, f"__rows AS ({mine_rows} UNION ALL {other_rows})"]
        mine = "CASE WHEN __src = 1 THEN __o END"
        theirs = "CASE WHEN __src = 2 THEN __o END"
        message = (
            f"min(__shown) || ': ' || {_owners(mine)} || {lit(' (' + writer.main.name + ') ↔ ')} "
            f"|| {_owners(theirs)} || {lit(' (' + other.name + ')')}"
        )
        having = "count(DISTINCT __src) = 2"
        explanation = (
            f"Flags each {shared_name} found both in {writer.main.name} and in {other.name} "
            f"({writer.label('other_shared')}), naming the owners on each side. Case and spaces "
            "are ignored."
        )
        short = f"{shared_name} also in {other.name}"
    # one shown name per owner, so "Acme" and "ACME" are counted and listed once
    blocks.append(
        "__all AS (SELECT __k, __ok, __src, min(__o) AS __o, min(__shown) AS __shown "
        "FROM __rows GROUP BY __k, __ok, __src)"
    )
    select = (
        f"SELECT {_output('min(__shown)', 'min(__shown)', 'CAST(NULL AS DOUBLE)', message, "''")}"
        f"\nFROM __all\nGROUP BY __k\nHAVING {having}"
    )
    return _sql(blocks, select), _with_filter(explanation, words), short[:200]


def _fuzzy(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    name = writer.column("name")
    name_label = writer.label("name")
    similarity = writer.number("similarity", required=True, low=50)
    if _number(writer.form.get("similarity")) > 100:
        raise CheckProblem("At least … % alike: type 100 or less.")
    # cleaned the same way as the names (letters and digits only), then word by word, so
    # "Pvt. Ltd" ignores both words and "société" works too
    ignored = list(
        dict.fromkeys(
            word
            for typed in typed_values(writer.label("ignore"))
            for word in re.sub(r"[\W_]+", " ", typed.lower()).split()
        )
    )

    def clean(expression: str) -> str:
        words_of = (
            f"string_split(trim(regexp_replace(lower(CAST({expression} AS VARCHAR)), "
            f"{lit(r'[^\pL\pN]+')}, ' ', 'g')), ' ')"
        )
        if ignored:
            skip = "[" + ", ".join(lit(word) for word in ignored) + "]"
            words_of = f"list_filter({words_of}, lambda __word: NOT list_contains({skip}, __word))"
        # long texts are cut: comparing letter by letter costs length × length per pair
        return f"left(array_to_string({words_of}, ' '), {MAX_FUZZY_LETTERS})"

    def names_of(expression: str, source: str) -> str:
        return (
            f"SELECT DISTINCT trim(CAST({expression} AS VARCHAR)) AS __raw, {clean(expression)} AS __c "
            f"FROM {source} WHERE NOT {blank(expression)}"
        )

    other = writer.other
    too_many = lit(
        f"More than {MAX_FUZZY_NAMES:,} different names to compare. Add a test under “Only rows "
        "where” to check fewer."
    )
    blocks = [base, f"__a AS ({names_of(name, '__base')})"]
    if other is None:
        right, pair = "__a", "a.__raw < b.__raw"
        where_words = f"different {name_label} values"
        short = f"Similar {name_label} values"
    else:
        other_name = writer.column("other_name", required=True)
        blocks.append(f"__b AS ({names_of(other_name, writer.source(other))})")
        right, pair = "__b", "TRUE"
        where_words = (
            f"{name_label} values and {writer.label('other_name')} values in {other.name} "
            "(the very same name counts too)"
        )
        short = f"{name_label} like {other.name}"
    blocks += [
        (
            f"__count AS (SELECT CASE WHEN (SELECT count(*) FROM __a) + "
            f"{'0' if other is None else '(SELECT count(*) FROM __b)'} > {MAX_FUZZY_NAMES} "
            f"THEN error({too_many}) ELSE 1 END AS __ok)"
        ),
        (
            "__l AS (SELECT __raw, __c FROM __a, __count "
            f"WHERE __ok = 1 AND length(__c) >= {MIN_FUZZY_LETTERS})"
        ),
        f"__r AS (SELECT * FROM {right} WHERE length(__c) >= {MIN_FUZZY_LETTERS})",
        (
            "__pairs AS (SELECT a.__raw AS __one, b.__raw AS __two, "
            "1 - levenshtein(a.__c, b.__c) / greatest(length(a.__c), length(b.__c)) AS __alike "
            f"FROM __l a JOIN __r b ON {pair} "
            # a quick test first: names of very different lengths can't be alike enough
            f"AND abs(length(a.__c) - length(b.__c)) <= greatest(length(a.__c), length(b.__c)) "
            f"* (1 - {similarity} / 100))"
        ),
    ]
    message = (
        "__one || ' ↔ ' || __two || ': ' || CAST(round(__alike * 100) AS INTEGER) || '% alike'"
    )
    select = (
        f"SELECT {_output("__one || ' ↔ ' || __two", '__one', 'CAST(NULL AS DOUBLE)', message, "''")}"
        f"\nFROM __pairs\nWHERE __alike >= {similarity} / 100"
    )
    ignore_words = f" The words {', '.join(ignored)} are ignored." if ignored else ""
    explanation = _with_filter(
        f"Flags pairs of {where_words} that are at least {_plain(writer.form.get('similarity'))}% "
        f"alike (the share of letters that are the same). Case, punctuation and spaces are "
        f"ignored, names under {MIN_FUZZY_LETTERS} letters are skipped and only the first "
        f"{MAX_FUZZY_LETTERS} letters of longer ones are compared.{ignore_words}",
        words,
    )
    return _sql(blocks, select), explanation, short[:200]


# ---------- Wrong calculation (phase 13c) ----------

KIND_WORDS = {"number": "a number", "text": "text", "date": "a date", "yes/no": "yes/no"}
KIND_OF_COLUMN = {"number": "number", "text": "text", "date": "date"}
ISBLANK_REF = re.compile(r"ISBLANK\s*\(\s*\[((?:[^\]]|\]\])+)\]\s*\)", re.IGNORECASE)


def expected_label(writer: Writer, text: str) -> str:
    """How the expected value is named in messages: a saved field's name ([Gross], or its
    formula typed in), else the formula without brackets, cut to about 60 characters."""
    squashed = " ".join(text.split())
    lookup = {name.casefold(): name for name in writer.calcs}
    whole = FIELD_REF.fullmatch(squashed)
    if whole and (found := lookup.get(whole.group(1).replace("]]", "]").casefold())):
        return found
    for calc in writer.calcs.values():
        if " ".join(calc.formula.split()) == squashed:
            return calc.name
    plain = FIELD_REF.sub(lambda match: match.group(1).replace("]]", "]"), squashed)
    return plain if len(plain) <= 60 else plain[:59].rstrip() + "…"


def _blank_tested(writer: Writer, text: str) -> set[str]:
    """Real columns the formula tests with ISBLANK([…]), itself or through the calculated
    fields it uses. They stay blank, so "Treat blanks as 0" doesn't change what ISBLANK sees."""
    columns = {column.name.casefold(): column.name for column in writer.main.columns}
    calcs = {name.casefold(): calc for name, calc in writer.calcs.items()}
    tested, seen, waiting = set(), set(), [text]
    while waiting:
        formula = waiting.pop()
        for typed in ISBLANK_REF.findall(formula):
            key = typed.replace("]]", "]").casefold()
            if key in columns:
                tested.add(columns[key])
            elif key in calcs:
                tested |= calcs[key].columns
        for typed in FIELD_REF.findall(formula):
            key = typed.replace("]]", "]").casefold()
            if key in calcs and key not in seen:
                seen.add(key)
                waiting.append(calcs[key].formula)
    return tested


def _blank_swaps(writer: Writer, compiled, text: str, kind: str, blanks: bool) -> list[str]:
    """With "Treat blanks as 0 / empty": the formula's number (or text) columns as 0 (or
    empty text) when blank, e.g. coalesce("Tax", 0) AS "Tax". Columns ISBLANK tests stay."""
    if not blanks or kind not in ("number", "text"):
        return []
    kinds = {column.name: kind_class(column.kind) for column in writer.main.columns}
    tested = _blank_tested(writer, text)
    empty = "0" if kind == "number" else "''"
    return [
        f"coalesce({quote(name)}, {empty}) AS {quote(name)}"
        for name in sorted(compiled.columns)
        if kinds.get(name) == kind and name not in tested
    ]


def _blanks_block(writer: Writer, compiled, text: str, kind: str, blanks: bool) -> str:
    """The rows the formula reads (__in), with blanks swapped as _blank_swaps says."""
    swapped = _blank_swaps(writer, compiled, text, kind, blanks)
    if not swapped:
        return "__in AS (SELECT * FROM __base)"
    return f"__in AS (SELECT * REPLACE ({', '.join(swapped)}) FROM __base)"


def _blanks_ticked(writer: Writer, kind: str) -> bool:
    if kind == "number":
        return bool(writer.value("blanks"))
    return kind == "text" and bool(writer.value("blanks_text"))


def _shown_text(expression: str) -> str:
    return (
        f"CASE WHEN {blank(expression)} THEN '(blank)' "
        f"ELSE '“' || trim(CAST({expression} AS VARCHAR)) || '”' END"
    )


def _shown_date(expression: str) -> str:
    return f"coalesce(strftime({expression}, '%d %b %Y'), '(blank)')"


def check_save_name(writer: Writer, text: str) -> None:
    """ "Also save as a calculated field": the name must be free (or the same field already)."""
    if not writer.value("save_field"):
        return
    name = " ".join(str(writer.value("save_name") or "").split())
    if not name:
        logger.info("Wrong calculation: save as a field ticked without a name")
        raise CheckProblem("Also save as a calculated field: type a name, e.g. Expected total.")
    same = next(
        (
            calc
            for calc in writer.main.calculated
            if calc.name.casefold() == name.casefold()
            and " ".join(calc.formula.split()) == " ".join(text.split())
        ),
        None,
    )
    if same is None and (problem := querying.field_name_error(writer.main, name)):
        logger.info("Wrong calculation: field name refused: %s", problem)
        raise CheckProblem(f"Also save as a calculated field: {problem}")


def expected_formula(writer: Writer) -> tuple[str, str, object, str]:
    """(column kind, column name, compiled formula, formula text): the formula must give
    the same kind of value as the column."""
    name = writer.label("check_column")
    writer.column("check_column")
    kind = KIND_OF_COLUMN.get(writer.picked_kind("check_column"))
    if kind is None:
        logger.info("Wrong calculation refused a yes/no column")
        raise CheckProblem(
            f"Column to check: “{name}” is yes/no. Pick a number, text or date column."
        )
    text, compiled = writer.formula("expected")
    if compiled.kind != kind:
        logger.info("Check formula refused: it gives %s, the column is %s", compiled.kind, kind)
        raise CheckProblem(
            f"“{name}” is {KIND_WORDS[kind]}, but this formula gives "
            f"{KIND_WORDS.get(compiled.kind, compiled.kind)}. Change the formula or the column."
        )
    return kind, name, compiled, text


def _calculation(writer: Writer) -> tuple[str, str, str]:
    base, words = writer.base()
    group, amount = writer.group_and_amount()
    kind, name, compiled, text = expected_formula(writer)
    check_save_name(writer, text)
    label = expected_label(writer, text)
    actual = on("src", quote(name))
    expected = f"({compiled.sql})"
    said = f"{name} is "
    but = f" but {label} = "
    if kind == "number":
        blanks = _blanks_ticked(writer, kind)
        allowed = writer.number("allowed", low=0)
        pct = writer.number("allowed_pct", low=0)
        actual_sql = f"CAST({actual} AS DOUBLE)"
        if blanks:
            actual_sql = f"coalesce({actual_sql}, 0)"
        calc = (
            f"__calc AS (SELECT src.*, {actual_sql} AS __actual, CAST({expected} AS DOUBLE) "
            "AS __expected FROM __in AS src)"
        )
        # the difference to 2 decimals, as the message shows it: never flagged "off by 0"
        diff = "round(abs(__actual - __expected), 2)"
        tests = []
        if allowed is not None:
            tests.append(f"{diff} > {allowed}")
        if pct is not None:
            tests.append(f"{diff} > abs(__expected) * {pct} / 100")
        condition = " AND ".join(
            ["__actual IS NOT NULL", "__expected IS NOT NULL"] + (tests or [f"{diff} > 0"])
        )
        message = (
            f"{lit(said)} || {fmt('__actual')} || {lit(but)} || {fmt('__expected')} || "
            f"' (off by ' || {fmt(diff)} || ')'"
        )
        details = f"'Expected ' || {fmt('__expected')} || ', difference ' || {fmt(diff)}"
        if amount == "CAST(NULL AS DOUBLE)":
            amount = diff
        limits = []
        if allowed is not None:
            limits.append(f"{_plain(writer.value('allowed'))}")
        if pct is not None:
            limits.append(f"{_plain(writer.value('allowed_pct'))}%")
        fine = (
            f" Off by up to {' and up to '.join(limits)} is fine."
            if limits
            else " It must match exactly."
        )
        blank_words = " Blanks count as 0." if blanks else " Rows with a blank are skipped."
    elif kind == "text":
        blanks = _blanks_ticked(writer, kind)
        calc = (
            f"__calc AS (SELECT src.*, CAST({actual} AS VARCHAR) AS __actual, "
            f"CAST({expected} AS VARCHAR) AS __expected FROM __in AS src)"
        )
        mine, theirs = "lower(trim(__actual))", "lower(trim(__expected))"
        if blanks:
            condition = f"coalesce({mine}, '') <> coalesce({theirs}, '')"
        else:
            condition = (
                f"NOT {blank('__actual')} AND NOT {blank('__expected')} AND {mine} <> {theirs}"
            )
        message = (
            f"{lit(said)} || {_shown_text('__actual')} || {lit(but)} || {_shown_text('__expected')}"
        )
        details = f"'Expected ' || {_shown_text('__expected')}"
        fine = " Capitals and spaces at the ends are ignored."
        blank_words = " Blanks count as empty." if blanks else " Rows with a blank are skipped."
    else:  # date
        blanks = False
        days = writer.number("allowed_days", low=0)
        calc = (
            f"__calc AS (SELECT src.*, TRY_CAST({actual} AS DATE) AS __actual, "
            f"CAST({expected} AS DATE) AS __expected FROM __in AS src)"
        )
        gap = "abs(date_diff('day', __expected, __actual))"
        condition = f"__expected IS NOT NULL AND (__actual IS NULL OR {gap} > {days or 0})"
        off = (
            f"' (off by ' || CAST({gap} AS VARCHAR) || "
            f"CASE WHEN {gap} = 1 THEN ' day)' ELSE ' days)' END"
        )
        message = (
            f"{lit(said)} || {_shown_date('__actual')} || {lit(but)} || "
            f"{_shown_date('__expected')} || CASE WHEN __actual IS NULL THEN '' ELSE {off} END"
        )
        details = f"'Expected ' || {_shown_date('__expected')}"
        shown_days = _plain(writer.value("allowed_days") or 0)
        fine = (
            f" Off by up to {shown_days} days is fine."
            if days is not None and writer.value("allowed_days") not in (0, "0")
            else " It must be the same day."
        )
        blank_words = " A blank date is flagged when the expected date is known."
    sql = _sql(
        [base, _blanks_block(writer, compiled, text, kind, blanks), calc],
        f"SELECT {_output('_row_key', group, amount, message, details)}\nFROM __calc\n"
        f"WHERE {condition}",
    )
    said_as = f"{label} ({text})" if label in writer.calcs else label  # a field: its formula too
    explanation = _with_filter(
        f"Flags rows where {name} is not {said_as}.{fine}{blank_words}", words
    )
    return sql, explanation, f"{name} ≠ {label}"[:200]


def try_expected(workspace, check: Check, form: dict) -> dict:
    """The formula box's live check: {"ok", "kind", "examples"} from the first rows, or a
    CheckProblem. With a column picked, the formula must give the same kind of value."""
    writer = Writer(workspace, check, form)
    if form.get("check_column"):
        kind, _, compiled, text = expected_formula(writer)
    else:
        text, compiled = writer.formula("expected")
        kind = compiled.kind
    rows = f"(SELECT * FROM {quote(writer.main.table_name)} LIMIT 200)"
    if swapped := _blank_swaps(writer, compiled, text, kind, _blanks_ticked(writer, kind)):
        rows = f"(SELECT * REPLACE ({', '.join(swapped)}) FROM {rows})"
    sql = (
        f"SELECT DISTINCT {compiled.sql} AS value FROM {rows} AS src "
        "WHERE value IS NOT NULL LIMIT 3"
    )
    try:
        records = workspace.connection.execute(sql).fetchall()
    except duckdb.Error as error:
        logger.info("Check formula failed on the data: %s", error)
        raise CheckProblem(
            f"This formula can't be worked out on your data ({str(error).splitlines()[0][:160]})."
        ) from error
    kind = querying._profile_kind(compiled)
    shown = querying.ResultColumn(
        "x", "", kind, number_format={"number": "2", "integer": "0"}.get(kind, "")
    )
    return {
        "ok": True,
        "kind": kind,
        "examples": [querying.format_value(record[0], shown) for record in records],
    }


def save_calc_field(workspace, kind: str, form: dict) -> str:
    """After a Wrong calculation rule is saved: "Also save as a calculated field" adds its
    formula to the dataset. Returns words for the notice ("" when there is nothing to do)."""
    if kind != "calculation" or not form.get("save_field"):
        return ""
    name = " ".join(str(form.get("save_name") or "").split())
    text = str(form.get("expected") or "").strip()
    by_name = {d.name.casefold(): d for d in workspace.datasets.values()}
    dataset = by_name.get(str(form.get("dataset", "")).casefold())
    if dataset is None or not name or not text:
        return ""
    with workspace.lock:
        same = any(
            calc.name.casefold() == name.casefold()
            and " ".join(calc.formula.split()) == " ".join(text.split())
            for calc in dataset.calculated
        )
        if same:
            return ""
        problem = querying.save_formula(workspace, dataset, name, text, mode="row")
    if problem:
        logger.info("Calculated field from a rule not saved: %s", problem)
        return f" The calculated field “{name}” was not saved: {problem}"
    logger.info("Calculated field saved from a rule on %s", dataset.name)
    return f" Saved “{name}” as a calculated field of {dataset.name}."


WRITERS = {
    "custom": _custom,
    "calculation": _calculation,
    "row": _row,
    "compare": _compare,
    "duplicate": _duplicate,
    "gap": _gap,
    "missing_match": _missing_match,
    "limit": _limit,
    "missing": _missing,
    "date": _date,
    "round": _round,
    "ratio": _ratio,
    "ageing": _ageing,
    "keyword": _keyword,
    "top": _top,
    "outlier": _outlier,
    "trend": _trend,
    "new_value": _new_value,
    "quiet": _quiet,
    "opposite": _opposite,
    "two_columns": _two_columns,
    "shared": _shared,
    "fuzzy": _fuzzy,
}


def build(kind: str, form: dict, workspace, for_query: bool = False) -> Built:
    """The rule a filled-in form makes. Raises CheckProblem with a message for the user."""
    check = CHECKS.get(kind)
    if check is None:
        raise CheckProblem("Pick a check from the list.")
    writer = Writer(workspace, check, form, for_query)
    sql, explanation, name = WRITERS[kind](writer)
    sql = sql.replace(MAIN_MARK, writer.main_source())
    datasets = [writer.main.name] + ([writer.other.name] if writer.other is not None else [])
    columns = {dataset: used for dataset, used in writer.columns.items() if used}
    logger.info("Check %s built on %s", kind, writer.main.name)
    return Built(
        sql, writer.settings, columns, datasets, explanation, name, writer.formula_copies()
    )


def check_title(kind: str) -> str:
    check = CHECKS.get(kind or "")
    return check.title if check else ""

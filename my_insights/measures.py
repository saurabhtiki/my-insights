"""The one shared list of measures: what a value can be, e.g. Sum of Amount, Most Common Branch.

The query screen's Values box uses it now; cards, multi-row cards and notes use it in the
dashboard builder. Every place works a measure out the same way, from here.

Each measure works on some column types ("number", "text", "date", "boolean"), has a label
(some change with the type: Min of a date is "Earliest"), a tooltip, the SQL that works it out
and the kind of answer it gives. Keys never change: saved queries and recipes keep them.
"""

from __future__ import annotations

from dataclasses import dataclass, field

NUMBER, TEXT, DATE, BOOLEAN = "number", "text", "date", "boolean"

# what kind of answer a measure gives:
#   count   → a whole number (rows, distinct values, days…)
#   same    → the field's own kind (Min of a date is a date)
#   sum     → a whole number for whole-number fields, else a number
#   number  → a number with decimals
#   percent → a number shown with a % sign
#   text    → text


@dataclass(frozen=True)
class Measure:
    key: str
    label: str
    help: str
    kinds: frozenset[str]
    sql: str  # "{x}" = the field, "{order}" = file order (rowid), see measure_sql
    result: str = "number"
    labels: dict[str, str] = field(default_factory=dict)  # a label for one kind
    helps: dict[str, str] = field(default_factory=dict)  # a tooltip for one kind
    # The word in a column's default heading ("Count unique of Branch"), when it differs from
    # the dropdown label. Old measures keep their old headings: a dataset made from a query
    # names its columns after them, so a new heading would break what is built on it.
    heading: str = ""
    window: bool = False  # uses OVER (): worked out after grouping
    additive: bool = False  # parts can be added into an "Others" total in a chart

    def label_for(self, kind_class: str) -> str:
        return self.labels.get(kind_class, self.label)

    def heading_for(self, kind_class: str) -> str:
        return self.heading or self.label_for(kind_class)

    def help_for(self, kind_class: str) -> str:
        return self.helps.get(kind_class, self.help)


def _kinds(*kinds: str) -> frozenset[str]:
    return frozenset(kinds)


ALL = _kinds(NUMBER, TEXT, DATE, BOOLEAN)
# Most / Least Common: the value with the most (least) rows; on a tie the A → Z first wins.
_RANKED = (
    "list_sort(list_transform(map_entries(histogram({x})), "
    "lambda e: {{'n': {sign}CAST(e.value AS BIGINT), 'k': e.key}}))[1].k"
)

# In the order the dropdowns show them. The first seven are the original ones.
MEASURES: dict[str, Measure] = {
    m.key: m
    for m in (
        Measure(
            "sum", "Sum", "Adds the values up", _kinds(NUMBER), "sum({x})", "sum", additive=True
        ),
        Measure("avg", "Average", "Total ÷ number of filled rows", _kinds(NUMBER), "avg({x})"),
        Measure(
            "median",
            "Median",
            "The middle value: half are below it, half above",
            _kinds(NUMBER),
            "median({x})",
        ),
        Measure(
            "count",
            "Count",
            "Rows where this field is not blank",
            ALL,
            "count({x})",
            "count",
            additive=True,
        ),
        Measure(
            "count_unique",
            "Distinct Count",
            "How many different values, e.g. 3 branches",
            ALL,
            "count(DISTINCT {x})",
            "count",
            heading="Count unique",
        ),
        Measure(
            "min",
            "Min",
            "The smallest value",
            ALL,  # yes / no too, for queries saved before; not offered for it
            "min({x})",
            "same",
            heading="Min",
            labels={DATE: "Earliest", TEXT: "Smallest (A → Z)"},
            helps={DATE: "The earliest date", TEXT: "The first value in A → Z order"},
        ),
        Measure(
            "max",
            "Max",
            "The biggest value",
            ALL,
            "max({x})",
            "same",
            heading="Max",
            labels={DATE: "Latest", TEXT: "Largest (A → Z)"},
            helps={DATE: "The latest date", TEXT: "The last value in A → Z order"},
        ),
        Measure(
            "stddev",
            "Std Dev",
            "How spread out the values are; small = close to the average",
            _kinds(NUMBER),
            "stddev_samp({x})",
        ),
        Measure(
            "first",
            "First",
            "The first filled value in the file's order (row 1 first)",
            _kinds(NUMBER, TEXT, DATE),
            "arg_min({x}, {order}) FILTER (WHERE {x} IS NOT NULL)",
            "same",
        ),
        Measure(
            "last",
            "Last",
            "The last filled value in the file's order",
            _kinds(NUMBER, TEXT, DATE),
            "arg_max({x}, {order}) FILTER (WHERE {x} IS NOT NULL)",
            "same",
        ),
        Measure(
            "range",
            "Range",
            "Biggest − smallest, e.g. 10 to 30 → 20",
            _kinds(NUMBER),
            "max({x}) - min({x})",
            "sum",
        ),
        Measure(
            "range_days",
            "Range in days",
            "Days from the earliest to the latest date",
            _kinds(DATE),
            "date_diff('day', min(CAST({x} AS DATE)), max(CAST({x} AS DATE)))",
            "count",
        ),
        Measure(
            "pct_total",
            "% of Total",
            "This group's share of the total of all rows after the filters, "
            "e.g. Delhi 25 of 100 → 25%",
            _kinds(NUMBER),
            "sum({x}) * 100.0 / nullif(sum(sum({x})) OVER (), 0)",
            "percent",
            window=True,
            additive=True,
        ),
        Measure(
            "count_blank",
            "Count of Blanks",
            "Rows where this field is empty",
            ALL,
            "count(*) FILTER (WHERE {x} IS NULL)",
            "count",
            additive=True,
        ),
        Measure(
            "most_common",
            "Most Common",
            "The value in the most rows (A → Z first on a tie)",
            _kinds(TEXT),
            _RANKED.replace("{sign}", "-"),
            "text",
        ),
        Measure(
            "least_common",
            "Least Common",
            "The value in the fewest rows (A → Z first on a tie)",
            _kinds(TEXT),
            _RANKED.replace("{sign}", ""),
            "text",
        ),
        Measure(
            "longest",
            "Longest length",
            "Letters in the longest value",
            _kinds(TEXT),
            "max(length(CAST({x} AS VARCHAR)))",
            "count",
        ),
        Measure(
            "shortest",
            "Shortest length",
            "Letters in the shortest value",
            _kinds(TEXT),
            "min(length(CAST({x} AS VARCHAR)))",
            "count",
        ),
        Measure(
            "distinct_days",
            "Distinct Days",
            "How many different days",
            _kinds(DATE),
            "count(DISTINCT CAST({x} AS DATE))",
            "count",
        ),
        Measure(
            "distinct_months",
            "Distinct Months",
            "How many different months, e.g. Apr–Jun → 3",
            _kinds(DATE),
            "count(DISTINCT date_trunc('month', {x}))",
            "count",
        ),
        Measure(
            "count_yes",
            "Count Yes",
            "Rows that are Yes",
            _kinds(BOOLEAN),
            "count_if({x})",
            "count",
            additive=True,
        ),
        Measure(
            "count_no",
            "Count No",
            "Rows that are No",
            _kinds(BOOLEAN),
            "count_if(NOT {x})",
            "count",
            additive=True,
        ),
        Measure(
            "pct_yes",
            "% Yes",
            "Yes ÷ (Yes + No); blanks are left out",
            _kinds(BOOLEAN),
            "100.0 * count_if({x}) / nullif(count({x}), 0)",
            "percent",
        ),
    )
}

# The dropdown order for each kind: the usual ones first.
ORDER = {
    NUMBER: [
        "sum",
        "avg",
        "min",
        "max",
        "median",
        "stddev",
        "count",
        "count_unique",
        "first",
        "last",
        "range",
        "pct_total",
        "count_blank",
    ],
    TEXT: [
        "count",
        "count_unique",
        "first",
        "last",
        "most_common",
        "least_common",
        "count_blank",
        "longest",
        "shortest",
        "min",
        "max",
    ],
    DATE: [
        "count",
        "min",
        "max",
        "first",
        "last",
        "range_days",
        "distinct_days",
        "distinct_months",
        "count_unique",
        "count_blank",
    ],
    BOOLEAN: ["count_yes", "count_no", "pct_yes", "count", "count_unique", "count_blank"],
}

PERCENT_FORMAT = "p2"  # 2 decimals and a % sign (shown by querying.format_value)


def measures_for(kind_class: str) -> list[Measure]:
    """The measures that make sense for a column type, in dropdown order."""
    return [MEASURES[key] for key in ORDER.get(kind_class, [])]


def fits(key: str, kind_class: str) -> bool:
    measure = MEASURES.get(key)
    return measure is not None and kind_class in measure.kinds


def default_for(kind_class: str) -> str:
    """Numbers are added up; everything else counts its different values."""
    return "sum" if kind_class == NUMBER else "count_unique"


def measure_sql(key: str, field_sql: str, order_sql: str | None = None) -> str:
    """The aggregate SQL of a measure on a field. `order_sql`: the file order (e.g. src.rowid);
    without it (a combined dataset, which is a view) First / Last follow the rows as read."""
    measure = MEASURES[key]
    if order_sql is None and key in ("first", "last"):
        word = "first" if key == "first" else "last"
        return f"{word}({field_sql}) FILTER (WHERE {field_sql} IS NOT NULL)"
    return measure.sql.format(x=field_sql, order=order_sql or "")


def result_kind(key: str, field_kind: str) -> str:
    """The kind of a measure's answer, e.g. Sum of a whole-number field is a whole number."""
    measure = MEASURES.get(key)
    result = measure.result if measure else "count"
    if result == "count":
        return "integer"
    if result == "same":
        return field_kind
    if result == "sum":
        return "integer" if field_kind == "integer" else "number"
    if result == "text":
        return "text"
    return "number"


def is_percent(key: str) -> bool:
    measure = MEASURES.get(key)
    return measure is not None and measure.result == "percent"


def is_window(key: str) -> bool:
    measure = MEASURES.get(key)
    return measure is not None and measure.window


ADDITIVE = {key for key, m in MEASURES.items() if m.additive} | {"rows"}

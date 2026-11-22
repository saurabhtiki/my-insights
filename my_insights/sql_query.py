"""SQL queries (phase 11c): a question written as SQL, by the AI or by hand.

The SQL reads loaded datasets by name, e.g. `SELECT Branch, SUM(Amount) FROM Sales GROUP BY 1`.
Before it runs, sql_check makes sure it is one SELECT reading only those datasets. Each name
is then defined as a WITH block over the dataset's table, with its calculated fields added as
columns and any dashboard filters applied to its rows first:

    WITH "Sales" AS (SELECT src.*, (src."Price" - src."Cost") AS "Margin"
                     FROM "ds_3" AS src WHERE src."Branch" IN (?))
    SELECT * FROM (<the SQL>) AS result LIMIT 100001

The result is a normal QueryPlan, so tables, exports, charts and dashboards run it like a
builder query. A time limit (QUERY_RUN_SECONDS) stops a slow one.
"""

import logging

from django.utils import timezone

from . import conf, querying, sql_check
from .querying import QueryPlan, ResultColumn
from .workspace import FilterItem, SqlSpec

logger = logging.getLogger(__name__)

NUMBER_TYPES = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT")
WHOLE_TYPES = (*NUMBER_TYPES, "UINTEGER", "UBIGINT", "UHUGEINT")
DECIMAL_TYPES = ("DOUBLE", "FLOAT", "REAL", "DECIMAL")


def kind_of(type_name: str) -> str:
    """A DuckDB column type → the app's kinds: integer | number | date | datetime | boolean
    | text."""
    name = type_name.upper()
    if name in WHOLE_TYPES:
        return "integer"
    if name.startswith(DECIMAL_TYPES):
        return "number"
    if name == "DATE":
        return "date"
    if name.startswith("TIMESTAMP"):
        return "datetime"
    if name == "BOOLEAN":
        return "boolean"
    return "text"


def table_datasets(workspace, spec: SqlSpec) -> dict:
    """{name in the SQL: dataset or None (removed)}."""
    return {name: workspace.datasets.get(dataset_id) for name, dataset_id in spec.tables.items()}


def bind(workspace, sql: str, old_tables: dict | None = None) -> dict[str, int]:
    """Which dataset each table name in the SQL means: {name as written: dataset id}.
    A name already bound keeps its dataset (it may have been renamed since). Raises
    SqlRefused for SQL that is not one safe SELECT or reads an unknown table."""
    old_tables = {name.casefold(): dataset_id for name, dataset_id in (old_tables or {}).items()}
    old_tables = {k: v for k, v in old_tables.items() if v in workspace.datasets}
    by_name = {
        dataset.name.casefold(): dataset.dataset_id for dataset in workspace.datasets.values()
    }
    names = set(by_name) | set(old_tables)
    found = sql_check.check(workspace.connection, sql, names)
    if found["parameters"]:  # $x and ? (a $ inside 'text' is fine)
        raise sql_check.SqlRefused(
            "Settings like $months or ? are for exception rules only: type the value itself."
        )
    tables: dict[str, int] = {}
    for _, _, table in found["tables"]:
        key = table.casefold()
        if key in found["ctes"] or any(key == name.casefold() for name in tables):
            continue
        tables[table] = old_tables.get(key) or by_name[key]
    if not tables:
        raise sql_check.SqlRefused("The SQL must read at least one of your datasets (FROM …).")
    return tables


def renamed_notes(workspace, spec: SqlSpec) -> list[str]:
    """e.g. ["Sales is now called Sales 2025."]: the SQL still reads the renamed dataset."""
    notes = []
    for name, dataset in table_datasets(workspace, spec).items():
        if dataset is not None and dataset.name.casefold() != name.casefold():
            notes.append(f"{name} is now called {dataset.name}.")
    return notes


def catalog(workspace, spec: SqlSpec) -> dict:
    """Every field of the datasets the SQL reads, merged by name (the first dataset wins)."""
    merged: dict = {}
    for dataset in table_datasets(workspace, spec).values():
        if dataset is not None:
            for name, info in querying.field_catalog(dataset).items():
                merged.setdefault(name, info)
    return merged


def _source(dataset, filters: list[FilterItem], today, plan: QueryPlan) -> tuple[str, list]:
    """The SELECT a table name stands for: its rows (dashboard filters applied first) with
    its calculated fields as extra columns."""
    fields = querying.field_catalog(dataset)
    extra = [
        f"{info.sql} AS {sql_check.quote(info.name)}"
        for info in fields.values()
        if info.calculated and not info.error and not info.is_total
    ]
    select = ", ".join(["src.*", *extra])
    sql = f"SELECT {select} FROM {querying.quote_name(dataset.table_name)} AS src"
    conditions, params = [], []
    for item in filters:
        info = fields.get(item.column)
        if info is None or info.error or info.is_total:
            continue  # this table has no such field: only the others are filtered
        built = querying._row_condition(item, info, today, plan)
        if built:
            conditions.append(f"({built[0]})")
            params += built[1]
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    return sql, params


def plan_sql(workspace, spec: SqlSpec, today=None, cap: int | None = None) -> QueryPlan:
    """The checked SQL ready to run (with spec.filters on its tables), or its problems."""
    today = today or timezone.localdate()
    cap = cap or querying.row_cap()
    plan = QueryPlan(timeout=float(conf.get("QUERY_RUN_SECONDS")))
    datasets = table_datasets(workspace, spec)
    gone = [name for name, dataset in datasets.items() if dataset is None]
    if gone:
        plan.problems.append(f"The dataset “{gone[0]}” this SQL reads was removed.")
        return plan
    if not datasets:
        plan.problems.append("Write the SQL first.")
        return plan
    try:
        found = sql_check.check(workspace.connection, spec.sql, datasets)
    except sql_check.SqlRefused as error:
        plan.problems.append(str(error))
        return plan
    if found["parameters"]:
        plan.problems.append("Settings like $months or ? are for exception rules only.")
        return plan
    sources, params = {}, []
    for name, dataset in datasets.items():
        sources[name], used = _source(dataset, spec.filters, today, plan)
        params += used
    wrapped = sql_check.wrap(spec.sql, sources)
    try:
        cursor = _described(workspace.connection, f"{wrapped} LIMIT 0", params, plan.timeout)
    except querying.QueryFailed as error:
        plan.problems.append(str(error))
        return plan
    for index, (name, type_code, *_) in enumerate(cursor):
        kind = kind_of(str(type_code))
        number = kind in ("integer", "number")
        number_format = ("0" if kind == "integer" else "2") if number else ""
        plan.columns.append(ResultColumn(f"s{index}", name, kind, "", number_format, number))
    # The result's columns renamed s0, s1 … (SQL may repeat a name, e.g. two count(*)).
    keyed = sql_check.wrap(spec.sql, sources, [column.key for column in plan.columns])
    plan.sql = f"{keyed} LIMIT {int(cap) + 1}"
    plan.params = params
    plan.notes += renamed_notes(workspace, spec)
    return plan


def _described(connection, sql: str, params: list, timeout: float) -> list:
    """The result's (name, type…) without fetching rows."""
    import threading

    import duckdb

    timer = threading.Timer(timeout, connection.interrupt)
    timer.start()
    try:
        return connection.execute(sql, params).description or []
    except duckdb.InterruptException as error:
        raise querying.QueryFailed(
            f"The SQL took longer than {timeout:g} seconds and was stopped. Make it simpler."
        ) from error
    except duckdb.Error as error:
        message = str(error).splitlines()[0][:400]
        logger.info("SQL query failed: %s", message)
        raise querying.QueryFailed(f"The SQL did not run: {message}") from error
    finally:
        timer.cancel()


def plan_any(workspace, spec, dataset=None, today=None, catalog=None, cap=None) -> QueryPlan:
    """Plan a builder query (on `dataset`) or an SQL query, whichever `spec` is."""
    if isinstance(spec, SqlSpec):
        return plan_sql(workspace, spec, today=today, cap=cap)
    return querying.plan_query(spec, dataset, today=today, catalog=catalog, cap=cap)


def fields_used(workspace, spec: SqlSpec) -> dict[int, set[str]]:
    """{dataset id: the fields of it the SQL mentions}, e.g. for a recipe to say which
    columns a file must have. A name found in two datasets counts for both."""
    try:
        found = sql_check.check(workspace.connection, spec.sql, spec.tables)
    except sql_check.SqlRefused:
        return {}
    used: dict[int, set[str]] = {}
    for dataset in table_datasets(workspace, spec).values():
        if dataset is None:
            continue
        names = {
            name for name in querying.field_catalog(dataset) if name.casefold() in found["columns"]
        }
        used.setdefault(dataset.dataset_id, set()).update(names)
    return used


def next_name(workspace) -> str:
    """ "SQL query 1", "SQL query 2"…: the first not taken."""
    taken = {query.name.casefold() for query in workspace.queries.values()}
    number = 1
    while f"sql query {number}" in taken:
        number += 1
    return f"SQL query {number}"


def first_dataset(workspace, spec):
    """The dataset a question is "on" (an SQL query: the first it reads), or None."""
    return workspace.datasets.get(spec.dataset_id)


def column_keys(plan: QueryPlan) -> dict[str, str]:
    """{result column key (s0…): a short stable key made from its name}. Charts and KPIs on
    an SQL query use these, so they keep their settings when the SQL is edited, and a name
    used twice (e.g. two count(*)) still gets its own key. Keys look like the builder's own
    ([a-z0-9], ≤16), so recipes and the chart form accept them."""
    import hashlib

    keys, seen = {}, {}
    for column in plan.columns:
        seen[column.label] = seen.get(column.label, 0) + 1
        text = column.label if seen[column.label] == 1 else f"{column.label}#{seen[column.label]}"
        keys[column.key] = "c" + hashlib.sha1(text.encode()).hexdigest()[:12]
    return keys


def value_columns(plan: QueryPlan) -> list[tuple[str, object]]:
    """(stable key, column) of an SQL result's number columns: a KPI's choices."""
    keys = column_keys(plan)
    return [(keys[c.key], c) for c in plan.columns if c.is_value]


def chart_parts(plan: QueryPlan, rows: list[dict]):
    """An SQL result in the shape charts understand: (question, plan, rows) where the label
    columns (text, dates, yes/no) are "Group by" fields and the number columns "Values",
    keyed by column_keys. With no label column, the first column is the label (e.g. Year)."""
    import dataclasses

    from .workspace import GroupItem, QuerySpec, ValueItem

    keys = column_keys(plan)
    labels = [c for c in plan.columns if not c.is_value]
    numbers = [c for c in plan.columns if c.is_value]
    if not labels and len(numbers) > 1:
        labels, numbers = numbers[:1], numbers[1:]
    question = QuerySpec(
        dataset_id=0,
        groups=[GroupItem(keys[c.key], c.label) for c in labels],
        values=[ValueItem(keys[c.key], c.label, "sum") for c in numbers],
    )
    renamed = [(c, f"g{i}") for i, c in enumerate(labels)]
    renamed += [(c, f"v{i}") for i, c in enumerate(numbers)]
    shaped = QueryPlan(
        columns=[dataclasses.replace(c, key=key, is_value=key[0] == "v") for c, key in renamed],
        sql=plan.sql,
    )
    shaped_rows = [{key: row[c.key] for c, key in renamed} for row in rows]
    return question, shaped, shaped_rows

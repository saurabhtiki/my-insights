"""Exceptions & Flags: plain words → SQL (by the AI) → preview → saved rule → runs with no AI.

    "Flag sales where the price is more than 15% below the item's 3-month average"
    → the AI answers {"sql": "SELECT … WHERE price < avg_price * (1 - $pct / 100)",
                      "settings": {"months": 3, "pct": 15}, "explanation": "…",
                      "columns": {"Sales": ["Item", "Date", "Price"]}}
    → checked and run on the loaded data (sql_check) → counts and sample rows shown
    → the user refines it or changes a setting, then saves it as a Rule (models.py).

A saved rule runs whenever a dataset with its name is loaded or refreshed: its flagged rows
are saved as Flags. Rows that no longer break it are marked cleared; waived ones stay waived.
The AI sees dataset and column names and types, plus sample rows only when the user ticks it.
"""

import json
import logging
import math
import re
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

import duckdb
from django.db import transaction
from django.utils import timezone

from . import ai_assist, company_lists, conf, playbook, sql_check
from .ai_assist import AiError
from .loading import display_value
from .models import AuditEntry, DatasetKey, Flag, Rule, RuleRun, RuleVersion
from .sql_check import SqlRefused, quote

logger = logging.getLogger(__name__)

ROW_KEY = "_row_key"
OUTPUT_COLUMNS = ["row_id", "group_value", "amount", "message", "details"]
MAX_PROMPT = 2000
MAX_DRAFTS = 5
MAX_HISTORY = 6  # earlier turns of one rule's conversation (ask + refinements)
SHOWN_FLAGGED = 1000  # rows kept for the preview table (it pages and sorts them)
SHOWN_UNFLAGGED = 5
SETTING_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,30}$")

INSTRUCTIONS = """You write DuckDB SQL that finds exceptions: rows of the user's data that break a business rule.
Answer with ONE JSON object and nothing else:
{
  "sql": "<one DuckDB SELECT>",
  "explanation": "<2 or 3 plain sentences: what is flagged, compared with what>",
  "settings": {"<name>": <number or text the user may want to change>},
  "columns": {"<dataset name>": ["<each column the SQL reads>"]}
}
If the request is unclear (e.g. which column holds the price), answer {"question": "<one short question>"}.
If it cannot be done with these datasets, answer {"error": "<short reason naming what is missing>"}.

SQL rules:
- One SELECT (a WITH block is fine). Read only the datasets below, by name in double quotes, e.g. FROM "Sales".
  Always put column names in double quotes. Never read files or other tables.
- Return one row per exception. The first columns must be exactly:
  row_id (text). For a rule about single rows: the main dataset's "_row_key" column. For a rule about a group
    (e.g. an account's balance): the group's value.
  group_value (text): who or what it belongs to, e.g. customer, vendor, account.
  amount (number): the money at stake, or NULL.
  message (text): a short reason with the numbers, e.g. 'Price 82 vs 3-month average 100'.
  details (text): the actual and expected values.
  You may add a few useful columns after these, e.g. "item", "department".
- Every dataset has an extra column "_row_key" (the row's id). The main dataset is the first one listed.
- Numbers the user may want to change (months, percentages, limits) go in "settings" and are used in the SQL
  as $name, e.g. "Price" < avg_price * (1 - $pct / 100). Date windows: to_months($months), to_days($days).
- A follow-up message changes your previous rule: keep everything the user did not ask to change.
- The user may write @dataset or @dataset.field (names with spaces in quotes, e.g. @"sales 2024"."Net Amt") to point at an exact dataset or column. Use exactly those.
"""


class RuleGone(Exception):
    """The rule being edited was deleted. The message is shown to the user."""


@dataclass
class Preview:
    """A rule's result on the loaded data, to check before saving."""

    rows_checked: int = 0
    flagged: int = 0
    columns: list[str] = field(default_factory=list)
    rows: list[list] = field(default_factory=list)  # the first SHOWN_FLAGGED (see _typed_rows)
    kinds: list[str] = field(default_factory=list)  # per column: number, date, boolean or text
    # The flagged table as shown: the rows above plus every column of the row they flag
    shown_columns: list[str] = field(default_factory=list)
    shown_rows: list[list] = field(default_factory=list)
    shown_kinds: list[str] = field(default_factory=list)
    other_columns: list[str] = field(default_factory=list)
    other_rows: list[list] = field(default_factory=list)  # rows not flagged
    other_kinds: list[str] = field(default_factory=list)
    seconds: float = 0
    problem: str = ""


@dataclass
class RuleDraft:
    """A rule being written, in the workspace's memory until it is saved."""

    key: str
    dataset_names: list[str]
    prompt: str = ""
    history: list[tuple[str, str]] = field(default_factory=list)  # (user text, AI JSON)
    sql: str = ""
    explanation: str = ""
    settings: dict = field(default_factory=dict)
    columns: dict = field(default_factory=dict)
    question: str = ""  # the AI's clarifying question, if it asked one
    rule_id: int | None = None  # editing a saved rule
    send_samples: bool = False
    hidden_columns: list[str] = field(default_factory=list)  # never sent as samples
    preview: Preview | None = None
    check_kind: str = ""  # made from a ready-made check's form (phase 12); "" = AI or SQL
    check_form: dict = field(default_factory=dict)
    suggested_name: str = ""


def who(request) -> str:
    """The host's logged-in user name, or "anonymous"."""
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated:
        return user.get_username()[:150]
    return "anonymous"


# ---------- datasets by name ----------


def find_datasets(workspace, names) -> list:
    """The loaded datasets with these names (any case), in order. A missing name → skipped."""
    by_name = {dataset.name.casefold(): dataset for dataset in workspace.datasets.values()}
    return [by_name[name.casefold()] for name in names if name.casefold() in by_name]


def rules_with_copies(dataset_name: str) -> dict[str, list[str]]:
    """{calculated field: [rule names]} for the rules on this dataset that keep their own copy
    of a field (phase 13b), e.g. {"Gross": ["Gross pay check"]}."""
    found: dict[str, list[str]] = {}
    # only the rules that keep copies at all (most rules don't): no full scan on every redraw
    keeping = Rule.objects.exclude(check_kind="").filter(check_form__has_key="calculated")
    for rule in keeping.only("name", "datasets", "check_form"):
        if rule.main_dataset.casefold() != dataset_name.casefold():
            continue
        for field_name in (rule.check_form or {}).get("calculated") or {}:
            found.setdefault(field_name, []).append(rule.name)
    return found


def key_columns(dataset_name: str) -> list[str]:
    entry = DatasetKey.objects.filter(dataset_name__iexact=dataset_name).order_by("-pk").first()
    return list(entry.columns) if entry else []


def row_key_sql(dataset, keys: list[str]) -> str:
    """How a row's id is made: its key columns, else its row number."""
    names = {column.name for column in dataset.columns}
    if keys and all(key in names for key in keys):
        parts = ", ".join(f"CAST({quote(key)} AS VARCHAR)" for key in keys)
        return f"concat_ws(' | ', {parts})"
    if dataset.link is not None:  # a combined dataset is a view: no rowid
        return "CAST(row_number() OVER () AS VARCHAR)"
    return "CAST(rowid + 1 AS VARCHAR)"


def sources(datasets) -> dict[str, str]:
    """{dataset name: the SELECT that defines it for rule SQL}, with the _row_key column,
    plus every company list ("List: Holidays" …), read as it is now."""
    return company_lists.sources() | {
        dataset.name: f"SELECT *, {row_key_sql(dataset, key_columns(dataset.name))} AS {ROW_KEY} "
        f"FROM {quote(dataset.table_name)}"
        for dataset in datasets
    }


def missing_columns(datasets, wanted: dict) -> list[str]:
    """ "Sales: Price" for each needed column a loaded dataset doesn't have."""
    missing = []
    by_name = {dataset.name.casefold(): dataset for dataset in datasets}
    for name, columns in (wanted or {}).items():
        dataset = by_name.get(str(name).casefold())
        have = {column.name.casefold() for column in dataset.columns} if dataset else set()
        missing += [f"{name}: {column}" for column in columns if column.casefold() not in have]
    return missing


# ---------- asking the AI ----------


def describe(workspace, datasets, send_samples: bool, hidden: list[str]) -> str:
    """Names and kinds of each dataset's columns; sample rows only when asked for."""
    lines = []
    hidden_set = {name.casefold() for name in hidden}
    for position, dataset in enumerate(datasets):
        role = " (main)" if position == 0 else ""
        keys = key_columns(dataset.name)
        key_text = " + ".join(keys) if keys else "the row number"
        lines.append(
            f'Dataset "{dataset.name}"{role}, {dataset.row_count} rows, _row_key = {key_text}:'
        )
        lines += [f'  - "{column.name}" ({column.kind})' for column in dataset.columns]
        shown = [
            column.name for column in dataset.columns if column.name.casefold() not in hidden_set
        ]
        if send_samples and shown:
            count = conf.get("AI_SAMPLE_ROWS")
            select = ", ".join(quote(name) for name in shown)
            with workspace.lock:
                rows = workspace.connection.execute(
                    f"SELECT {select} FROM {quote(dataset.table_name)} LIMIT {int(count)}"
                ).fetchall()
            lines.append(f"  Sample rows ({', '.join(shown)}):")
            lines += ["    " + " | ".join(display_value(value) for value in row) for row in rows]
    return "\n".join(lines)


def build_messages(workspace, draft: RuleDraft, text: str, datasets, exact: str = "") -> list[dict]:
    system = (
        INSTRUCTIONS
        + "\nDatasets:\n"
        + describe(workspace, datasets, draft.send_samples, draft.hidden_columns)
    )
    notes = workspace.ai_notes.strip()
    if notes:
        system += "\n\nThe user's notes (their words for columns, and other hints):\n" + notes
    messages = [{"role": "system", "content": system}]
    for earlier, answer in draft.history:
        messages.append({"role": "user", "content": earlier})
        messages.append({"role": "assistant", "content": answer})
    messages.append({"role": "user", "content": text + ("\n" + exact if exact else "")})
    return messages


def _settings_from(value) -> dict:
    if not isinstance(value, dict):
        return {}
    settings = {}
    for name, setting in value.items():
        name = str(name).lower()
        if not SETTING_NAME.match(name):
            raise AiError(f"The AI named a setting “{name}”, which can't be used. Try again.")
        if isinstance(setting, bool) or not isinstance(setting, int | float | str):
            raise AiError(f"The AI gave the setting “{name}” a value that is not a number or text.")
        settings[name] = setting
    return settings


def _columns_from(value, datasets) -> dict:
    """{dataset: [columns]} with names as the datasets spell them. Raises AiError."""
    if not isinstance(value, dict):
        return {}
    by_name = {dataset.name.casefold(): dataset for dataset in datasets}
    columns = {}
    for name, wanted in value.items():
        dataset = by_name.get(str(name).casefold())
        if dataset is None:
            raise AiError(f"The AI used a dataset that was not picked: “{str(name)[:80]}”.")
        spelled = {column.name.casefold(): column.name for column in dataset.columns}
        found = []
        for column in wanted if isinstance(wanted, list) else []:
            if str(column) == ROW_KEY:
                continue
            if str(column).casefold() not in spelled:
                raise AiError(
                    f"The AI used a column that “{dataset.name}” doesn't have: “{str(column)[:80]}”."
                )
            found.append(spelled[str(column).casefold()])
        columns[dataset.name] = list(dict.fromkeys(found))
    return columns


def apply_answer(draft: RuleDraft, answer: dict, datasets) -> None:
    """Take the AI's checked answer into the draft. Raises AiError."""
    if answer.get("question"):
        draft.question = str(answer["question"])[:500]
        return
    sql = answer.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise AiError("The AI did not send any SQL. Try again in other words.")
    settings = _settings_from(answer.get("settings"))
    used = sql_check.parameters(sql)
    missing = [name for name in used if name not in settings]
    if missing:
        raise AiError(f"The AI used ${missing[0]} without giving it a value. Try again.")
    draft.sql = sql.strip().rstrip(";")
    draft.settings = {name: settings[name] for name in used}  # unused settings are dropped
    draft.columns = _columns_from(answer.get("columns"), datasets)
    draft.explanation = str(answer.get("explanation") or "")[:2000]
    draft.question = ""


def ask(workspace, draft: RuleDraft, text: str, datasets, exact: str = "") -> None:
    """Send the request (or a refinement) to the AI and fill the draft. Raises AiError.
    Call WITHOUT holding the workspace lock: the AI may take a while."""
    settings = workspace.ai_settings
    if settings is None:
        raise AiError("Save the AI service's address, key and model first (on the Ask AI page).")
    messages = build_messages(workspace, draft, text, datasets, exact)
    answer = ai_assist.parse_answer(ai_assist.ask(settings, messages))
    apply_answer(draft, answer, datasets)
    draft.history.append((text, json.dumps(answer, ensure_ascii=False)))
    del draft.history[:-MAX_HISTORY]
    draft.prompt = text if not draft.prompt else f"{draft.prompt}\nThen: {text}"
    draft.prompt = draft.prompt[-MAX_PROMPT:]


def keep_draft(workspace, draft: RuleDraft) -> None:
    workspace.rule_drafts[draft.key] = draft
    while len(workspace.rule_drafts) > MAX_DRAFTS:
        workspace.rule_drafts.pop(next(iter(workspace.rule_drafts)))


def new_draft(dataset_names: list[str], rule: Rule | None = None) -> RuleDraft:
    draft = RuleDraft(secrets.token_hex(4), dataset_names)
    if rule is not None:
        draft.rule_id = rule.pk
        draft.sql = rule.sql
        draft.settings = dict(rule.settings)
        draft.columns = dict(rule.required_columns)
        draft.explanation = rule.explanation
        draft.prompt = rule.prompt
        draft.check_kind, draft.check_form = rule.check_kind, dict(rule.check_form or {})
        if rule.prompt and not rule.check_kind:
            answer = {"sql": rule.sql, "explanation": rule.explanation, "settings": rule.settings}
            draft.history.append((rule.prompt, json.dumps(answer, ensure_ascii=False)))
    return draft


def from_check(draft: RuleDraft, kind: str, form: dict, built) -> None:
    """Fill the draft from a ready-made check's form (checks.Built). No AI."""
    # the rule keeps its own copy of each calculated field it uses (only those)
    draft.check_kind, draft.check_form = kind, {**form, "calculated": dict(built.formulas)}
    if not built.formulas:
        draft.check_form.pop("calculated")
    draft.dataset_names = list(built.datasets)
    draft.sql, draft.settings, draft.columns = built.sql, dict(built.settings), dict(built.columns)
    draft.explanation, draft.suggested_name = built.explanation, built.name
    draft.question, draft.history, draft.prompt = "", [], ""


def leave_form(draft: RuleDraft) -> None:
    """The draft stops being a ready-made check's form: from now on it is an SQL rule.
    The AI is told what the form made, so a refinement keeps the rest."""
    if not draft.check_kind:
        return
    logger.info("Rule draft %s turned from a %s check into SQL", draft.key, draft.check_kind)
    if not draft.history:  # (it has one when the AI asked a question back earlier)
        from .checks import check_title  # checks imports rules lazily; keep this one lazy too

        answer = {"sql": draft.sql, "explanation": draft.explanation, "settings": draft.settings}
        title = check_title(draft.check_kind) or draft.check_kind
        draft.history = [
            (
                f"A rule made from the “{title}” form: {draft.explanation}",
                json.dumps(answer, ensure_ascii=False),
            )
        ]
    draft.check_kind, draft.check_form = "", {}


def set_sql(draft: RuleDraft, sql: str) -> None:
    """The user's own SQL for the draft. Its $settings must be ones the draft has.
    Raises AiError (the message is for the user)."""
    sql = sql.replace("\r\n", "\n").strip().rstrip(";").strip()
    if not sql:
        raise AiError("Type the SQL first.")
    used = sql_check.parameters(sql)
    unknown = [name for name in used if name not in draft.settings]
    if unknown:
        raise AiError(
            f"The SQL uses ${unknown[0]}, but there is no setting called {unknown[0]}. "
            "Use one of the settings, or type the number itself."
        )
    leave_form(draft)
    draft.sql = sql
    draft.settings = {name: draft.settings[name] for name in used}


def change_settings(draft: RuleDraft, typed: dict) -> None:
    """New values from the settings form, keeping each setting's type. Raises AiError."""
    for name, old in draft.settings.items():
        text = str(typed.get(name, old)).strip()
        if isinstance(old, int | float):
            try:
                number = float(text.replace(",", ""))
            except ValueError as error:
                raise AiError(f"“{name}” must be a number, e.g. {old}.") from error
            draft.settings[name] = int(number) if number.is_integer() else number
        else:
            draft.settings[name] = text[:200]


# ---------- running ----------


def _column_kind(values) -> str:
    """number / date / boolean when every filled cell is one, else text."""
    filled = [value for value in values if value is not None]
    if not filled:
        return "text"
    if all(isinstance(value, bool) for value in filled):
        return "boolean"
    if all(
        isinstance(value, int | float | Decimal) and not isinstance(value, bool) for value in filled
    ):
        return "number"
    if all(type(value) is date for value in filled):
        return "date"
    return "text"


def _typed_rows(rows, width: int) -> tuple[list[str], list[list]]:
    """Rows for the preview table, and each column's kind. Numbers, dates and yes / no stay
    as they are, so 9 sorts before 10; other cells become text (e.g. 10 Mar 2026 → 10-03-2026)."""
    kinds = [_column_kind(row[index] for row in rows) for index in range(width)]
    typed = [
        [value if kind != "text" else display_value(value) for value, kind in zip(row, kinds)]
        for row in rows
    ]
    return kinds, typed


def _output_problem(columns: list[str]) -> str:
    have = [column.lower() for column in columns]
    missing = [name for name in OUTPUT_COLUMNS if name not in have]
    if missing:
        return (
            "The SQL must return the columns "
            + ", ".join(OUTPUT_COLUMNS)
            + f" (missing: {', '.join(missing)})."
        )
    return ""


def preview(workspace, draft: RuleDraft) -> Preview:
    """Run the draft's SQL on the loaded data: counts, flagged rows and some rows not flagged."""
    result = Preview()
    datasets = find_datasets(workspace, draft.dataset_names)
    if len(datasets) < len(draft.dataset_names):
        result.problem = "Load the dataset(s) " + ", ".join(draft.dataset_names) + " first."
        return result
    missing = missing_columns(datasets, draft.columns)
    if missing:
        result.problem = "These columns are missing: " + "; ".join(missing) + "."
        return result
    result.rows_checked = datasets[0].row_count
    timeout = conf.get("RULE_RUN_SECONDS")
    with workspace.lock:
        try:
            found = sql_check.run(
                workspace.connection, draft.sql, sources(datasets), draft.settings, timeout
            )
        except SqlRefused as error:
            result.problem = str(error)
            return result
        result.problem = _output_problem(found.columns)
        result.columns = found.columns
        result.flagged = len(found.rows)
        result.kinds, result.rows = _typed_rows(found.rows[:SHOWN_FLAGGED], len(found.columns))
        result.shown_columns, result.shown_rows, result.shown_kinds = (
            result.columns,
            result.rows,
            result.kinds,
        )
        if not result.problem and result.rows and flags_single_rows(draft.sql):
            columns, merged = _with_rows(
                workspace, datasets[0], found.columns, found.rows[:SHOWN_FLAGGED]
            )
            if merged is not None:
                result.shown_columns = columns
                result.shown_kinds, result.shown_rows = _typed_rows(merged, len(columns))
        result.seconds = found.seconds
        if not result.problem:
            main = quote(datasets[0].name)
            others = (
                f"SELECT * EXCLUDE ({ROW_KEY}) FROM {main} WHERE {ROW_KEY} NOT IN "
                f"(SELECT CAST(row_id AS VARCHAR) FROM ({draft.sql.strip().rstrip(';')}) AS flagged) "
                f"LIMIT {SHOWN_UNFLAGGED}"
            )
            try:
                other = sql_check.run(
                    workspace.connection, others, sources(datasets), draft.settings, timeout
                )
            except SqlRefused:  # only an extra; the rule itself ran
                logger.info("Rows not flagged could not be listed")
            else:
                result.other_columns = other.columns
                result.other_kinds, result.other_rows = _typed_rows(other.rows, len(other.columns))
    return result


def _amount(value) -> float | None:
    try:
        return None if value is None or isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None


def _details(value) -> str:
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False, default=str)
    return display_value(value)


def _finish(rule: Rule, run: RuleRun) -> RuleRun:
    run.save()
    rule.last_status = run.status
    rule.last_message = run.message
    rule.last_run_at = timezone.now()
    rule.save(update_fields=["last_status", "last_message", "last_run_at", "output_columns"])
    logger.info(
        "Rule %s run: %s, %s flagged %s", rule.pk, run.status, run.rows_flagged, run.message
    )
    return run


def run_rule(workspace, rule: Rule, by: str) -> RuleRun | None:
    """Run a saved rule on the loaded data (no AI) and save its flags.
    None when its datasets aren't all loaded (nothing to run on: not a failure)."""
    datasets = find_datasets(workspace, rule.datasets)
    if not rule.datasets or len(datasets) < len(rule.datasets):
        return None
    run = RuleRun(rule=rule, version=rule.version, sql=rule.sql, settings=rule.settings, ran_by=by)
    run.rows_checked = datasets[0].row_count
    missing = missing_columns(datasets, rule.required_columns)
    if missing:
        run.status = Rule.NEEDS_ATTENTION
        run.message = "Missing column(s): " + "; ".join(missing) + "."
        return _finish(rule, run)
    with workspace.lock:
        try:
            found = sql_check.run(
                workspace.connection,
                rule.sql,
                sources(datasets),
                rule.settings,
                conf.get("RULE_RUN_SECONDS"),
            )
        except SqlRefused as error:
            run.status, run.message = Rule.FAILED, str(error)
            if _is_missing_column(str(error)):  # a column the AI didn't list has gone
                run.status = Rule.NEEDS_ATTENTION
            return _finish(rule, run)
    problem = _output_problem(found.columns)
    if problem:
        run.status, run.message = Rule.NEEDS_ATTENTION, problem
        return _finish(rule, run)
    run.seconds = found.seconds
    run.rows_flagged, empty = _save_flags(rule, datasets[0], found, workspace)
    rule.output_columns = list(found.columns)
    playbook.sync(rule, by)  # new rows into tasks, fixed rows out
    run.status = Rule.OK
    if empty:
        run.status = Rule.NEEDS_ATTENTION
        run.message = (
            f"{empty:,} flagged row(s) had an empty row id and were not saved. "
            "Check the dataset's key columns (Row keys) for blanks."
        )
    problem = playbook.saved_problem(rule)
    if problem:  # no tasks were made: say why instead of quietly skipping rows
        run.status = Rule.NEEDS_ATTENTION
        run.message = (
            f"{run.message} Playbook not used: {problem} Change the playbook on the rule's page."
        ).strip()
    return _finish(rule, run)


def _is_missing_column(message: str) -> bool:
    """DuckDB's "Binder Error: Referenced column "Price" not found" and the like."""
    return "Binder Error" in message and "column" in message.lower()


ROW_KEY_AS_ROW_ID = re.compile(r'"?_row_key"?\s+AS\s+"?row_id"?\b', re.IGNORECASE)


def flags_single_rows(sql: str) -> bool:
    """Does this rule flag single rows (row_id = "_row_key")? Group, gap and pair checks
    use other ids (a group value "7", a missing "INV-12"): copying "row 7" for them would be wrong."""
    return bool(ROW_KEY_AS_ROW_ID.search(sql))


def _cell(value):
    """A cell for the saved row copy: numbers stay numbers (so they sort), dates as ISO text
    ("2026-03-02", so they sort as dates), the rest as shown."""
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, int | float) and not isinstance(value, bool):
        return value if math.isfinite(value) else display_value(value)
    if isinstance(value, datetime):
        return value.replace(tzinfo=None).isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    return display_value(value)


def _raw_rows(workspace, dataset, row_ids) -> dict[str, dict]:
    """{row id: {column: value as stored}} for these rows of the dataset; {} on error."""
    if not row_ids:
        return {}
    key = row_key_sql(dataset, key_columns(dataset.name))
    names = [column.name for column in dataset.columns]
    picked = ", ".join(quote(name) for name in names)
    # The key is worked out first: a combined dataset's key is a row number (a window function,
    # which WHERE can't hold).
    sql = (
        f"SELECT * FROM (SELECT {picked}, left(trim({key}), 500) AS __key "
        f"FROM {quote(dataset.table_name)}) WHERE __key IN (SELECT unnest(?))"
    )
    try:
        with workspace.lock:
            records = workspace.connection.execute(sql, [list(row_ids)]).fetchall()
    except duckdb.Error:
        logger.exception("Could not copy the flagged rows of %s", dataset.name)
        return {}
    copies: dict[str, dict] = {}
    for record in records:  # key columns that aren't unique: the first row is kept
        copies.setdefault(record[-1], dict(zip(names, record[:-1])))
    return copies


def row_copies(workspace, dataset, row_ids) -> dict[str, dict]:
    """{row id: {column: value}} for these rows of the dataset, e.g.
    {"INV-7": {"Date": "2026-03-02", "Party": "Acme", "Amount": 19800}}.
    {} when they can't be read: the flags are still saved, just without the copy."""
    return {
        row_id: {name: _cell(value) for name, value in values.items()}
        for row_id, values in _raw_rows(workspace, dataset, row_ids).items()
    }


def _with_rows(workspace, dataset, columns: list[str], rows: list) -> tuple[list[str], list | None]:
    """The preview's flagged rows with every column of the row they flag, e.g.
    row_id, message, Date, Party, Amount, group_value, amount, details.
    A row column named like a rule column gets " (row)" (amount → "amount (row)").
    None when the rows can't be read."""
    lower = [column.lower() for column in columns]
    at = lower.index("row_id")
    found = _raw_rows(workspace, dataset, {display_value(row[at]) for row in rows})
    if not found:
        return columns, None
    names = [column.name for column in dataset.columns]
    shown = [f"{name} (row)" if name.lower() in lower else name for name in names]
    front = [lower.index("row_id"), lower.index("message")]
    back = [index for index in range(len(columns)) if index not in front]
    merged = []
    for row in rows:
        data = found.get(display_value(row[at]), {})
        merged.append(
            [row[index] for index in front]
            + [data.get(name) for name in names]
            + [row[index] for index in back]
        )
    return [columns[index] for index in front] + shown + [columns[index] for index in back], merged


def _save_flags(rule: Rule, dataset, found, workspace) -> tuple[int, int]:
    """New rows → open flags; rows seen again → updated (a cleared one opens again);
    open flags not seen this time → cleared. Waived flags stay waived.
    A flag about a single row keeps a copy of that row (row_data) as it was when flagged:
    it is taken when the flag is made or opens again, not on every run.
    Returns (rows flagged, rows skipped for an empty row_id)."""
    dataset_name = dataset.name
    names = [column.lower() for column in found.columns]
    position = {name: names.index(name) for name in OUTPUT_COLUMNS}
    extras = [
        (index, column)
        for index, column in enumerate(found.columns)
        if column.lower() not in OUTPUT_COLUMNS
    ]
    now = timezone.now()
    fresh: dict[str, dict] = {}
    empty = 0
    for row in found.rows:
        row_id = display_value(row[position["row_id"]]).strip()[:500]
        if not row_id:  # e.g. a blank key column: it can't be told apart from other rows
            empty += 1
            continue
        fresh[row_id] = {
            "group_value": display_value(row[position["group_value"]])[:500],
            "amount": _amount(row[position["amount"]]),
            "message": display_value(row[position["message"]])[:2000],
            "details": _details(row[position["details"]])[:4000],
            "extra": {column: display_value(row[index]) for index, column in extras},
        }
    if flags_single_rows(rule.sql):
        kept = set(
            Flag.objects.filter(rule=rule)  # no "row_id IN (…)": thousands of ids are too many
            .exclude(row_data={})
            .exclude(status=Flag.CLEARED)
            .values_list("row_id", flat=True)
        )
        copies = row_copies(workspace, dataset, [row_id for row_id in fresh if row_id not in kept])
        for row_id, values in fresh.items():
            if row_id in copies:  # kept, or not read → a flag keeps the copy it had
                values["row_data"] = copies[row_id]
    with transaction.atomic():
        # One run of a rule at a time (two users may load the same dataset name together).
        Rule.objects.select_for_update().filter(pk=rule.pk).exists()
        existing = {flag.row_id: flag for flag in Flag.objects.filter(rule=rule)}
        changed, added = [], []
        for row_id, values in fresh.items():
            flag = existing.get(row_id)
            if flag is None:
                added.append(
                    Flag(
                        rule=rule,
                        version=rule.version,
                        dataset_name=dataset_name,
                        row_id=row_id,
                        last_seen=now,
                        **values,
                    )
                )
                continue
            for name, value in values.items():
                setattr(flag, name, value)
            flag.version, flag.last_seen, flag.dataset_name = rule.version, now, dataset_name
            if flag.status == Flag.CLEARED:
                flag.status, flag.cleared_at = Flag.OPEN, None
            changed.append(flag)
        for row_id, flag in existing.items():
            if row_id not in fresh and flag.status == Flag.OPEN:
                flag.status, flag.cleared_at = Flag.CLEARED, now
                changed.append(flag)
        # A run in another request may have just added the same row (SQLite has no row locks).
        Flag.objects.bulk_create(added, batch_size=1000, ignore_conflicts=True)
        Flag.objects.bulk_update(
            changed,
            [
                "version",
                "dataset_name",
                "group_value",
                "amount",
                "message",
                "details",
                "extra",
                "row_data",
                "status",
                "last_seen",
                "cleared_at",
            ],
            batch_size=1000,
        )
    return len(fresh), empty


def rules_for(names) -> list[Rule]:
    """Active rules that read any of these dataset names."""
    wanted = {name.casefold() for name in names}
    return [
        rule
        for rule in Rule.objects.filter(active=True)
        if wanted & {name.casefold() for name in rule.datasets}
    ]


def run_after_load(request, workspace, datasets) -> list[dict]:
    """Run the active rules of datasets just loaded or refreshed (no AI).
    Returns [] or one result line for the upload panel, e.g. "2 rules ran: 37 rows flagged"."""
    if not conf.get("ALLOW_EXCEPTIONS") or not datasets or workspace is None:
        return []
    by = who(request)
    runs = [
        r for rule in rules_for(d.name for d in datasets) if (r := run_rule(workspace, rule, by))
    ]
    if not runs:
        return []
    flagged = sum(run.rows_flagged for run in runs if run.status == Rule.OK)
    bad = sum(run.status != Rule.OK for run in runs)
    text = f"{len(runs)} exception rule(s) ran: {flagged:,} rows flagged."
    if bad:
        text += f" {bad} failed or need attention."
    if flagged or bad:
        text += " See the Exceptions & Flags tab."
    return [{"ok": not (flagged or bad), "warn": True, "title": "Flags", "message": text}]


# ---------- saving ----------


def save_rule(
    draft: RuleDraft, name: str, scope: str, severity: str, active: bool, by: str
) -> Rule:
    """Save the draft as a new rule, or a new version of the rule it edits.
    Raises RuleGone when the rule it edits was deleted meanwhile."""
    with transaction.atomic():
        rule = None
        if draft.rule_id:
            rule = Rule.objects.select_for_update().filter(pk=draft.rule_id).first()
            if rule is None:
                logger.info("Rule %s was deleted while being edited", draft.rule_id)
                draft.rule_id = None  # saving again makes it a new rule
                raise RuleGone(
                    "Someone deleted this rule while you were editing it. "
                    "Press Save rule again to keep it as a new rule."
                )
        if rule is None:
            rule = Rule(created_by=by, version=1)
            action = "created"
        else:
            changed = (rule.sql, rule.settings) != (draft.sql, draft.settings)
            rule.version += 1 if changed else 0
            action = "changed"
        rule.name, rule.scope, rule.severity, rule.active = name, scope, severity, active
        rule.datasets = list(draft.dataset_names)
        rule.prompt, rule.sql, rule.explanation = draft.prompt, draft.sql, draft.explanation
        rule.settings, rule.required_columns = dict(draft.settings), dict(draft.columns)
        rule.check_kind, rule.check_form = draft.check_kind, dict(draft.check_form)
        if draft.preview is not None and draft.preview.columns:
            rule.output_columns = list(draft.preview.columns)
        rule.save()
        RuleVersion.objects.get_or_create(
            rule=rule,
            version=rule.version,
            defaults={
                "sql": rule.sql,
                "settings": rule.settings,
                "explanation": rule.explanation,
                "changed_by": by,
            },
        )
        AuditEntry.objects.create(
            who=by, action=action, rule=rule, text=f"{rule.name} (version {rule.version})"
        )
    logger.info("Rule %s %s by %s, version %s", rule.pk, action, by, rule.version)
    return rule


def waive(rule: Rule, flag_ids: list[int], reason: str, by: str) -> int:
    """Waive these open flags with a reason. Returns how many were waived."""
    now = timezone.now()
    with transaction.atomic():
        flags = list(Flag.objects.filter(rule=rule, pk__in=flag_ids).exclude(status=Flag.WAIVED))
        for flag in flags:
            flag.status, flag.waive_reason, flag.waived_by, flag.waived_at = (
                Flag.WAIVED,
                reason,
                by,
                now,
            )
        Flag.objects.bulk_update(flags, ["status", "waive_reason", "waived_by", "waived_at"])
        if flags:
            ids = ", ".join(flag.row_id for flag in flags[:20])
            AuditEntry.objects.create(
                who=by,
                action="waived",
                rule=rule,
                text=f"{len(flags)} row(s): {ids}. Reason: {reason}",
            )
    if flags:
        playbook.sync(rule, by)  # their task rows are waived too
    return len(flags)


def set_key(workspace, dataset, columns: list[str], by: str) -> int:
    """Set the columns that identify the dataset's rows. Flags already saved for this dataset
    name get their row ids changed to the new key (worked out from the loaded rows), so
    waived rows stay waived. Returns how many flags were changed."""
    old_sql = row_key_sql(dataset, key_columns(dataset.name))
    new_sql = row_key_sql(dataset, columns)
    renames: dict[str, str] = {}
    if old_sql != new_sql:
        with workspace.lock:
            pairs = workspace.connection.execute(
                f"SELECT {old_sql}, {new_sql} FROM {quote(dataset.table_name)}"
            ).fetchall()
        for old, new in pairs:
            renames.setdefault(old, new)
    changed = []
    with transaction.atomic():
        entries = list(DatasetKey.objects.filter(dataset_name__iexact=dataset.name))
        entry = entries[0] if entries else DatasetKey()
        DatasetKey.objects.filter(pk__in=[e.pk for e in entries[1:]]).delete()  # old case twins
        entry.dataset_name, entry.columns, entry.changed_by = dataset.name, columns, by
        entry.save()
        flags = list(Flag.objects.filter(dataset_name__iexact=dataset.name))
        # An id in use before or given out now is never handed out again, so the update
        # can't clash with the one-row-id-per-rule rule half way through.
        taken = {(flag.rule_id, flag.row_id) for flag in flags}
        for flag in flags:
            new_id = (renames.get(flag.row_id) or "").strip()[:500]
            if not new_id or new_id == flag.row_id or (flag.rule_id, new_id) in taken:
                continue  # not in the loaded rows, unchanged, or the new id is in use
            taken.add((flag.rule_id, new_id))
            flag.row_id = new_id
            changed.append(flag)
        Flag.objects.bulk_update(changed, ["row_id"], batch_size=1000)
        AuditEntry.objects.create(
            who=by,
            action="key",
            text=f"{dataset.name}: {' + '.join(columns) or 'row number'}"
            f" ({len(changed)} flagged row(s) renamed)",
        )
    logger.info("Key of %s set to %s, %s flags renamed", dataset.name, columns, len(changed))
    return len(changed)

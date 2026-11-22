"""Playbooks: what to do with a rule's flagged rows, as tasks. No AI after setup.

A playbook is a list of steps checked in order, like if / else-if / otherwise:

    1. if amount > 100000          → Investigate, one task per customer, Sales Head, approval
    2. otherwise                   → Review, one task for all rows, Sales Finance

After every run of the rule, `sync` puts each open flagged row that isn't in a task yet into
the task of the first step it matches (one open task per step + group, reused by later runs).
A row is put in a task only once; only if it cleared and later came back can it go in again.
Rows the data fixed (cleared) drop out of open tasks; a task closes when no open rows remain.
The AI may fill the playbook form from plain words once; conditions are checked here in Python.
"""

import json
import logging
import re
from datetime import date, datetime, timedelta

from django.db import transaction
from django.utils import timezone

from . import ai_assist, rules
from .ai_assist import AiError
from .models import AuditEntry, Flag, PlaybookAction, Rule, Task, TaskItem

logger = logging.getLogger(__name__)

OPS = ["=", "!=", ">", ">=", "<", "<=", "in", "not in", "between", "is null", "contains"]
OP_WORDS = {"==": "=", "<>": "!=", "not_in": "not in", "is_null": "is null", "is empty": "is null"}
ORDER_OPS = {">", ">=", "<", "<=", "between"}
TEXT_COLUMNS = ("row_id", "group_value", "message", "details")
MAX_STEPS = 10
MAX_PARTS = 10
MAX_TEMPLATE = 2000
MAX_TEMPLATE_ROWS = 200  # rows listed by {rows}
MAX_ASK = 2000
PLACEHOLDERS = ("group", "count", "total", "rows", "due", "assignee", "rule")

INSTRUCTIONS = """You turn a user's plain-English playbook into JSON. A playbook says what to do with the
rows a data check flagged. Answer with ONE JSON object and nothing else:
{"actions": [
  {"when": {"join": "and", "parts": [{"column": "<column>", "op": "<op>", "value": <value>}]},
   "otherwise": false,
   "task": "<what to do, e.g. Investigate>",
   "grouping": "all" | "group" | "row",
   "group_by": "<column, only for grouping group>",
   "assign_to": "<person or team>",
   "due_days": <whole days after the run>,
   "approval": true | false,
   "template": "<a message, only if the user asks for one>"}
]}
Steps are checked in order; the first step whose condition is true takes the row.
A last step {"otherwise": true} (with no parts) takes the rows no earlier step took.
grouping: "all" = one task for all its rows, "group" = one task per value of group_by, "row" = one task per row.
"join" is "and" or "or". op is one of: = != > >= < <= in, not in, between, is null, contains.
For in / not in, value is a list; for between, [low, high]; for is null, no value.
A template may use {group} {count} {total} {rows} {due} {assignee} {rule}.
If the request is unclear, answer {"question": "<one short question>"}.
If it cannot be done with these columns, answer {"error": "<short reason>"}.
"""


class PlaybookError(Exception):
    """A step can't be used as given. The message is shown to the user."""


# ---------- columns and checking ----------


def columns_of(rule: Rule) -> list[str]:
    """The columns each flagged row of this rule has, e.g. row_id … details, item."""
    names = list(rule.output_columns)
    if not names:  # saved before 11b and not run since: guess from a flag
        flag = rule.flags.exclude(extra={}).first()
        names = list(rules.OUTPUT_COLUMNS) + (list(flag.extra) if flag else [])
    standard = set(rules.OUTPUT_COLUMNS)
    return list(dict.fromkeys(n.lower() if n.lower() in standard else n for n in names))


def _text(value, limit: int) -> str:
    return " ".join(str("" if value is None else value).split())[:limit]


def _number(text, column: str, where: str) -> int | float:
    if isinstance(text, int | float) and not isinstance(text, bool):
        return text
    try:
        number = float(str(text).replace(",", "").strip())
    except ValueError as error:
        raise PlaybookError(f"{where}: “{column}” needs a number, not “{text}”.") from error
    return int(number) if number.is_integer() else number


LIST_SEPARATOR = re.compile(r"\s*;\s*|,\s+")
THOUSANDS = re.compile(
    r"^[+-]?(\d{1,3}(,\d{3})+|\d{1,2}(,\d{2})+,\d{3})(\.\d+)?$"
)  # 1,500 or 1,00,000


def _values(value) -> list[str]:
    """A typed list: "A, B, C", "A;B" or "A,B". "10,000, 50,000" is two numbers, and a
    lone "1,500" is one number, not 1 and 500."""
    if isinstance(value, list):
        items = value
    else:
        text = str("" if value is None else value).strip()
        items = [
            piece
            for chunk in LIST_SEPARATOR.split(text)
            for piece in ([chunk] if THOUSANDS.match(chunk.strip()) else chunk.split(","))
        ]
    return [text for item in items if (text := _text(item, 200))]


def _part(part, spelled: dict, where: str) -> dict:
    if not isinstance(part, dict):
        raise PlaybookError(f"{where}: a condition was not understood.")
    name = _text(part.get("column"), 100)
    column = spelled.get(name.casefold())
    if column is None:
        raise PlaybookError(
            f"{where}: “{name}” is not a column of the flagged rows. "
            f"Use one of: {', '.join(spelled.values())}."
        )
    op = str(part.get("op") or "").strip().lower()
    op = OP_WORDS.get(op, op)
    if op not in OPS:
        raise PlaybookError(f"{where}: “{op}” is not a comparison. Use one of: {', '.join(OPS)}.")
    is_number = column == "amount"
    if is_number and op == "contains":
        raise PlaybookError(f"{where}: “contains” is for text; amount is a number.")
    value = part.get("value")
    if op == "is null":
        value = None
    elif op in ("in", "not in", "between"):
        value = _values(value)[:100]
        if op == "between" and len(value) != 2:
            raise PlaybookError(f"{where}: “between” needs two values, e.g. 10, 20.")
        if not value:
            raise PlaybookError(f"{where}: list the values for “{column} {op}”, e.g. A, B, C.")
        if is_number:
            value = [_number(item, column, where) for item in value]
    else:
        value = _text(value, 200)
        if not value:
            raise PlaybookError(f"{where}: give a value for “{column} {op}”.")
        if is_number:
            value = _number(value, column, where)
    return {"column": column, "op": op, "value": value}


def check(raw, columns: list[str]) -> list[dict]:
    """The playbook steps from the form (or the AI), checked and tidied. Raises PlaybookError."""
    if not isinstance(raw, list):
        raise PlaybookError("The playbook was not understood. Reload the page and try again.")
    if len(raw) > MAX_STEPS:
        raise PlaybookError(f"Use at most {MAX_STEPS} steps.")
    spelled = {column.casefold(): column for column in columns}
    clean = []
    for number, item in enumerate(raw, 1):
        where = f"Step {number}"
        if not isinstance(item, dict):
            raise PlaybookError(f"{where} was not understood.")
        task = _text(item.get("task"), 200)
        if not task:
            raise PlaybookError(f"{where}: say what to do, e.g. Investigate.")
        otherwise = bool(item.get("otherwise"))
        when = item.get("when") if isinstance(item.get("when"), dict) else {}
        join = str(when.get("join") or "and").lower()
        if join not in ("and", "or"):
            raise PlaybookError(f"{where}: join conditions with “and” or “or”.")
        raw_parts = when.get("parts") if isinstance(when.get("parts"), list) else []
        parts = []
        if otherwise:
            if number != len(raw):
                raise PlaybookError(f"{where}: “Otherwise” must be the last step.")
        elif not raw_parts:
            raise PlaybookError(
                f"{where}: add a condition (e.g. amount > 100), or make it the “Otherwise” step."
            )
        elif len(raw_parts) > MAX_PARTS:
            raise PlaybookError(f"{where}: use at most {MAX_PARTS} conditions.")
        else:
            parts = [_part(part, spelled, where) for part in raw_parts]
        grouping = str(item.get("grouping") or PlaybookAction.ALL)
        if grouping not in dict(PlaybookAction.GROUPINGS):
            raise PlaybookError(f"{where}: pick how to group rows into tasks.")
        group_by = ""
        if grouping == PlaybookAction.GROUP:
            group_by = spelled.get(_text(item.get("group_by") or "group_value", 100).casefold(), "")
            if not group_by:
                raise PlaybookError(
                    f"{where}: group by a column of the flagged rows: {', '.join(columns)}."
                )
        try:
            due_days = int(str(item.get("due_days", 3)).strip() or 0)
        except ValueError as error:
            raise PlaybookError(f"{where}: “due in” must be whole days, e.g. 3.") from error
        if not 0 <= due_days <= 365:
            raise PlaybookError(f"{where}: “due in” must be 0 to 365 days.")
        clean.append(
            {
                "when": {"join": join, "parts": parts},
                "otherwise": otherwise,
                "task": task,
                "grouping": grouping,
                "group_by": group_by,
                "assign_to": _text(item.get("assign_to"), 150),
                "due_days": due_days,
                "approval": bool(item.get("approval")),
                "template": str(item.get("template") or "").strip()[:MAX_TEMPLATE],
            }
        )
    return clean


def to_actions(rule: Rule, clean: list[dict]) -> list[PlaybookAction]:
    """Checked steps as (unsaved) PlaybookActions."""
    return [
        PlaybookAction(
            rule=rule,
            order=order,
            condition=step["when"],
            is_otherwise=step["otherwise"],
            task=step["task"],
            grouping=step["grouping"],
            group_by=step["group_by"],
            assign_to=step["assign_to"],
            due_days=step["due_days"],
            needs_approval=step["approval"],
            template=step["template"],
        )
        for order, step in enumerate(clean, 1)
    ]


def _shown(value) -> str:
    if isinstance(value, list):
        return ", ".join(_shown(item) for item in value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value)


def to_form(actions) -> list[dict]:
    """Saved steps as the form's data (values as the user types them)."""
    return [
        {
            "when": {
                "join": action.condition.get("join", "and"),
                "parts": [
                    {"column": part["column"], "op": part["op"], "value": _shown(part["value"])}
                    for part in action.condition.get("parts", [])
                ],
            },
            "otherwise": action.is_otherwise,
            "task": action.task,
            "grouping": action.grouping,
            "group_by": action.group_by,
            "assign_to": action.assign_to,
            "due_days": action.due_days,
            "approval": action.needs_approval,
            "template": action.template,
        }
        for action in actions
    ]


def describe(action: PlaybookAction) -> str:
    """ "If amount > 100000: Investigate, one task per group_value, for Sales Head, due in 3 days"."""
    if action.is_otherwise:
        head = "Otherwise"
    else:
        join = f" {action.condition.get('join', 'and')} "
        head = "If " + join.join(
            f"{part['column']} {part['op']}"
            + (f" {_shown(part['value'])}" if part["op"] != "is null" else "")
            for part in action.condition.get("parts", [])
        )
    grouping = {
        PlaybookAction.ALL: "one task for all rows",
        PlaybookAction.GROUP: f"one task per {action.group_by}",
        PlaybookAction.ROW: "one task per row",
    }[action.grouping]
    text = f"{head}: {action.task}, {grouping}"
    if action.assign_to:
        text += f", for {action.assign_to}"
    text += f", due in {action.due_days} day(s)"
    if action.needs_approval:
        text += ", approval needed"
    return text


# ---------- matching rows ----------


def _value_of(flag: Flag, column: str):
    if column in TEXT_COLUMNS:
        return getattr(flag, column)
    if column == "amount":
        return flag.amount
    return flag.extra.get(column)


def _as_number(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


DATE_FORMATS = ("%d-%m-%Y", "%Y-%m-%d", "%d-%m-%Y %H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S")


def _as_date(value) -> datetime | None:
    """A date as the app shows it (31-01-2026) or as typed (2026-01-31), else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    for pattern in DATE_FORMATS:
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    return None


def _same_kind(actual, wanted):
    """Both values as numbers, else both as dates, else None."""
    left, right = _as_number(actual), _as_number(wanted)
    if left is not None and right is not None:
        return left, right
    left, right = _as_date(actual), _as_date(wanted)
    if left is not None and right is not None:
        return left, right
    return None


def _equal(actual, wanted) -> bool:
    pair = _same_kind(actual, wanted)
    if pair is not None:
        return pair[0] == pair[1]
    return str(actual).strip().casefold() == str(wanted).strip().casefold()


def _compare(actual, wanted) -> int | None:
    """-1, 0 or 1: numbers as numbers, dates (31-01-2026 or 2026-01-31) as dates, else text.
    None when a number or date is wanted and the row's value isn't one."""
    pair = _same_kind(actual, wanted)
    if pair is not None:
        left, right = pair
        return (left > right) - (left < right)
    if isinstance(wanted, int | float) or _as_date(wanted) is not None:
        return None
    left_text, right_text = str(actual).strip().casefold(), str(wanted).strip().casefold()
    return (left_text > right_text) - (left_text < right_text)


def _passes(part: dict, flag: Flag) -> bool:
    actual, op, wanted = _value_of(flag, part["column"]), part["op"], part["value"]
    empty = actual is None or str(actual).strip() == ""
    if op == "is null":
        return empty
    if op in ("in", "not in"):
        hit = not empty and any(_equal(actual, item) for item in wanted)
        return hit if op == "in" else not hit
    if op in ("=", "!="):
        same = not empty and _equal(actual, wanted)
        return same if op == "=" else not same
    if empty:
        return False
    if op == "contains":
        return str(wanted).casefold() in str(actual).casefold()
    if op == "between":
        low, high = _compare(actual, wanted[0]), _compare(actual, wanted[1])
        return low is not None and high is not None and low >= 0 and high <= 0
    order = _compare(actual, wanted)
    if order is None:
        return False
    return {">": order > 0, ">=": order >= 0, "<": order < 0, "<=": order <= 0}[op]


def matches(condition: dict, flag: Flag) -> bool:
    parts = condition.get("parts", [])
    test = all if condition.get("join", "and") == "and" else any
    return bool(parts) and test(_passes(part, flag) for part in parts)


def pick(actions, flag: Flag) -> PlaybookAction | None:
    """The first step whose condition the row meets (or the otherwise step), else None."""
    for action in actions:
        if action.is_otherwise or matches(action.condition, flag):
            return action
    return None


def group_key(action: PlaybookAction, flag: Flag) -> str:
    if action.grouping == PlaybookAction.ROW:
        return flag.row_id
    if action.grouping == PlaybookAction.GROUP:
        return _shown(_value_of(flag, action.group_by))[:500]
    return ""


def task_title(action: PlaybookAction, key: str) -> str:
    if action.grouping == PlaybookAction.ALL:
        return f"{action.task}: all rows"[:300]
    if action.grouping == PlaybookAction.ROW:
        return f"{action.task}: row {key}"[:300]
    return f"{action.task}: {key or '(blank)'}"[:300]


def _free_flags(rule: Rule):
    """Open flagged rows not in a task yet (or back after clearing)."""
    return Flag.objects.filter(rule=rule, status=Flag.OPEN).exclude(task_items__current=True)


def split(rule: Rule, actions: list[PlaybookAction]) -> dict:
    """How today's free open rows would go: per step its rows, the new tasks and the open
    tasks they would join (steps are saved in place by order); rows with no task."""
    steps = [{"text": describe(action), "rows": 0, "keys": set()} for action in actions]
    no_task = 0
    for flag in _free_flags(rule):
        action = pick(actions, flag)
        if action is None:
            no_task += 1
            continue
        step = steps[actions.index(action)]
        step["rows"] += 1
        step["keys"].add(group_key(action, flag))
    open_keys = set(
        Task.objects.filter(rule=rule, action__isnull=False)
        .exclude(status=Task.CLOSED)
        .values_list("action__order", "group_key")
    )
    in_tasks = (
        Flag.objects.filter(rule=rule, status=Flag.OPEN, task_items__current=True)
        .distinct()
        .count()
    )
    shown = []
    for order, step in enumerate(steps, 1):
        joins = sum((order, key) in open_keys for key in step["keys"])
        shown.append(
            {
                "text": step["text"],
                "rows": step["rows"],
                "tasks": len(step["keys"]) - joins,
                "joins": joins,
            }
        )
    return {"steps": shown, "no_task": no_task, "in_tasks": in_tasks}


def saved_problem(rule: Rule) -> str:
    """Why the saved playbook can't be used now (e.g. a column it uses is gone), or ""."""
    actions = list(rule.actions.all())
    if not actions:
        return ""
    try:
        check(to_form(actions), columns_of(rule))
    except PlaybookError as error:
        return str(error)
    return ""


# ---------- tasks ----------


def _add_items(task: Task, flags: list[Flag]) -> None:
    known = {item.flag_id: item for item in task.items.filter(flag__in=flags)}
    again = []
    for flag in flags:
        item = known.get(flag.pk)
        if item is not None:  # cleared from this task earlier and back now
            item.status, item.current, item.done_by, item.done_at = TaskItem.OPEN, True, "", None
            again.append(item)
    TaskItem.objects.bulk_update(again, ["status", "current", "done_by", "done_at"])
    TaskItem.objects.bulk_create(
        [TaskItem(task=task, flag=flag) for flag in flags if flag.pk not in known],
        batch_size=1000,
    )


def _make_tasks(rule: Rule, by: str) -> int:
    """Put free rows in the open task of their step + group, making missing tasks.
    A few queries in all, however many rows (one task per row may mean thousands)."""
    actions = list(rule.actions.all())
    if not actions:
        return 0
    buckets: dict[tuple[int, str], list[Flag]] = {}
    for flag in _free_flags(rule):
        action = pick(actions, flag)
        if action is not None:
            buckets.setdefault((action.pk, group_key(action, flag)), []).append(flag)
    if not buckets:
        return 0
    by_id = {action.pk: action for action in actions}
    open_tasks = {
        (task.action_id, task.group_key): task
        for task in Task.objects.filter(rule=rule, action__in=actions).exclude(status=Task.CLOSED)
    }
    today = timezone.localdate()
    missing = [
        Task(
            rule=rule,
            action=by_id[action_id],
            group_key=key,
            title=task_title(by_id[action_id], key),
            assign_to=by_id[action_id].assign_to,
            due_date=today + timedelta(days=by_id[action_id].due_days),
            status=Task.WAITING if by_id[action_id].needs_approval else Task.OPEN,
            needs_approval=by_id[action_id].needs_approval,
            template=by_id[action_id].template,
            created_by=by,
        )
        for action_id, key in buckets
        if (action_id, key) not in open_tasks
    ]
    Task.objects.bulk_create(missing, batch_size=500)
    if any(task.pk is None for task in missing):  # a database that doesn't return ids
        missing = list(Task.objects.filter(rule=rule).exclude(status=Task.CLOSED))
    open_tasks.update({(task.action_id, task.group_key): task for task in missing})
    # Rows that left one of these tasks earlier (cleared) and are back: reuse their item.
    earlier = {
        (item.task_id, item.flag_id): item
        for item in TaskItem.objects.filter(
            task__in=[task for task in open_tasks.values() if task.pk], current=False
        )
    }
    again, added = [], []
    for bucket, flags in buckets.items():
        task = open_tasks[bucket]
        for flag in flags:
            item = earlier.get((task.pk, flag.pk))
            if item is None:
                added.append(TaskItem(task=task, flag=flag))
            else:
                item.status, item.current, item.done_by, item.done_at = (
                    TaskItem.OPEN,
                    True,
                    "",
                    None,
                )
                again.append(item)
    TaskItem.objects.bulk_update(
        again, ["status", "current", "done_by", "done_at"], batch_size=1000
    )
    TaskItem.objects.bulk_create(added, batch_size=1000)
    return len(again) + len(added)


def _close_finished(rule: Rule) -> None:
    Task.objects.filter(rule=rule).exclude(status=Task.CLOSED).exclude(
        items__status=TaskItem.OPEN
    ).update(status=Task.CLOSED, closed_at=timezone.now())


def sync(rule: Rule, by: str) -> int:
    """Bring the rule's tasks in line with its flags (after a run, a waive, a playbook save).
    Returns how many rows were put in tasks."""
    with transaction.atomic():
        Rule.objects.select_for_update().filter(pk=rule.pk).exists()  # one at a time
        items = TaskItem.objects.filter(task__rule=rule)
        # Rows the data fixed: out of open tasks, and free to be tasked again if they come back.
        items.filter(current=True, status=TaskItem.OPEN, flag__status=Flag.CLEARED).update(
            status=TaskItem.CLEARED
        )
        items.filter(current=True, flag__status=Flag.CLEARED).update(current=False)
        # Rows waived (on the rule page or in another task).
        items.filter(status=TaskItem.OPEN, flag__status=Flag.WAIVED).update(status=TaskItem.WAIVED)
        problem = saved_problem(rule)
        added = 0 if problem else _make_tasks(rule, by)
        _close_finished(rule)
    if problem:  # e.g. the rule no longer returns a column a step uses: make no wrong tasks
        logger.info("Rule %s: playbook not applied: %s", rule.pk, problem)
    if added:
        logger.info("Rule %s: %s row(s) put in tasks", rule.pk, added)
    return added


def save_playbook(rule: Rule, clean: list[dict], by: str) -> int:
    """Save the steps (the rule's version stays) and make today's tasks. Returns rows tasked.
    Steps are kept in place by their order, so open tasks of step 2 stay step 2's."""
    new = to_actions(rule, clean)
    with transaction.atomic():
        old = list(rule.actions.all())
        for position, action in enumerate(new):
            if position < len(old):
                action.pk = old[position].pk
        PlaybookAction.objects.filter(pk__in=[a.pk for a in old[len(new) :]]).delete()
        for action in new:
            action.save()
        AuditEntry.objects.create(
            who=by,
            action="playbook",
            rule=rule,
            text="; ".join(describe(action) for action in new)[:4000] or "removed",
        )
    logger.info("Playbook of rule %s saved by %s: %s step(s)", rule.pk, by, len(new))
    return sync(rule, by)


def make_task(rule: Rule, flag_ids, title: str, assign_to: str, due: date | None, by: str):
    """A task by hand from ticked open rows. Rows already in an open task are skipped.
    Returns (task or None, skipped [(row_id, task id)])."""
    with transaction.atomic():
        Rule.objects.select_for_update().filter(pk=rule.pk).exists()
        flags = list(Flag.objects.filter(rule=rule, pk__in=flag_ids, status=Flag.OPEN))
        busy = {
            item.flag_id: item.task_id
            for item in TaskItem.objects.filter(
                flag__in=flags, current=True, status=TaskItem.OPEN
            ).exclude(task__status=Task.CLOSED)
        }
        skipped = [(flag.row_id, busy[flag.pk]) for flag in flags if flag.pk in busy]
        free = [flag for flag in flags if flag.pk not in busy]
        if not free:
            return None, skipped
        # A row done in an old task and picked again: this task is now its current one.
        TaskItem.objects.filter(flag__in=free, current=True).update(current=False)
        task = Task.objects.create(
            rule=rule, title=title, assign_to=assign_to, due_date=due, created_by=by
        )
        _add_items(task, free)
        AuditEntry.objects.create(
            who=by, action="task made", rule=rule, text=f"#{task.pk} {title}: {len(free)} row(s)"
        )
    return task, skipped


def approve(task: Task, by: str) -> bool:
    with transaction.atomic():
        updated = Task.objects.filter(pk=task.pk, status=Task.WAITING).update(
            status=Task.OPEN, approved_by=by, approved_at=timezone.now()
        )
        if updated:
            AuditEntry.objects.create(
                who=by, action="approved", rule=task.rule, text=f"#{task.pk} {task.title}"
            )
    return bool(updated)


def mark_done(task: Task, item_ids, by: str) -> int:
    """Mark these open rows of an open (approved) task done. Returns how many."""
    if task.status != Task.OPEN:
        return 0
    with transaction.atomic():
        count = task.items.filter(pk__in=item_ids, status=TaskItem.OPEN).update(
            status=TaskItem.DONE, done_by=by, done_at=timezone.now()
        )
        if count:
            AuditEntry.objects.create(
                who=by, action="done", rule=task.rule, text=f"#{task.pk}: {count} row(s)"
            )
        _close_finished(task.rule)
    return count


def waive_items(task: Task, item_ids, reason: str, by: str) -> int:
    """Waive these rows (the flags too, everywhere). Returns how many."""
    flag_ids = list(
        task.items.filter(pk__in=item_ids, status=TaskItem.OPEN).values_list("flag_id", flat=True)
    )
    return rules.waive(task.rule, flag_ids, reason, by) if flag_ids else 0


def fill_template(task: Task, items) -> str:
    """The task's message with {group}, {count}, {total}, {rows} … filled in."""
    if not task.template:
        return ""
    flags = [item.flag for item in items if item.status == TaskItem.OPEN] or [
        item.flag for item in items
    ]
    total = sum(flag.amount or 0 for flag in flags)
    lines = [
        f"- {flag.row_id}: {flag.message}"
        + (f" ({_shown(flag.amount)})" if flag.amount is not None else "")
        for flag in flags[:MAX_TEMPLATE_ROWS]
    ]
    if len(flags) > MAX_TEMPLATE_ROWS:
        lines.append(f"… and {len(flags) - MAX_TEMPLATE_ROWS} more (see the CSV)")
    groups = {flag.group_value for flag in flags}
    per_group = task.action is not None and task.action.grouping == PlaybookAction.GROUP
    values = {
        # Per group: the group (e.g. Acme). Else the rows' group_value when they share one.
        "group": task.group_key if per_group else (groups.pop() if len(groups) == 1 else ""),
        "count": f"{len(flags):,}",
        "total": f"{total:,.2f}",
        "rows": "\n".join(lines),
        "due": task.due_date.strftime("%d-%m-%Y") if task.due_date else "",
        "assignee": task.assign_to,
        "rule": task.rule.name,
    }
    text = task.template
    for name in PLACEHOLDERS:
        text = text.replace("{" + name + "}", values[name])
    return text


# ---------- the AI fills the form ----------


def ask(workspace, rule: Rule, text: str) -> list[dict]:
    """The AI's playbook for these words, as form data (not yet checked). Raises AiError.
    Only column names and the rule's own description are sent, never data rows."""
    settings = workspace.ai_settings if workspace is not None else None
    if settings is None:
        raise AiError("Save the AI service's address, key and model first (on the Ask AI page).")
    about = (
        f'The check is "{rule.name}": {rule.explanation}\n'
        "Columns of each flagged row: "
        + ", ".join(columns_of(rule))
        + ". row_id identifies the row, group_value is who or what it belongs to "
        "(e.g. customer), amount is the money at stake."
    )
    messages = [
        {"role": "system", "content": INSTRUCTIONS + "\n" + about},
        {"role": "user", "content": text},
    ]
    answer = ai_assist.parse_answer(ai_assist.ask(settings, messages))
    if answer.get("question"):
        raise AiError(f"The AI asks: {str(answer['question'])[:300]}")
    steps = answer.get("actions")
    if not isinstance(steps, list) or not steps:
        raise AiError("The AI did not send any steps. Try again in other words.")
    logger.info("AI filled the playbook of rule %s: %s", rule.pk, json.dumps(steps)[:500])
    spelled = {column.casefold(): column for column in columns_of(rule)}
    return [_form_step(step, spelled) for step in steps[:MAX_STEPS] if isinstance(step, dict)]


def _column_name(name, spelled: dict) -> str:
    """The rule's own spelling of a column (amount, not Amount); unknown names stay."""
    text = _text(name, 100)
    return spelled.get(text.casefold(), text)


def _form_step(step: dict, spelled: dict) -> dict:
    """One AI step as form data: every field present, values as text the user can edit,
    columns and comparisons spelled as the form's lists have them."""
    when = step.get("when") if isinstance(step.get("when"), dict) else {}
    parts = when.get("parts") if isinstance(when.get("parts"), list) else []
    return {
        "when": {
            "join": "or" if str(when.get("join")).lower() == "or" else "and",
            "parts": [
                {
                    "column": _column_name(part.get("column"), spelled),
                    "op": OP_WORDS.get(op := str(part.get("op", "")).strip().lower(), op),
                    "value": _shown(part.get("value")),
                }
                for part in parts[:MAX_PARTS]
                if isinstance(part, dict)
            ],
        },
        "otherwise": bool(step.get("otherwise")),
        "task": _text(step.get("task"), 200),
        "grouping": str(step.get("grouping") or PlaybookAction.ALL),
        "group_by": _column_name(step.get("group_by") or "group_value", spelled),
        "assign_to": _text(step.get("assign_to"), 150),
        "due_days": step.get("due_days", 3),
        "approval": bool(step.get("approval")),
        "template": str(step.get("template") or "")[:MAX_TEMPLATE],
    }

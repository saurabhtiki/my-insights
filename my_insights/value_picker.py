"""The value picker: field → measure (→ number format, "Only rows where" tests), used by
cards, multi-row cards and a note's ＋ Insert value.

The picker is a piece of a form, re-drawn by the server on every change (htmx), so it only
ever offers what fits: pick `Branch` (text) and Average is not in the measure list.

    card     one value, its own tests
    multi    1 to 4 values, an optional Group by, lines to show, its own tests
    note     one value, its own tests and a label; "Insert" sends the value to the note
             editor (event "note-insert"), which puts {label} at the cursor

Its form fields start with a prefix (e.g. "c_"), so several pickers live in one form:
    c_dataset  c_count  c_v0_column  c_v0_agg  c_v0_format
    c_fcount   c_f0_column  c_f0_op  c_f0_a  c_f0_b  c_f0_values (ticked)
    c_group  c_lines  c_label  c_action (add_value, remove_value:1, add_filter, …)
"""

import json
import logging
import re
from dataclasses import asdict, dataclass, field

from django.http import HttpResponse, QueryDict
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.http import require_GET

from . import dashboard as dash
from . import measures, querying
from .query_views import _number, _tick_choices
from .views import home_after_expiry
from .workspace import CardValue, FilterItem, current_workspace

logger = logging.getLogger(__name__)

MODES = {"card": 1, "multi": dash.MAX_CARD_VALUES, "note": 1}
PREFIX_PATTERN = re.compile(r"[a-z][a-z0-9]{0,10}_")
DATASET_FIELD_PATTERN = re.compile(r"t\d{1,9}_dataset")
LABEL_LENGTH = querying.MAX_NAME_LENGTH
ROWS_LABEL = "Number of rows"


@dataclass
class Picked:
    dataset: object = None
    values: list[CardValue] = field(default_factory=list)
    filters: list[FilterItem] = field(default_factory=list)
    group_by: str = ""
    line_count: int = 10
    label: str = ""
    action: str = ""


def clean_label(text: str) -> str:
    """A note value's name: one line, no braces (they mark it in the text)."""
    return " ".join((text or "").replace("{", "").replace("}", "").split())[:LABEL_LENGTH]


def _datasets(workspace) -> list:
    return sorted(workspace.datasets.values(), key=lambda dataset: dataset.name.casefold())


def _filter_fields(dataset) -> list:
    """Fields a test can use: not broken, not total formulas."""
    return dash.usable_fields(dataset)


def _first_field(fields) -> str:
    """A new value's field: the first number (to add up), else the first field."""
    number = next((info for info in fields if info.kind_class == "number"), None)
    found = number or (fields[0] if fields else None)
    return found.name if found else dash.ROWS


def _read_value(data, prefix: str, index: int, catalog: dict, fields) -> CardValue:
    column = data.get(f"{prefix}v{index}_column", "")
    info = catalog.get(column)
    if column != dash.ROWS and (info is None or info.error):
        column = _first_field(fields)
        info = catalog.get(column)
    choices = dash.measure_choices(info if column != dash.ROWS else None)
    keys = [key for key, _, _ in choices]
    agg = data.get(f"{prefix}v{index}_agg", "")
    if agg not in keys:
        wanted = measures.default_for(info.kind_class) if info is not None else "rows"
        agg = wanted if wanted in keys else keys[0]
    number_format = data.get(f"{prefix}v{index}_format", "")
    if number_format not in querying.FORMAT_KEYS:
        number_format = ""
    return CardValue(column, agg, "", number_format)


def _read_filter(data, prefix: str, index: int, usable: dict, fields) -> FilterItem:
    key = f"{prefix}f{index}"
    column = data.get(f"{key}_column", "")
    if column not in usable:
        column = fields[0].name
    kind = usable[column].kind_class
    op = data.get(f"{key}_op", "")
    if op not in {op_key for op_key, _ in querying.FILTER_OPS[kind]}:
        op = querying.DEFAULT_OP[kind]
    if op in ("in", "not_in"):
        values = list(dict.fromkeys(data.getlist(f"{key}_values")))[: querying.MAX_TICK_VALUES]
    else:
        values = [data.get(f"{key}_a", "")[:200], data.get(f"{key}_b", "")[:200]]
    return FilterItem(f"f{index}", column, "", op, [value[:200] for value in values])


def read_picker(workspace, data, prefix: str, mode: str, dataset_field: str = "") -> Picked:
    """What a picker's fields say, made to fit: a field that is gone → the first one, a
    measure that doesn't fit the field → its usual one. Its action (＋ / ✕) is done here."""
    raw = data.get(dataset_field or f"{prefix}dataset")
    dataset = workspace.datasets.get(_number(raw))
    if raw is None and not dataset_field:  # a new picker: the first dataset
        dataset = next(iter(_datasets(workspace)), None)
    picked = Picked(dataset, action=data.get(f"{prefix}action", ""))
    if dataset is None:
        return picked
    catalog = querying.field_catalog(dataset)
    fields = dash.pick_fields(dataset)
    action, _, target = picked.action.partition(":")
    most = MODES[mode]
    count = max(1, min(_number(data.get(f"{prefix}count")) or 1, most))
    picked.values = [_read_value(data, prefix, i, catalog, fields) for i in range(count)]
    if action == "add_value" and len(picked.values) < most:
        picked.values.append(_read_value(QueryDict(), prefix, 0, catalog, fields))
    elif action == "remove_value" and len(picked.values) > 1:
        index = _number(target)
        if index is not None and 0 <= index < len(picked.values):
            picked.values.pop(index)

    tests = _filter_fields(dataset)
    usable = {info.name: info for info in tests}
    if tests:
        count = max(0, min(_number(data.get(f"{prefix}fcount")) or 0, dash.MAX_OWN_FILTERS))
        picked.filters = [_read_filter(data, prefix, i, usable, tests) for i in range(count)]
        if action == "add_filter" and len(picked.filters) < dash.MAX_OWN_FILTERS:
            picked.filters.append(
                _read_filter(QueryDict(), prefix, len(picked.filters), usable, tests)
            )
        elif action == "remove_filter":
            index = _number(target)
            if index is not None and 0 <= index < len(picked.filters):
                picked.filters.pop(index)
        for index, item in enumerate(picked.filters):  # keys follow the order shown
            item.key = f"f{index}"

    group = data.get(f"{prefix}group", "")
    picked.group_by = group if mode == "multi" and group in usable else ""
    lines = _number(data.get(f"{prefix}lines"))
    picked.line_count = max(1, min(lines or 10, dash.MAX_LINES))
    picked.label = clean_label(data.get(f"{prefix}label", ""))
    return picked


def ready_filters(picked: Picked) -> list[FilterItem]:
    """The tests filled in enough to use (an empty one is left out, never saved)."""
    return [item for item in picked.filters if dash.filter_ready(item)]


def picked_problem(picked: Picked) -> str:
    """Why the picked values can't be added ("" when they can)."""
    if picked.dataset is None:
        return "Upload data first: a card picks a field of a dataset."
    catalog = querying.field_catalog(picked.dataset)
    for value in picked.values:
        problem = dash.value_problem(value, catalog, picked.dataset.name)
        if problem:
            return problem
    return "" if picked.values else "Pick a field and a measure."


def picker_context(workspace, picked: Picked, prefix: str, mode: str, dataset_field="") -> dict:
    dataset = picked.dataset
    url = reverse("my_insights:value_picker") + f"?mode={mode}&prefix={prefix}"
    if dataset_field:
        url += f"&dataset_field={dataset_field}"
    context = {
        "p": prefix,
        "mode": mode,
        "url": url,
        "dataset_field": dataset_field,
        "dataset": dataset,
        "datasets": _datasets(workspace),
        "max_values": MODES[mode],
        "max_filters": dash.MAX_OWN_FILTERS,
        "max_lines": dash.MAX_LINES,
        "formats": querying.NUMBER_FORMATS,
        "picked": picked,
        "rows_field": dash.ROWS,
        "rows_label": ROWS_LABEL,
    }
    if dataset is None:
        return context
    catalog = querying.field_catalog(dataset)
    fields = dash.pick_fields(dataset)
    context["fields"] = [
        {
            "name": info.name,
            "text": ("ƒ " if info.calculated else "") + info.name,
            "help": querying.KIND_WORDS.get(info.kind, info.kind)
            + (f", calculated: {info.formula}" if info.calculated else ""),
        }
        for info in fields
    ]
    context["values"] = [
        {
            "index": index,
            "value": value,
            "measures": dash.measure_choices(
                catalog.get(value.column) if value.column != dash.ROWS else None
            ),
            "is_number": value.agg != "rows"
            and querying.value_kind(dash.value_item(value, "c", catalog), catalog.get(value.column))
            in ("integer", "number"),
            "name": dash.default_label(value, catalog),
        }
        for index, value in enumerate(picked.values)
    ]
    tests = _filter_fields(dataset)
    usable = {info.name: info for info in tests}
    context["filter_fields"] = tests
    context["group_fields"] = tests
    rows = []
    for item in picked.filters:
        kind = usable[item.column].kind_class if item.column in usable else ""
        row = {
            "item": item,
            "key": f"{prefix}{item.key}",
            "kind": kind,
            "ops": querying.FILTER_OPS.get(kind, []),
            "a": item.values[0] if item.values else "",
            "b": item.values[1] if len(item.values) > 1 else "",
        }
        if item.op in ("in", "not_in"):
            row["choices"] = _tick_choices(workspace, dataset, item.column, item.values)
        rows.append(row)
    context["filter_rows"] = rows
    if picked.values:
        context["default_label"] = dash.default_label(picked.values[0], catalog)
    return context


def picker_html(workspace, picked: Picked, prefix: str, mode: str) -> str:
    """The picker drawn into a page (e.g. the Add block box) before any change."""
    context = picker_context(workspace, picked, prefix, mode)
    return render_to_string("my_insights/partials/value_picker.html", context)


def note_value(picked: Picked) -> dict:
    """The value a note's Insert sends to its editor (and the editor saves as JSON)."""
    catalog = querying.field_catalog(picked.dataset)
    value = picked.values[0]
    value.label = picked.label or dash.default_label(value, catalog)
    value.filters = ready_filters(picked)
    return asdict(value)


@require_GET
def value_picker(request):
    """The picker, re-drawn after a change. A note's "Insert" also sends the value."""
    workspace, expired = current_workspace(request)
    if workspace is None:
        target = home_after_expiry() if expired else None
        url = target.url if target else reverse("my_insights:home")
        return HttpResponse(status=204, headers={"HX-Redirect": url})
    mode = request.GET.get("mode", "")
    prefix = request.GET.get("prefix", "")
    dataset_field = request.GET.get("dataset_field", "")
    if mode not in MODES or not PREFIX_PATTERN.fullmatch(prefix):
        logger.warning("Value picker asked with mode %r prefix %r", mode[:20], prefix[:20])
        return HttpResponse('<p class="text-sm text-error">This picker could not be shown.</p>')
    if dataset_field and not DATASET_FIELD_PATTERN.fullmatch(dataset_field):
        dataset_field = ""
    with workspace.lock:
        picked = read_picker(workspace, request.GET, prefix, mode, dataset_field)
        insert = mode == "note" and picked.action == "insert"
        problem = picked_problem(picked) if insert else ""
        context = picker_context(workspace, picked, prefix, mode, dataset_field)
        value = note_value(picked) if insert and not problem else None
    if problem:
        logger.info("Note value not inserted: %s", problem)
        context["problem"] = problem
    response = render(request, "my_insights/partials/value_picker.html", context)
    if value is not None:
        response["HX-Trigger"] = json.dumps({"note-insert": value})
    return response


def read_note_values(workspace, raw: str, dataset, text: str, tile_id: int) -> list[CardValue]:
    """A note's inserted values from the editor's JSON, e.g. [{"label": "Paid amount",
    "column": "Amount", "agg": "sum", "number_format": "r0", "filters": […]}]. Values that
    don't fit the note's dataset, that the text no longer has, or with an empty or
    repeated name are dropped; at most MAX_NOTE_VALUES are kept (the editor stops there too)."""
    try:
        items = json.loads(raw or "[]")
    except ValueError:
        logger.warning("Note %s values were not readable: %r", tile_id, raw[:200])
        return []
    catalog = querying.field_catalog(dataset) if dataset is not None else {}
    usable = {info.name: info for info in _filter_fields(dataset)} if dataset is not None else {}
    in_text = set(dash.note_tokens(text))
    values: list[CardValue] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        label = clean_label(str(item.get("label", "")))
        value = CardValue(
            str(item.get("column", ""))[:200],
            str(item.get("agg", "")),
            label,
            str(item.get("number_format", "")),
        )
        if value.number_format not in querying.FORMAT_KEYS:
            value.number_format = ""
        if not label or label not in in_text or any(v.label == label for v in values):
            continue
        query_id = item.get("query_id")
        if query_id is not None:  # a saved query's value: the number its card shows
            value = CardValue("", "", label, query_id=query_id if isinstance(query_id, int) else -1)
            value.value_key = str(item.get("value_key", ""))[:40]
            if not dash.query_value_problem(workspace, value):
                values.append(value)
            continue
        if dataset is None or dash.value_problem(value, catalog, dataset.name):
            continue
        value.filters = _note_filters(item.get("filters"), usable)
        values.append(value)
    if len(values) > dash.MAX_NOTE_VALUES:
        logger.warning("Note %s had %s values; kept %s", tile_id, len(values), dash.MAX_NOTE_VALUES)
    return values[: dash.MAX_NOTE_VALUES]


def _note_filters(raw, usable: dict) -> list[FilterItem]:
    filters = []
    for item in (raw if isinstance(raw, list) else [])[: dash.MAX_OWN_FILTERS]:
        if not isinstance(item, dict) or item.get("column") not in usable:
            continue
        kind = usable[item["column"]].kind_class
        op = item.get("op", "")
        if op not in {op_key for op_key, _ in querying.FILTER_OPS[kind]}:
            continue
        values = item.get("values") if isinstance(item.get("values"), list) else []
        values = [str(value)[:200] for value in values][: querying.MAX_TICK_VALUES]
        made = FilterItem(f"f{len(filters)}", item["column"], "", op, values)
        if dash.filter_ready(made):
            filters.append(made)
    return filters

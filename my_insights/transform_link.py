"""Upload & transform (Phase D1): Transform Data cleans the data, the tables come back here.

    Step 1 → Upload & transform → Transform Data opens (empty, "Opened from My Insights")
    → the user adds sales.xlsx + customers.csv, joins them, adds Profit = [Sales] - [Cost]
    → ticks "sales_clean" and "customers" → Send → take_tables() makes two datasets.

"Change steps" opens Transform Data again with the same steps (the user adds the raw files
again: nothing raw is kept). Tables sent from that page replace their datasets in place, so
queries, charts and dashboards keep working.

transform-data is optional (`uv add "my-insights[transform]"`), so it is imported only inside
the functions that need it.
"""

import logging
import uuid

import duckdb
from django.apps import apps
from django.urls import NoReverseMatch, reverse

from . import conf, query_dataset, rules
from .db_loading import _undo, cell_text
from .loading import RAW_TABLE, UploadRejected, _build_dataset, write_raw
from .workspace import (
    ServerBusy,
    TransformSource,
    Workspace,
    check_capacity,
    current_workspace,
)

logger = logging.getLogger(__name__)

HOST_NAME = "My Insights"
HOOK = "my_insights.transform_link.take_tables"
SOURCE_LABEL = "Transform Data"
NOT_SENT = "Not sent from Transform Data the last time (its steps no longer make it)."


class TransformUnavailable(Exception):
    """Transform Data can't be opened; the message says why."""


def transform_available() -> bool:
    """Show "Upload & transform"? Switched on, transform_data installed and its URLs added."""
    if not conf.get("ALLOW_TRANSFORM") or not apps.is_installed("transform_data"):
        return False
    try:
        reverse("transform_data:home")
    except NoReverseMatch:
        return False
    return True


def open_transform(request, recipe: dict | None = None, group: str = "") -> str:
    """Open Transform Data empty, for My Insights, sending back several tables. "Change steps"
    gives the `recipe` and the `group` of the datasets it replaces. Returns the page's URL.
    Raises TransformUnavailable."""
    from data_core.store import ServerBusy as TransformBusy
    from transform_data.host import open_for_host
    from transform_data.recipes import RecipeFailed

    try:
        return open_for_host(
            request,
            {},
            recipe,
            host_name=HOST_NAME,
            context={"group": group or uuid.uuid4().hex},
            cancel_url=reverse("my_insights:home"),
            several=True,
            return_hook=HOOK,
        )
    except NoReverseMatch as error:
        logger.error("Transform Data has no address: %s", error)
        raise TransformUnavailable(
            "Transform Data is not set up on this site. Ask your administrator to add "
            'path("transform/", include("transform_data.urls")).'
        ) from error
    except (RecipeFailed, TransformBusy) as error:
        logger.info("Transform Data not opened: %s", error)
        raise TransformUnavailable(str(error)) from error


def take_tables(request, recipe: dict, tables: dict, context: dict) -> str:
    """Transform Data's hook: each ticked table (name → pandas table) becomes a dataset, all or
    nothing. A table sent again from the same steps replaces its dataset in place.
    Raises HostRefused: the user stays on Transform Data and nothing changes here."""
    from transform_data.host import HostRefused

    from .api_views import names_and_rows

    workspace, _ = current_workspace(request, create=True)
    group = context.get("group") or uuid.uuid4().hex
    try:
        check_capacity()
        _check_sizes(tables)
        with workspace.lock:
            before = set(workspace.datasets)
            sent, notes = _load(workspace, recipe, tables, group)
    except (UploadRejected, ServerBusy) as error:
        logger.info("Tables from Transform Data refused: %s", error)
        raise HostRefused(f"{error} Nothing was sent to {HOST_NAME}.") from error
    flags = rules.run_after_load(request, workspace, sent)
    added = [d for d in sent if d.dataset_id not in before]
    updated = [d for d in sent if d.dataset_id in before]
    workspace.done_notice = [
        *([f"Loaded from Transform Data: {names_and_rows(added)}."] if added else []),
        *(
            [
                (
                    f"Updated from Transform Data: {names_and_rows(updated)}. "
                    "Queries, charts and dashboards now use the new data."
                )
            ]
            if updated
            else []
        ),
        *notes,
        *(flag["message"] for flag in flags),
    ]
    logger.info("Took %s table(s) from Transform Data", len(sent))
    if _back_to_recipe(workspace, context, sent):
        return reverse("my_insights:recipe_match")
    return reverse("my_insights:home")


def _back_to_recipe(workspace: Workspace, context: dict, sent: list) -> bool:
    """Sent after a recipe's replay stopped (transform_replay): the recipe's rows now use
    these datasets ("✓ ready"). False when that recipe is gone (applied or cancelled)."""
    with workspace.lock:
        recipe = workspace.pending_recipe
        if not context.get("recipe_token") or recipe is None:
            return False
        if recipe.get("token") != context["recipe_token"]:
            return False
        ready = recipe.setdefault("transform_ready", {})
        ready[context.get("recipe_group", "")] = {
            d.transform_source.output.casefold(): d.dataset_id for d in sent
        }
    return True


def _check_sizes(tables: dict) -> None:
    max_rows = conf.get("MAX_ROWS")
    for name, frame in tables.items():
        if len(frame) > max_rows:
            raise UploadRejected(
                f"“{name}” has {len(frame):,} rows, more than the limit of {max_rows:,}. "
                "Add a step that filters or groups it first."
            )


def _load(workspace: Workspace, recipe: dict, tables: dict, group: str):
    """Returns (the datasets sent, notes for the user). Call while holding `workspace.lock`."""
    earlier = {
        d.transform_source.output.casefold(): d
        for d in workspace.datasets.values()
        if d.transform_source and d.transform_source.group == group
    }
    fresh, pairs = [], []
    try:
        for name, frame in tables.items():
            old = earlier.get(str(name).casefold())
            dataset = _frame_to_dataset(workspace, str(name), frame, temporary=bool(old))
            fresh.append(dataset)
            if old:
                pairs.append((old, dataset))
    except duckdb.OutOfMemoryException as error:
        logger.warning("Out of memory taking tables from Transform Data: %s", error)
        _undo(workspace, fresh)
        raise UploadRejected(
            "These tables are too large for the memory allowed per user. "
            "Send fewer tables, or remove other datasets first."
        ) from error
    except BaseException:
        _undo(workspace, fresh)
        raise
    finally:
        workspace.connection.execute(f"DROP TABLE IF EXISTS {RAW_TABLE}")
        workspace.refresh_memory()
    notes = query_dataset.swap_in_fresh(workspace, pairs, fresh) if pairs else []
    replaced = {new.dataset_id: old for old, new in pairs}
    sent = []
    for dataset, name in zip(fresh, tables, strict=True):
        target = replaced.get(dataset.dataset_id, dataset)
        target.transform_source = TransformSource(recipe=recipe, output=str(name), group=group)
        sent.append(target)
    sent_ids = {d.dataset_id for d in sent}
    for old in earlier.values():
        if old.dataset_id not in sent_ids:  # keeps the newest steps, so Change steps opens them
            old.notice = NOT_SENT
            old.transform_source = TransformSource(recipe, old.transform_source.output, group)
    return sent, notes


def _frame_to_dataset(workspace: Workspace, name: str, frame, temporary: bool = False):
    """One pandas table → a dataset, through the same type checks as an uploaded file.
    `temporary`: it replaces an earlier dataset, so it is named "<name> (new)" until swapped."""
    try:
        if not len(frame.columns):
            raise UploadRejected("It has no columns.")
        write_raw(workspace.connection, len(frame.columns), _numbered_rows(frame))
        return _build_dataset(
            workspace,
            f"{name} (new)" if temporary else name,
            SOURCE_LABEL,
            None,
            declared_kinds=_declared_kinds(frame),
        )
    except UploadRejected as error:
        raise UploadRejected(f"“{name}”: {error}") from error


def _numbered_rows(frame):
    """(row number, cells as text) with the column names as row 1."""
    yield 1, [str(column) for column in frame.columns]
    for number, row in enumerate(frame.itertuples(index=False, name=None), start=2):
        yield number, [_cell(value) for value in row]


def _cell(value) -> str:
    import pandas as pd

    if value is None:
        return ""
    try:
        if pd.isna(value):  # NaN, NaT, pd.NA
            return ""
    except (TypeError, ValueError):  # a list or dict in a cell
        pass
    return cell_text(value)


def _declared_kinds(frame) -> dict[str, str]:
    """Column types from the table, used only when it has no rows (or only blank rows).
    Otherwise the values decide, as for a file. Always given, so an empty table is kept."""
    import pandas as pd

    kinds = {}
    for column, dtype in frame.dtypes.items():
        if pd.api.types.is_bool_dtype(dtype):
            kinds[str(column)] = "boolean"
        elif pd.api.types.is_integer_dtype(dtype):
            kinds[str(column)] = "integer"
        elif pd.api.types.is_float_dtype(dtype):
            kinds[str(column)] = "number"
        elif pd.api.types.is_datetime64_any_dtype(dtype):
            kinds[str(column)] = "datetime"
    return kinds

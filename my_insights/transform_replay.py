"""Recipes replay the Transform Data steps (Phase D2).

    Nov: sales.xlsx + customers.csv → Transform Data (header row 4, join, Profit) → Send
         → sales_clean, customers → dashboard → Save recipe
    Dec: Load recipe → match screen: "sales_clean: ⚙ Run the Transform Data steps",
         raw files: sales.xlsx [upload], customers.csv [upload] → Apply
         → the files are read the same way, the steps run, the datasets are made, then the
           rest of the recipe is built as usual.

A recipe dataset that came from Transform Data has `"transform": {"group": …, "output": …}`
and the recipe has `"transforms": {group: Transform Data's recipe}` (the steps and where each
input came from). When something needs a person (a step stops, new odd values in a column)
Transform Data opens with the data already read; its Send comes back to the match screen,
where those datasets are then "ready".

transform-data is optional, so it is imported only inside the functions that use it.
"""

import copy
import logging
import uuid

from django.urls import NoReverseMatch, reverse

from . import recipe_sources
from .loading import UploadRejected
from .transform_link import HOOK, HOST_NAME, transform_available

logger = logging.getLogger(__name__)

TRANSFORM = "transform"  # the match screen's "⚙ Run the Transform Data steps" choice
# Text parts a database / API input must have (the secret boxes read them).
RECIPE_TEXT = {
    "database": ("host", "database", "user", "password"),
    "api": ("url", "headers", "body"),
}
NOT_INSTALLED = "Steps can't run here: Transform Data is not installed. Pick a cleaned dataset."


class ReplayFailed(Exception):
    """The steps could not be run (a file unreadable, a server down…). Shown as it is."""


class ReplayStopped(Exception):
    """Something needs a person: Transform Data was opened at `url` with the data read."""

    def __init__(self, url: str):
        super().__init__(url)
        self.url = url


# ---------- saving ----------


def for_recipe(workspace, keep_secrets: bool) -> tuple[dict[int, dict], dict[str, dict]]:
    """({dataset id: {"group", "output"}}, {group: Transform Data's recipe}) for the datasets
    whose steps can be replayed (they know where their raw inputs came from)."""
    if not transform_available():
        return {}, {}
    from transform_data.inputs import blank_secrets, has_sources

    by_group: dict[str, list] = {}
    for dataset in workspace.datasets.values():
        source = dataset.transform_source
        if source is not None and has_sources(source.recipe):
            by_group.setdefault(source.group, []).append(dataset)
    entries, transforms = {}, {}
    for group, datasets in by_group.items():
        # One recipe per group: the one that makes the most of the group's tables.
        outputs = {d.transform_source.output for d in datasets}
        steps = max(
            (d.transform_source.recipe for d in datasets),
            key=lambda r: len(outputs & set(r.get("outputs") or [])),
        )
        transforms[group] = steps if keep_secrets else blank_secrets(steps)
        for dataset in datasets:
            if dataset.transform_source.output in (steps.get("outputs") or []):
                entries[dataset.dataset_id] = {
                    "group": group,
                    "output": dataset.transform_source.output,
                }
            else:  # e.g. not sent the last time: its steps no longer make it
                logger.info("Recipe: %s saved without its steps", dataset.name)
    return entries, transforms


def checked(data: dict, datasets: list[dict]) -> dict[str, dict]:
    """The recipe's `transforms`, checked against the datasets that use them. Raises ValueError."""
    transforms = data.get("transforms") or {}
    if not isinstance(transforms, dict) or not all(
        isinstance(g, str) and isinstance(r, dict) and _good_steps(r) for g, r in transforms.items()
    ):
        raise ValueError("transforms must hold Transform Data recipes.")
    for entry in datasets:
        link = entry.get("transform")
        if link is None:
            continue
        if not (
            isinstance(link, dict)
            and isinstance(link.get("group"), str)
            and isinstance(link.get("output"), str)
            and link["group"] in transforms
            and link["output"] in transforms[link["group"]]["outputs"]
        ):
            raise ValueError(f"“{entry['name']}” names Transform Data steps that are not in it.")
    return transforms


def _good_steps(steps: dict) -> bool:
    """Tables and outputs as the match screen reads them (the steps are checked on Apply)."""
    tables, outputs = steps.get("tables"), steps.get("outputs")
    if not isinstance(tables, list) or not isinstance(outputs, list):
        return False
    if not all(isinstance(o, str) for o in outputs):
        return False
    for table in tables:
        if not isinstance(table, dict) or not isinstance(table.get("name"), str):
            return False
        source = table.get("source")
        if source is None:
            continue
        if not isinstance(source, dict) or not isinstance(source.get("type"), str):
            return False
        if source["type"] in ("file", "sqlite") and not isinstance(source.get("file_name"), str):
            return False
        if source["type"] in ("database", "api") and not all(
            isinstance(source.get(k), str) for k in RECIPE_TEXT[source["type"]]
        ):
            return False
    return True


# ---------- the match screen ----------


def can_replay(recipe: dict, entry: dict) -> bool:
    return bool(entry.get("transform")) and transform_available()


def note(entry: dict) -> str:
    """Why its steps can't run here, or ""."""
    return NOT_INSTALLED if entry.get("transform") and not transform_available() else ""


def _connection(source: dict) -> dict:
    """A database / API source in the shape recipe_sources knows (for keys and passwords)."""
    return {k: v for k, v in source.items() if k not in ("part", "odd_values")}


def _file_key(group: str, file_name: str) -> str:
    return f"{group}\n{file_name}"


def groups(recipe: dict, matches: dict) -> list[dict]:
    """The raw inputs to give, per Transform Data recipe that a row is set to run, e.g.
    [{"number": 0, "outputs": ["sales_clean", "customers"], "files": [{"field": "raw_0_0",
      "label": "sales.xlsx - Data (header row 4)", "given": "sales_dec.xlsx"}],
      "fetches": [{"where": "erp on db1 - orders", "fields": [...]}]}]"""
    if not transform_available():
        return []
    from transform_data.inputs import FILE_TYPES, describe

    shown = []
    typed = recipe.get("typed", {})
    given = recipe.get("raw_files", {})
    for number, (group, steps) in enumerate(recipe.get("transforms", {}).items()):
        users = [
            e["name"]
            for e in recipe["datasets"]
            if (e.get("transform") or {}).get("group") == group
            and matches.get(e["id"]) == TRANSFORM
        ]
        if not users:
            continue
        files, fetches, seen_files = [], [], {}
        for table in steps["tables"]:
            source = table.get("source") or {}
            if source.get("type") in FILE_TYPES:
                name = source["file_name"]
                if name in seen_files:  # another sheet of the same file
                    seen_files[name]["label"] += f", {source.get('part') or table['name']}"
                    continue
                item = {
                    "field": f"raw_{number}_{len(files)}",
                    "file_name": name,
                    "label": describe(source),
                    "given": given.get(_file_key(group, name), ("", b""))[0],
                }
                seen_files[name] = item
                files.append(item)
            elif source.get("type") in ("database", "api"):
                connection = _connection(source)
                mine = typed.get(recipe_sources.group_of(connection), {})
                fields = [
                    field
                    | {
                        "name": f"tsecret_{number}_{len(fetches)}_{at}",
                        "typed": bool(mine.get(field["key"])),
                    }
                    for at, field in enumerate(recipe_sources.secret_fields(connection))
                ]
                fetches.append(
                    {"where": describe(source), "fields": fields, "table": table["name"]}
                )
        shown.append(
            {"number": number, "group": group, "users": users, "files": files, "fetches": fetches}
        )
    return shown


def keep_given(data, files, recipe: dict, matches: dict) -> None:
    """Keep the raw files picked and the keys typed (memory only) until Apply."""
    kept = recipe.setdefault("raw_files", {})
    typed = recipe.setdefault("typed", {})
    for shown in groups(recipe, matches):
        for item in shown["files"]:
            uploaded = files.get(item["field"])
            if uploaded is not None:
                try:
                    data = uploaded.read()
                finally:
                    uploaded.close()
                if data:  # an empty pick never replaces a file given before
                    kept[_file_key(shown["group"], item["file_name"])] = (uploaded.name, data)
        steps = recipe["transforms"][shown["group"]]
        for fetch in shown["fetches"]:
            table = next(t for t in steps["tables"] if t["name"] == fetch["table"])
            connection = _connection(table["source"])
            for field in fetch["fields"]:
                value = data.get(field["name"], "")
                if value:
                    typed.setdefault(recipe_sources.group_of(connection), {})[field["key"]] = value


def problem(recipe: dict, entry: dict, matches: dict) -> str:
    """Why this row's steps can't run yet (a raw file not given, a key not typed), or ""."""
    if not can_replay(recipe, entry):
        return NOT_INSTALLED
    group = entry["transform"]["group"]
    shown = next((g for g in groups(recipe, matches) if g["group"] == group), None)
    if shown is None:
        return ""
    missing = [f["file_name"] for f in shown["files"] if not f["given"]]
    if missing:
        return f"Add the raw file{'s' if len(missing) > 1 else ''} above: {', '.join(missing)}."
    untyped = [
        f["label"]
        for fetch in shown["fetches"]
        for f in fetch["fields"]
        if not f["saved"] and not f["typed"]
    ]
    if untyped:
        return f"Type {', '.join(untyped)} above."
    return ""


def ready_dataset(recipe: dict, entry: dict, workspace):
    """The dataset Transform Data sent for this row after a stop ("✓ ready"), or None."""
    link = entry.get("transform") or {}
    ready = recipe.get("transform_ready", {}).get(link.get("group"), {})
    dataset_id = ready.get(str(link.get("output", "")).casefold())
    return workspace.datasets.get(dataset_id) if dataset_id else None


# ---------- applying ----------


def run(
    request, workspace, recipe: dict, matches: dict
) -> tuple[dict[int, int], list[int], list[str]]:
    """Run the steps of every Transform Data recipe a row is set to run. Returns
    ({recipe dataset id: new dataset id}, the new dataset ids, notes for the user).
    Raises ReplayFailed (nothing kept) or ReplayStopped (Transform Data opened).
    Call WITHOUT holding workspace.lock: reading files and servers takes a while."""
    wanted: dict[str, list[dict]] = {}
    for entry in recipe["datasets"]:
        if matches.get(entry["id"]) == TRANSFORM:
            wanted.setdefault(entry["transform"]["group"], []).append(entry)
    found, made, notes = {}, [], []
    try:
        for group, entries in wanted.items():
            new, lines = _run_group(request, workspace, recipe, group, entries)
            for entry in entries:
                if entry["transform"]["output"] not in new:
                    raise ReplayFailed(
                        f"The Transform Data steps did not make “{entry['transform']['output']}”."
                    )
                found[entry["id"]] = new[entry["transform"]["output"]]
            made += list(new.values())
            notes += lines
    except BaseException:
        recipe_sources.remove_fetched(workspace, made)
        raise
    return found, made, notes


def _filled(recipe: dict, steps: dict) -> dict:
    """Transform Data's recipe with the keys / passwords typed on the match screen put in."""
    steps = copy.deepcopy(steps)
    for table in steps["tables"]:
        source = table.get("source") or {}
        if source.get("type") in ("database", "api"):
            table["source"] = source | recipe_sources.filled(
                _connection(source), recipe.get("typed", {})
            )
    return steps


def _run_group(request, workspace, recipe, group, entries) -> tuple[dict[str, int], list[str]]:
    from data_core.store import ServerBusy
    from transform_data.inputs import InputFailed, read_inputs
    from transform_data.recipes import RecipeFailed, run_recipe_tables
    from transform_data.state import registry

    from .transform_link import _check_sizes, _load
    from .workspace import ServerBusy as WorkspaceBusy
    from .workspace import check_capacity

    steps = _filled(recipe, recipe["transforms"][group])
    names = ", ".join(e["name"] for e in entries)
    files = {
        key.split("\n", 1)[1]: value
        for key, value in recipe.get("raw_files", {}).items()
        if key.startswith(group + "\n")
    }
    try:
        registry.check_capacity()
        store, _ = registry.for_request(request, create=True)
        result = read_inputs(store, steps, files)
    except (InputFailed, ServerBusy, RecipeFailed) as error:
        logger.info("Recipe steps not run for %s: %s", names, error)
        raise ReplayFailed(
            f"The Transform Data steps for {names} could not run: {error}"
        ) from error
    for table in steps["tables"]:  # e.g. a header found on another row: remembered from now on
        table["source"] = result.sources.get(table["name"], table["source"])
    if result.problems:
        _stop(request, recipe, group, steps, result, " ".join(result.problems))
    try:
        tables = run_recipe_tables(steps, result.tables)
    except RecipeFailed as error:
        _stop(request, recipe, group, steps, result, str(error))
    outputs = {e["transform"]["output"] for e in entries}
    picked = {name: frame for name, frame in tables.items() if name in outputs}
    try:
        check_capacity()
        _check_sizes(picked)
        with workspace.lock:
            sent, _ = _load(workspace, steps, picked, uuid.uuid4().hex)  # new datasets
    except (UploadRejected, WorkspaceBusy) as error:  # too many rows, memory full
        logger.info("Recipe steps' tables refused: %s", error)
        raise ReplayFailed(
            f"The tables from the Transform Data steps were refused: {error}"
        ) from error
    by_output = {d.transform_source.output: d.dataset_id for d in sent}
    lines = [f"Ran the Transform Data steps for {names} on the new data."] + result.notes
    logger.info("Recipe replayed Transform Data steps for %s", names)
    return by_output, lines


def _stop(request, recipe, group, steps, result, message) -> None:
    from data_core.store import ServerBusy
    from transform_data.host import open_for_host
    from transform_data.recipes import RecipeFailed

    logger.info("Recipe replay stopped: %s", message)
    try:
        url = open_for_host(
            request,
            result.tables,
            steps,
            host_name=HOST_NAME,
            context={
                "group": uuid.uuid4().hex,
                "recipe_token": recipe["token"],
                "recipe_group": group,
            },
            cancel_url=reverse("my_insights:recipe_match"),
            several=True,
            return_hook=HOOK,
            sources=result.sources,
            notice=f"{message} Fix it here, then Send: you go back to the recipe in {HOST_NAME}.",
        )
    except (RecipeFailed, ServerBusy) as error:
        logger.info("Transform Data not opened: %s", error)
        raise ReplayFailed(f"{message} Transform Data could not be opened: {error}") from error
    except NoReverseMatch as error:
        logger.error("Transform Data has no address: %s", error)
        raise ReplayFailed(
            f"{message} Transform Data is not set up on this site, so it can't be fixed there."
        ) from error
    for key in [k for k in recipe.get("raw_files", {}) if k.startswith(group + "\n")]:
        del recipe["raw_files"][key]  # read already; Transform Data has the data now
    raise ReplayStopped(url)

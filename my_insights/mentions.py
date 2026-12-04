"""`@` mentions in the AI boxes (phase C): `@sales`, `@sales.Amount`, `@"sales 2024"."Net Amt"`.

A mention is plain text. It points the AI at a dataset (only mentioned datasets are sent) and at
exact fields (named in one extra line). A mention that matches nothing stops the send, with a
"Did you mean …" guess. Names match without caring about upper / lower case.
"""

import difflib
import logging
import re
from dataclasses import dataclass, field

from . import querying

logger = logging.getLogger(__name__)

_QUOTED = r'"(?:[^"]|"")+"'
_WORD = r"\w+(?:-\w+)*"  # a dash only inside a name: `@sales.Amount-@sales.Discount`
# `@` must start a word: `a@b.com` is not a mention. An unquoted field may hold dots
# (`customer.city`, from JSON); a dot at the very end is the sentence's full stop.
MENTION = re.compile(
    rf"(?<![\w@.\"])@(?P<dataset>{_QUOTED}|{_WORD})(?:\.(?P<field>{_QUOTED}|{_WORD}(?:\.{_WORD})*))?"
)
PLAIN_NAME = re.compile(_WORD)
MAX_LIST_FIELDS = 300  # per dataset, in the page's list data


@dataclass
class Mention:
    dataset: str  # as written, without quotes
    field: str | None
    field_quoted: bool = False
    dataset_quoted: bool = False


@dataclass
class Resolved:
    datasets: list = field(default_factory=list)  # Dataset objects, each once, in text order
    fields: list = field(default_factory=list)  # (dataset name, field name)
    problems: list = field(default_factory=list)

    @property
    def problem(self) -> str:
        return " · ".join(self.problems)


def _unquote(text: str) -> str:
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1].replace('""', '"')
    return text


def find(text: str) -> list[Mention]:
    """Every mention in the text, in order."""
    found = []
    for match in MENTION.finditer(text or ""):
        raw_field = match.group("field")
        found.append(
            Mention(
                _unquote(match.group("dataset")),
                _unquote(raw_field) if raw_field else None,
                bool(raw_field and raw_field.startswith('"')),
                match.group("dataset").startswith('"'),
            )
        )
    return found


def quote(name: str) -> str:
    """A name as it is written after `@`: plain when it can be, else in quotes."""
    if PLAIN_NAME.fullmatch(name):
        return name
    return '"' + name.replace('"', '""') + '"'


def token(dataset_name: str, field_name: str | None = None) -> str:
    """`@sales`, `@sales.Amount`, `@"sales 2024"."Net Amt"`."""
    text = "@" + quote(dataset_name)
    return text + ("." + quote(field_name) if field_name else "")


def _guess(name: str, choices) -> str | None:
    by_folded = {choice.casefold(): choice for choice in choices}
    close = difflib.get_close_matches(name.casefold(), list(by_folded), n=1, cutoff=0.6)
    return by_folded[close[0]] if close else None


def _match_field(mention: Mention, names: dict[str, str]) -> str | None:
    """The field's real name. An unquoted `customer.city.` tries the longest name first."""
    wanted = mention.field
    if mention.field_quoted:
        return names.get(wanted.casefold())
    parts = wanted.split(".")
    for end in range(len(parts), 0, -1):
        found = names.get(".".join(parts[:end]).casefold())
        if found:
            return found
    return None


def _sent(info) -> bool:
    """The fields the AI is told about: no broken or total formulas (as in describe_tables)."""
    return not info.error and not info.is_total


def _field_names(dataset) -> dict[str, str]:
    catalog = querying.field_catalog(dataset)
    return {name.casefold(): name for name, info in catalog.items() if _sent(info)}


def resolve(workspace, text: str) -> Resolved:
    """Match the text's mentions to loaded datasets and their fields.
    Call while holding the workspace lock."""
    resolved = Resolved()
    by_name = {dataset.name.casefold(): dataset for dataset in workspace.datasets.values()}
    for mention in find(text):
        dataset = by_name.get(mention.dataset.casefold())
        if dataset is None:
            guess = _guess(mention.dataset, [d.name for d in workspace.datasets.values()])
            if not guess and not mention.dataset_quoted:
                continue  # plain text, e.g. "emails ending @gmail.com", "sold @50 each"
            hint = (
                f" Did you mean {token(guess)}?" if guess else " Type @ to pick one from the list."
            )
            resolved.problems.append(f'No dataset "{mention.dataset}".{hint}')
            continue
        if dataset not in resolved.datasets:
            resolved.datasets.append(dataset)
        if mention.field is None:
            continue
        names = _field_names(dataset)
        real = _match_field(mention, names)
        if real is None:
            guess = _guess(mention.field, names.values())
            hint = f" Did you mean {token(dataset.name, guess)}?" if guess else ""
            resolved.problems.append(f'No field "{mention.field}" in {dataset.name}.{hint}')
            continue
        if (dataset.name, real) not in resolved.fields:
            resolved.fields.append((dataset.name, real))
    resolved.problems = list(dict.fromkeys(resolved.problems))
    if resolved.problems:
        logger.info("Mentions not matched: %s", resolved.problem)
    return resolved


def check_columns(text: str, columns) -> str:
    """For a box that knows only one set of columns (a rule's flagged rows): `@amount`.
    Returns the problem, or "". As in resolve(), an unquoted `@word` that is nothing like a
    column is plain text."""
    by_folded = {name.casefold(): name for name in columns}
    problems = []
    for mention in find(text):
        name = mention.dataset + (f".{mention.field}" if mention.field else "")
        if name.casefold() in by_folded:
            continue
        guess = _guess(name, columns)
        if not guess and not mention.dataset_quoted:
            continue
        hint = f" Did you mean {token(guess)}?" if guess else " Type @ to pick one from the list."
        problems.append(f'No column "{name}".{hint}')
    problem = " · ".join(dict.fromkeys(problems))
    if problem:
        logger.info("Column mentions not matched: %s", problem)
    return problem


def exact_line(fields) -> str:
    """The line sent with the question, naming the fields the user pointed at."""
    if not fields:
        return ""
    names = ", ".join(f'"{dataset}"."{name}"' for dataset, name in fields)
    return f"(The user means these exact columns: {names})"


def list_data(workspace) -> list[dict]:
    """Names and kinds only (never values), for the page's `@` list.
    Call while holding the workspace lock."""
    data = []
    for dataset in workspace.datasets.values():
        fields = []
        for name, info in querying.field_catalog(dataset).items():
            if not _sent(info):
                continue
            fields.append({"name": name, "kind": info.kind_class, "calc": info.calculated})
        data.append({"name": dataset.name, "fields": fields[:MAX_LIST_FIELDS]})
    return data


def column_data(columns) -> list[dict]:
    """A single nameless group of columns (the playbook box): `@amount`."""
    return [{"name": "", "fields": [{"name": n, "kind": "", "calc": False} for n in columns]}]

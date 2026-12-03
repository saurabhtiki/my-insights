"""Company lists (phase 12b): holidays, limits and keywords the whole company shares.

Each list is typed one item per line (a paste from Excel works: tab or comma between parts):

    Holidays:  2026-08-15, Independence Day
    Limits:    Cash limit, 20000
    Keywords:  write off

When a rule runs, every list becomes a small table named "List: <name>" (columns: date and
name; name and amount; word), so rule SQL reads the list as it is now. Changing "Cash limit"
changes every rule that uses it on its next run.
"""

import logging
import math
import re
from datetime import date, datetime

from .models import CompanyList, Rule
from .sql_check import quote

logger = logging.getLogger(__name__)

MAX_ITEMS = 2000
NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _\-&().,]{0,59}$")
DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d %b %Y", "%d-%b-%Y", "%d %B %Y")
COLUMNS = {
    CompanyList.HOLIDAYS: (("date", "DATE"), ("name", "VARCHAR")),
    CompanyList.LIMITS: (("name", "VARCHAR"), ("amount", "DOUBLE")),
    CompanyList.KEYWORDS: (("word", "VARCHAR"),),
}
EXAMPLES = {
    CompanyList.HOLIDAYS: "2026-08-15, Independence Day\n2026-10-02, Gandhi Jayanti",
    CompanyList.LIMITS: "Cash limit, 20000\nApproval limit, 50000",
    CompanyList.KEYWORDS: "write off\nadjustment\nsuspense",
}
LIMIT_SEPARATOR = "\t"  # a picked limit is stored as "<list name>\t<item name>"


class ListProblem(Exception):
    """The list can't be saved as typed. The message is shown to the user as it is."""


def _parts(line: str) -> tuple[str, str]:
    """A line split at its first tab (a paste from Excel) or else its first comma."""
    separator = "\t" if "\t" in line else ","
    first, _, rest = line.partition(separator)
    return first.strip(), rest.strip()


def _date(text: str) -> date | None:
    for pattern in DATE_FORMATS:
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


def parse(kind: str, text: str) -> tuple[list[tuple], list[str]]:
    """(items, problems) for a list's text. Items: (date, name) | (name, amount) | (word,)."""
    items, problems, seen = [], [], set()
    lines = [(number, line.strip()) for number, line in enumerate(text.splitlines(), start=1)]
    lines = [(number, line) for number, line in lines if line]
    if len(lines) > MAX_ITEMS:
        return [], [f"A list can hold up to {MAX_ITEMS:,} items (this one has {len(lines):,})."]
    for number, line in lines:
        if kind == CompanyList.HOLIDAYS:
            first, rest = _parts(line)
            when = _date(first)
            if when is None:
                problems.append(f"Line {number}: “{first}” is not a date (e.g. 2026-08-15).")
                continue
            key, item = when, (when, rest)
        elif kind == CompanyList.LIMITS:
            first, rest = _parts(line)
            try:
                amount = float(rest.replace(",", ""))
            except ValueError:
                problems.append(
                    f"Line {number}: type a name, a comma, then the amount, e.g. Cash limit, 20000."
                )
                continue
            if not math.isfinite(amount):  # "nan" or "inf" would break every rule's SQL
                problems.append(f"Line {number}: “{rest}” is not an amount.")
                continue
            if not first:
                problems.append(f"Line {number}: the limit needs a name.")
                continue
            key, item = first.casefold(), (first, amount)
        else:
            key, item = line.casefold(), (line,)
        if key in seen:
            if kind == CompanyList.LIMITS:
                problems.append(f"Line {number}: “{item[0]}” is in the list twice.")
            continue  # the same holiday or word twice does no harm
        seen.add(key)
        items.append(item)
    return items, problems


def source_name(name: str) -> str:
    """The table name rule SQL uses for a list: List: Holidays."""
    return f"List: {name}"


def _literal(value) -> str:
    if isinstance(value, date):
        return f"DATE '{value.isoformat()}'"
    if isinstance(value, float):
        return f"CAST({value!r} AS DOUBLE)"
    text = str(value).replace("'", "''").replace("$", "' || chr(36) || '")
    return f"'{text}'"


def source_sql(company_list: CompanyList) -> str:
    """The SELECT that makes the list a table (an empty list gives no rows, same columns)."""
    columns = COLUMNS[company_list.kind]
    items, _ = parse(company_list.kind, company_list.text)
    if not items:
        empty = ", ".join(f"CAST(NULL AS {kind}) AS {quote(name)}" for name, kind in columns)
        return f"SELECT {empty} WHERE FALSE"
    rows = ", ".join("(" + ", ".join(_literal(value) for value in item) + ")" for item in items)
    names = ", ".join(quote(name) for name, _ in columns)
    return f"SELECT * FROM (VALUES {rows}) AS company_list({names})"


def sources() -> dict[str, str]:
    """{"List: <name>": its SELECT} for every list, added to the datasets a rule reads."""
    return {source_name(item.name): source_sql(item) for item in CompanyList.objects.all()}


def named(name: str, kind: str = "") -> CompanyList | None:
    found = CompanyList.objects.filter(name__iexact=name)
    if kind:
        found = found.filter(kind=kind)
    return found.first()


def used_by(company_list: CompanyList) -> list[Rule]:
    """The rules whose SQL reads this list."""
    return list(Rule.objects.filter(sql__contains=quote(source_name(company_list.name))))


def limit_options() -> list[tuple[str, str]]:
    """[(stored value, label)] for every limit in every Limits list."""
    options = []
    for company_list in CompanyList.objects.filter(kind=CompanyList.LIMITS):
        items, _ = parse(company_list.kind, company_list.text)
        for item_name, amount in items:
            shown = f"{int(amount):,}" if amount.is_integer() else f"{amount:,.2f}"
            options.append(
                (
                    f"{company_list.name}{LIMIT_SEPARATOR}{item_name}",
                    f"{company_list.name} › {item_name} ({shown})",
                )
            )
    return options


def find_limit(value: str) -> tuple[CompanyList, str, float] | None:
    """(list, item name as typed in the list, amount now) for a stored limit, or None."""
    list_name, _, item_name = str(value or "").partition(LIMIT_SEPARATOR)
    company_list = named(list_name, CompanyList.LIMITS) if item_name else None
    if company_list is None:
        return None
    items, _ = parse(company_list.kind, company_list.text)
    return next(
        (
            (company_list, name, amount)
            for name, amount in items
            if name.casefold() == item_name.casefold()
        ),
        None,
    )


def _removed_limits_in_use(company_list: CompanyList, new_text: str) -> list[str]:
    """ "Cash limit (used by: Big cash)" for each limit a form rule picks that the new text drops."""
    old, _ = parse(company_list.kind, company_list.text)
    new, _ = parse(company_list.kind, new_text)
    kept = {name.casefold() for name, _ in new}
    gone = [name for name, _ in old if name.casefold() not in kept]
    found = []
    for name in gone:
        value = f"{company_list.name}{LIMIT_SEPARATOR}{name}".casefold()
        users = [
            rule.name
            for rule in used_by(company_list)
            if str((rule.check_form or {}).get("limit_from", "")).casefold() == value
        ]
        if users:
            found.append(f"{name} (used by: {', '.join(users)})")
    return found


def save(company_list: CompanyList, name: str, kind: str, text: str, who: str) -> CompanyList:
    """Check and save a new or changed list. Raises ListProblem."""
    name = " ".join(name.split())
    if not NAME_PATTERN.match(name):
        raise ListProblem(
            "Name: use letters, numbers, spaces and - _ & ( ) . , only (up to 60), e.g. Holidays 2026."
        )
    if kind not in dict(CompanyList.KINDS):
        raise ListProblem("Pick what kind of list it is.")
    clash = CompanyList.objects.filter(name__iexact=name).exclude(pk=company_list.pk)
    if clash.exists():
        raise ListProblem(f"There is already a list called “{name}”.")
    _, problems = parse(kind, text)
    if problems:
        raise ListProblem(" ".join(problems[:5]) + (" …" if len(problems) > 5 else ""))
    if company_list.pk:
        if kind != company_list.kind:
            raise ListProblem("A list's kind can't be changed. Make a new list instead.")
        users = used_by(company_list)
        if name != company_list.name and users:
            raise ListProblem(
                "Rules read this list by its name, so it can't be renamed while they use it: "
                + ", ".join(rule.name for rule in users)
                + "."
            )
        if kind == CompanyList.LIMITS:
            in_use = _removed_limits_in_use(company_list, text)
            if in_use:
                raise ListProblem("These limits are still used: " + "; ".join(in_use) + ".")
    company_list.name, company_list.kind, company_list.text = name, kind, text.strip()
    company_list.updated_by = who
    company_list.save()
    logger.info("Company list %s saved by %s", company_list.name, who)
    return company_list


def delete(company_list: CompanyList) -> None:
    """Delete a list no rule uses. Raises ListProblem."""
    users = used_by(company_list)
    if users:
        raise ListProblem(
            f"“{company_list.name}” is used by: "
            + ", ".join(rule.name for rule in users)
            + ". Change those rules first."
        )
    logger.info("Company list %s deleted", company_list.name)
    company_list.delete()


def lists_of(kind: str) -> list[str]:
    return list(CompanyList.objects.filter(kind=kind).values_list("name", flat=True))

"""The Company lists page (phase 12b): holidays, limits and keywords shared by all rules."""

import logging

from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from . import company_lists
from .company_lists import ListProblem
from .models import AuditEntry, CompanyList
from .rule_views import _switched_on
from .rules import who
from .views import page_context
from .workspace import current_workspace

logger = logging.getLogger(__name__)
NOTICE_KEY = "my_insights_lists_notice"


def _page(request, problem: str = "", typed: dict | None = None, status: int = 200):
    workspace, expired = current_workspace(request)
    shown = []
    for company_list in CompanyList.objects.all():
        items, _ = company_lists.parse(company_list.kind, company_list.text)
        shown.append(
            {
                "list": company_list,
                "count": len(items),
                "used_by": company_lists.used_by(company_list),
                "text": company_list.text,
                "name": company_list.name,
                "example": company_lists.EXAMPLES[company_list.kind],
            }
        )
    typed = typed or {}
    if typed.get("kind") not in dict(CompanyList.KINDS):  # it goes into the page's script
        typed = {**typed, "kind": CompanyList.HOLIDAYS} if typed else typed
    for entry in shown:  # a failed save shows the text as typed, not as saved
        if typed.get("id") == entry["list"].pk:
            entry["text"], entry["problem"], entry["open"] = typed["text"], problem, True
            entry["name"] = typed.get("name") or entry["list"].name
    context = page_context(
        request,
        workspace,
        expired,
        section="exceptions",
        lists=shown,
        kinds=CompanyList.KINDS,
        examples=company_lists.EXAMPLES,
        new=typed if typed.get("id") is None and typed else {},
        new_problem=problem if typed.get("id") is None else "",
        done=request.session.pop(NOTICE_KEY, ""),
    )
    return render(request, "my_insights/company_lists.html", context, status=status)


@require_GET
def lists_page(request):
    _switched_on()
    return _page(request)


@require_POST
def list_save(request):
    """Make a new list, or save a changed one (?id)."""
    _switched_on()
    list_id = request.POST.get("id", "")
    company_list = (
        get_object_or_404(CompanyList, pk=int(list_id)) if list_id.isdigit() else CompanyList()
    )
    is_new = company_list.pk is None
    name = request.POST.get("name", "")
    kind = request.POST.get("kind", "") if is_new else company_list.kind
    text = request.POST.get("text", "")
    try:
        company_lists.save(company_list, name, kind, text, who(request))
    except ListProblem as error:
        logger.info("Company list not saved: %s", error)
        typed = {
            "id": None if is_new else company_list.pk,
            "name": name,
            "kind": kind,
            "text": text,
        }
        return _page(request, str(error), typed, status=422)
    AuditEntry.objects.create(
        who=who(request),
        action="created" if is_new else "changed",
        text=f"company list “{company_list.name}”",
    )
    request.session[NOTICE_KEY] = (
        f"Saved “{company_list.name}”. Rules that use it read it on their next run."
    )
    return redirect("my_insights:company_lists")


@require_POST
def list_delete(request, list_id: int):
    _switched_on()
    company_list = get_object_or_404(CompanyList, pk=list_id)
    name = company_list.name
    try:
        company_lists.delete(company_list)
    except ListProblem as error:
        logger.info("Company list not deleted: %s", error)
        return _page(request, str(error), {"id": list_id, "text": company_list.text}, status=422)
    AuditEntry.objects.create(who=who(request), action="deleted", text=f"company list “{name}”")
    request.session[NOTICE_KEY] = f"Deleted “{name}”."
    return redirect("my_insights:company_lists")

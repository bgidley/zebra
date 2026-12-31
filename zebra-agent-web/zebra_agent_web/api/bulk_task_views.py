"""Pages for answering or clearing several inbox tasks at once (#372)."""

from __future__ import annotations

from urllib.parse import urlencode

from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST
from zebra.forms import coerce_form_data, schema_to_form, validate_form_data

from zebra_agent_web.api import agent_engine, bulk_tasks, engine
from zebra_agent_web.api.inbox import inbox_items
from zebra_agent_web.api.ownership import viewer_for

IDS_FIELD = "bulk_task_ids"
_NOT_ANSWERS = {IDS_FIELD, "csrfmiddlewaretoken", "next_route"}


async def _selected(request, ids: list[str]) -> list[dict]:
    """The user's inbox items with these ids; any other id is ignored."""
    await agent_engine.ensure_initialized()
    wanted = set(ids)
    store = engine.get_store()
    viewer = await viewer_for(request.user, store)
    return [i for i in await inbox_items(store, viewer) if i["id"] in wanted]


def _inbox_url(**counts: int) -> str:
    return f"{reverse('pending_tasks')}?{urlencode(counts)}"


@require_http_methods(["GET", "POST"])
async def bulk_answer(request):
    """One form for several tasks that ask the same question."""
    items = await _selected(request, getattr(request, request.method).getlist(IDS_FIELD))
    if not items:
        return redirect("pending_tasks")
    if not bulk_tasks.shared_question_key(items):
        return render(request, "pages/tasks_bulk_answer.html", {"mixed": True}, status=409)

    question = items[0]["question"]
    schema = question.editable_schema
    context = {
        "items": [
            {
                **i,
                "description": i["question"].schema.get("description", ""),
                "details": schema_to_form({"properties": i["question"].read_only}).fields,
            }
            for i in items
        ],
        "title": items[0]["title"] or items[0]["task_name"],
        "form": schema_to_form(schema),
        "routes": question.routes,
        "ids_field": IDS_FIELD,
        "field_errors": {},
    }
    if request.method == "GET":
        return render(request, "pages/tasks_bulk_answer.html", context)

    raw = {
        name: values[0] if len(values) == 1 else values
        for name, values in request.POST.lists()
        if name not in _NOT_ANSWERS
    }
    answer = coerce_form_data(schema, raw)
    field_errors: dict[str, list[str]] = {}
    for error in validate_form_data(schema, answer):
        field_errors.setdefault(error.field, []).append(error.message)
    next_route = request.POST.get("next_route") or None
    route_error = bool(question.routes) and next_route not in question.routes
    if field_errors or route_error:
        context |= {
            "field_errors": field_errors,
            "submitted_values": answer,
            "route_error": route_error,
        }
        return render(request, "pages/tasks_bulk_answer.html", context, status=400)

    sent = bulk_tasks.start_answers(
        engine.get_engine(), items, answer, next_route if question.routes else None
    )
    return redirect(_inbox_url(answering=sent))


@require_POST
async def bulk_clear(request):
    """Stop the goals of the selected tasks (HTMX)."""
    items = await _selected(request, request.POST.getlist(IDS_FIELD))
    cleared = await bulk_tasks.clear(engine.get_engine(), items)
    url = _inbox_url(cleared=cleared)
    if request.headers.get("HX-Request"):
        return HttpResponse(headers={"HX-Redirect": url})
    return redirect(url)

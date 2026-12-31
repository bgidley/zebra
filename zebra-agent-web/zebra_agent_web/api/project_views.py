"""The project pages at ``/projects/`` (#361): projects, their notes, goals and history.

Every store call passes the signed-in user's id, so a project that is missing and one that
is someone else's both raise ``ProjectNotFoundError`` and give the same 404. Ownership is
checked before the input, so bad input on someone else's project is a 404 too.

Goals are not started here: the project page's goal form posts to ``run_goal_execute`` /
``run_goal_queue`` with a ``project_id`` field.
"""

from __future__ import annotations

import logging
from functools import wraps
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST
from zebra_agent.projects import (
    MAX_INSTRUCTIONS_CHARS,
    MAX_NAME_CHARS,
    MAX_NOTE_TITLE_CHARS,
    MAX_NOTES_CHARS,
    MAX_TOPIC_CHARS,
    ProjectBusyError,
    ProjectNotFoundError,
    clean_instructions,
    clean_name,
    clean_title,
    clean_topic,
    notes_chars,
)

from zebra_agent_web.api import agent_engine, engine, inbox
from zebra_agent_web.api.ownership import viewer_for

logger = logging.getLogger(__name__)

_HISTORY_LIMIT = 50

_LIMITS = {
    "name": MAX_NAME_CHARS,
    "topic": MAX_TOPIC_CHARS,
    "instructions": MAX_INSTRUCTIONS_CHARS,
    "note_title": MAX_NOTE_TITLE_CHARS,
    "notes": MAX_NOTES_CHARS,
}

_FIELD_CLEANERS = {
    "name": clean_name,
    "topic": clean_topic,
    "instructions": clean_instructions,
}


def _project_view(view):
    """Sign-in, an initialised project store, ``user_id``, and 404 for a project not found."""

    @wraps(view)
    async def wrapper(request, **kwargs):
        await agent_engine.ensure_initialized()
        user = await request.auser()
        ids = {
            key: str(value) if isinstance(value, UUID) else value for key, value in kwargs.items()
        }
        try:
            return await view(request, agent_engine.get_projects(), user.id, **ids)
        except ProjectNotFoundError:
            raise Http404 from None

    return login_required(wrapper)


def _text(request, field: str) -> str:
    """A form field with the browser's CRLF line endings as ``\\n``, so limits count them once."""
    return request.POST.get(field, "").replace("\r\n", "\n")


# ---------------------------------------------------------------------------
# List, create, edit, archive, delete
# ---------------------------------------------------------------------------


@_project_view
async def project_list(request, projects, user_id):
    """Active projects; ``?archived=1`` adds the archived ones."""
    show_archived = request.GET.get("archived") == "1"
    everything = await projects.list_projects(user_id, include_archived=True)
    return render(
        request,
        "pages/project_list.html",
        {
            "projects": [p for p in everything if not p.is_archived],
            "archived": [p for p in everything if p.is_archived] if show_archived else [],
            "archived_count": sum(p.is_archived for p in everything),
            "show_archived": show_archived,
            "deleted": request.GET.get("deleted") == "1",
        },
    )


def _read_project_form(request) -> tuple[dict[str, str], dict[str, str]]:
    """``(values as typed, errors by field)`` of the create / edit form."""
    values = {field: _text(request, field) for field in _FIELD_CLEANERS}
    errors = {}
    for field, clean in _FIELD_CLEANERS.items():
        try:
            clean(values[field])
        except ValueError as exc:  # includes ProjectLimitError
            errors[field] = str(exc)
    return values, errors


def _render_project_form(request, project, values, errors):
    return render(
        request,
        "pages/project_form.html",
        {"project": project, "values": values, "errors": errors, "limits": _LIMITS},
        status=400 if errors else 200,
    )


@require_http_methods(["GET", "POST"])
@_project_view
async def project_create(request, projects, user_id):
    """The new-project form."""
    if request.method == "GET":
        return _render_project_form(request, None, {}, {})
    values, errors = _read_project_form(request)
    if errors:
        return _render_project_form(request, None, values, errors)
    project = await projects.create_project(user_id, **values)
    return redirect("project_detail", project_id=project.id)


@require_http_methods(["GET", "POST"])
@_project_view
async def project_edit(request, projects, user_id, project_id):
    """Edit name, topic and instructions."""
    project = await projects.get_project(user_id, project_id)
    if request.method == "GET":
        values = {field: getattr(project, field) for field in _FIELD_CLEANERS}
        return _render_project_form(request, project, values, {})
    values, errors = _read_project_form(request)
    if errors:
        return _render_project_form(request, project, values, errors)
    await projects.update_project(user_id, project_id, **values)
    return redirect("project_detail", project_id=project_id)


@require_POST
@_project_view
async def project_archive(request, projects, user_id, project_id):
    """Archive (``archived=1``) or restore (``archived=0``)."""
    await projects.get_project(user_id, project_id)
    archived = request.POST.get("archived")
    if archived not in ("0", "1"):
        return redirect("project_detail", project_id=project_id)
    await projects.set_archived(user_id, project_id, archived == "1")
    return redirect("project_detail", project_id=project_id)


@require_http_methods(["GET", "POST"])
@_project_view
async def project_delete(request, projects, user_id, project_id):
    """GET asks for confirmation; POST deletes."""
    project = await projects.get_project(user_id, project_id)
    busy = False
    if request.method == "POST":
        try:
            await projects.delete_project(user_id, project_id)
        except ProjectBusyError:
            busy = True
        else:
            return redirect(f"{reverse('project_list')}?deleted=1")
    return render(
        request,
        "pages/project_delete.html",
        {"project": project, "busy": busy},
        status=409 if busy else 200,
    )


# ---------------------------------------------------------------------------
# Project page and notes
# ---------------------------------------------------------------------------


async def _history(projects, user, project_id: str) -> list[dict]:
    """The goal history rows, each waiting one with a link to what it waits for."""
    from zebra_agent.goal_outcome import project_goal_history

    await engine.ensure_initialized()
    rows = await project_goal_history(
        projects,
        agent_engine.get_metrics(),
        engine.get_engine(),
        user.id,
        project_id,
        limit=_HISTORY_LIMIT,
    )
    waiting = {row.process_id for row in rows if row.status == "waiting" and row.process_id}
    links = await _task_links(user, waiting) if waiting else {}
    return [{"row": row, "task_url": links.get(row.process_id)} for row in rows]


async def _task_links(user, process_ids: set[str]) -> dict[str, str]:
    """``{root process id: URL}`` of the oldest task each of these goals is waiting on."""
    try:
        store = engine.get_store()
        items = await inbox.inbox_items(store, await viewer_for(user, store))
    except Exception:
        # The history still says "Waiting"; only the shortcut is missing.
        logger.exception("Could not look up pending tasks for project history")
        return {}
    links: dict[str, str] = {}
    for item in items:
        root = item["root_process_id"]
        if root in process_ids and root not in links:
            links[root] = (
                reverse("human_task_form", args=[item["id"]])
                if item["kind"] == "human"
                else reverse("pending_tasks")
            )
    return links


async def _render_detail(
    request, projects, user_id, project_id, *, new_note=None, note_error: str | None = None
):
    project = await projects.get_project(user_id, project_id)
    notes = await projects.list_documents(user_id, project_id)
    return render(
        request,
        "pages/project_detail.html",
        {
            "project": project,
            "notes": notes,
            "notes_used": notes_chars((n.title, n.text) for n in notes),
            "new_note": new_note or {},
            "note_error": note_error,
            "history": await _history(projects, request.user, project_id),
            "history_limit": _HISTORY_LIMIT,
            "limits": _LIMITS,
        },
        status=400 if note_error else 200,
    )


@require_http_methods(["GET"])
@_project_view
async def project_detail(request, projects, user_id, project_id):
    """Topic, instructions, notes, the goal form and history."""
    return await _render_detail(request, projects, user_id, project_id)


def _read_note_form(request) -> tuple[dict[str, str], str | None]:
    """``(values as typed, error)`` of a note form. The total cap is the store's to check."""
    values = {"title": _text(request, "title"), "text": _text(request, "text")}
    if not values["text"].strip():
        return values, "Write something in the note."
    try:
        clean_title(values["title"])
    except ValueError as exc:
        return values, str(exc)
    return values, None


@require_POST
@_project_view
async def project_note_add(request, projects, user_id, project_id):
    """Add a note; on an error the project page comes back with the text kept."""
    await projects.get_project(user_id, project_id)
    values, error = _read_note_form(request)
    if not error:
        try:
            await projects.add_document(user_id, project_id, values["title"], values["text"])
        except ValueError as exc:
            error = str(exc)
        else:
            return redirect(reverse("project_detail", args=[project_id]) + "#notes")
    return await _render_detail(
        request, projects, user_id, project_id, new_note=values, note_error=error
    )


@require_http_methods(["GET", "POST"])
@_project_view
async def project_note_edit(request, projects, user_id, project_id, note_id):
    """Edit one note."""
    project = await projects.get_project(user_id, project_id)
    notes = await projects.list_documents(user_id, project_id)
    note = next((n for n in notes if n.id == note_id), None)
    if note is None:
        raise Http404
    values = {"title": note.title, "text": note.text}
    error = None
    if request.method == "POST":
        values, error = _read_note_form(request)
        if not error:
            try:
                await projects.update_document(user_id, project_id, note_id, **values)
            except ValueError as exc:
                error = str(exc)
            else:
                return redirect(reverse("project_detail", args=[project_id]) + "#notes")
    return render(
        request,
        "pages/project_note_edit.html",
        {
            "project": project,
            "note": note,
            "values": values,
            "note_error": error,
            "notes_used": notes_chars((n.title, n.text) for n in notes),
            "limits": _LIMITS,
        },
        status=400 if error else 200,
    )


@require_POST
@_project_view
async def project_note_delete(request, projects, user_id, project_id, note_id):
    """Delete one note."""
    if not await projects.delete_document(user_id, project_id, note_id):
        raise Http404
    return redirect(reverse("project_detail", args=[project_id]) + "#notes")

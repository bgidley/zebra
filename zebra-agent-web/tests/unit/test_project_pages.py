"""The project pages (#361): every view, and that another user gets 404 on every route."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from types import ModuleType, SimpleNamespace

import pytest
import zebra_agent_web.api.agent_engine as agent_engine
import zebra_agent_web.api.engine as engine_module
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from zebra_agent.projects import (
    MAX_INSTRUCTIONS_CHARS,
    MAX_NAME_CHARS,
    MAX_NOTE_TITLE_CHARS,
    MAX_NOTES_CHARS,
    MAX_TOPIC_CHARS,
    ProjectBusyError,
)
from zebra_agent_web.api import inbox
from zebra_agent_web.api.identity import set_identity_sync
from zebra_agent_web.api.models import ProjectDocumentModel, ProjectGoalModel, ProjectModel
from zebra_agent_web.project_store import DjangoProjectStore

pytestmark = pytest.mark.django_db(transaction=True)

SCRIPT = "<script>alert('x')</script>"
MISSING = "00000000-0000-0000-0000-000000000000"


async def _noop() -> None:
    return None


@pytest.fixture
def history():
    """What the stubbed ``project_goal_history`` returns, and the calls made to it."""
    return SimpleNamespace(rows=[], calls=[])


@pytest.fixture
def deletion(monkeypatch):
    """``delete_project`` belongs to the deletion work: record calls, optionally refuse."""
    state = SimpleNamespace(calls=[], error=None)

    async def delete_project(self, user_id, project_id):
        state.calls.append((user_id, project_id))
        if state.error:
            raise state.error
        return {}

    monkeypatch.setattr(DjangoProjectStore, "delete_project", delete_project)
    return state


@pytest.fixture
def store(monkeypatch, history, deletion):
    store = DjangoProjectStore()
    monkeypatch.setattr(agent_engine, "ensure_initialized", _noop)
    monkeypatch.setattr(agent_engine, "_projects", store)
    monkeypatch.setattr(agent_engine, "_metrics", object())
    monkeypatch.setattr(engine_module, "ensure_initialized", _noop)
    monkeypatch.setattr(engine_module, "_engine", object())
    monkeypatch.setattr(engine_module, "_store", object())

    async def project_goal_history(projects, metrics, engine, user_id, project_id, limit=50):
        history.calls.append((user_id, project_id, limit))
        return history.rows

    stub = ModuleType("zebra_agent.goal_outcome")
    stub.project_goal_history = project_goal_history
    monkeypatch.setitem(sys.modules, "zebra_agent.goal_outcome", stub)
    set_identity_sync("Test User")
    return store


def _client(username: str) -> tuple[Client, int]:
    user = get_user_model().objects.create_user(username=username)
    client = Client()
    client.force_login(user)
    return client, user.id


@pytest.fixture
def alice(store):
    client, user_id = _client("alice")
    project = async_to_sync(store.create_project)(
        user_id, "Garden", "Growing veg", "Metric units only"
    )
    note = async_to_sync(store.add_document)(user_id, project.id, "Soil", "Heavy clay")
    async_to_sync(store.record_goal)(user_id, project.id, "Plan the beds", "run-1")
    return SimpleNamespace(client=client, id=user_id, project=project, note=note)


def _snapshot() -> list:
    return [
        list(model.objects.order_by("pk").values())
        for model in (ProjectModel, ProjectDocumentModel, ProjectGoalModel)
    ]


def _row(status="succeeded", **kwargs):
    values = {
        "run_id": f"run-{status}",
        "process_id": f"proc-{status}",
        "goal": f"A {status} goal",
        "created_at": datetime.now(UTC),
        "status": status,
        "error": None,
        "workflow_name": "Answer Question",
        **kwargs,
    }
    return SimpleNamespace(**values)


def _html(response) -> str:
    return response.content.decode()


def _detail(alice) -> str:
    return reverse("project_detail", args=[alice.project.id])


# --- isolation (outcome O4) -------------------------------------------------------------

#: Every ``project_*`` route: the methods it answers, each with the data to send.
#: ``project_list`` and ``project_create`` name no project, so they are checked separately.
ROUTES = {
    "project_list": {},
    "project_create": {},
    "project_detail": {"get": {}},
    "project_edit": {"get": {}, "post": {"name": "Taken", "topic": "", "instructions": ""}},
    "project_archive": {"post": {"archived": "1"}},
    "project_delete": {"get": {}, "post": {}},
    "project_note_add": {"post": {"title": "t", "text": "Taken"}},
    "project_note_edit": {"get": {}, "post": {"title": "t", "text": "Taken"}},
    "project_note_delete": {"post": {}},
}


def _patterns(patterns=None, prefix=""):
    """``(full route, name, converter names)`` of every URL pattern, includes too."""
    for p in get_resolver().url_patterns if patterns is None else patterns:
        route = prefix + str(p.pattern)
        if isinstance(p, URLResolver):
            yield from _patterns(p.url_patterns, route)
        elif isinstance(p, URLPattern):
            yield route, p.name, set(p.pattern.converters)


def _project_routes() -> dict[str, set[str]]:
    return {name: kwargs for _, name, kwargs in _patterns() if name and name.startswith("project_")}


def test_the_route_table_covers_every_project_route():
    assert set(_project_routes()) == set(ROUTES)
    # Nothing under /projects/ escapes the inventory by having another name.
    unnamed = [
        route
        for route, name, _ in _patterns()
        if route.startswith("projects/") and not (name or "").startswith("project_")
    ]
    assert unnamed == []
    for name, kwargs in _project_routes().items():
        assert ("project_id" in kwargs) == bool(ROUTES[name]), name
        assert kwargs <= {"project_id", "note_id"}, name


@pytest.mark.parametrize("name", [n for n, methods in ROUTES.items() if methods])
def test_another_user_gets_the_same_404_as_a_missing_project(name, alice, deletion, history):
    bob, _ = _client("bob")
    kwargs = _project_routes()[name]

    def url(project_id):
        ids = {"project_id": project_id}
        if "note_id" in kwargs:
            ids["note_id"] = alice.note.id
        return reverse(name, kwargs=ids)

    before = _snapshot()
    for method, data in ROUTES[name].items():
        foreign = getattr(bob, method)(url(alice.project.id), data)
        missing = getattr(bob, method)(url(MISSING), data)

        assert foreign.status_code == 404, method
        assert missing.status_code == 404, method
        assert foreign.content == missing.content
    assert _snapshot() == before
    assert deletion.calls == []
    assert history.calls == []


@pytest.mark.parametrize("name", [n for n, methods in ROUTES.items() if "post" in methods])
def test_another_user_with_bad_input_still_gets_404(name, alice):
    bob, _ = _client("bob")
    ids = {"project_id": alice.project.id}
    if "note_id" in _project_routes()[name]:
        ids["note_id"] = alice.note.id

    assert bob.post(reverse(name, kwargs=ids), {"name": "", "text": ""}).status_code == 404


def test_another_users_list_and_create_show_and_change_nothing_of_mine(alice):
    bob, bob_id = _client("bob")
    before = _snapshot()

    for url in (reverse("project_list") + "?archived=1", reverse("project_create")):
        response = bob.get(url)
        assert response.status_code == 200
        assert "Garden" not in _html(response)
    assert _snapshot() == before

    bob.post(reverse("project_create"), {"name": "Mine"})
    assert ProjectModel.objects.get(name="Mine").user_id == bob_id


def test_my_note_cannot_be_reached_through_another_of_my_projects(alice, store):
    other = async_to_sync(store.create_project)(alice.id, "Other")
    before = _snapshot()

    for name, data in (("project_note_edit", {"text": "x"}), ("project_note_delete", {})):
        url = reverse(name, args=[other.id, alice.note.id])
        assert alice.client.post(url, data).status_code == 404
    assert _snapshot() == before


# --- sign-in, methods, CSRF --------------------------------------------------------------


@pytest.mark.parametrize("name", ROUTES)
def test_anonymous_users_are_sent_to_login(name, alice, settings):
    ids = {"project_id": alice.project.id} if ROUTES[name] else {}
    if "note_id" in _project_routes()[name]:
        ids["note_id"] = alice.note.id
    url = reverse(name, kwargs=ids)
    before = _snapshot()

    methods = ROUTES[name] or (["get", "post"] if name == "project_create" else ["get"])
    for method in methods:
        response = getattr(Client(), method)(url, {"name": "x", "text": "x"})
        assert response.status_code == 302
        assert response.url.startswith(settings.LOGIN_URL)
    assert _snapshot() == before


@pytest.mark.parametrize("name", [n for n, m in ROUTES.items() if set(m) == {"post"}])
def test_get_on_a_post_only_route_is_405(name, alice):
    ids = {"project_id": alice.project.id}
    if "note_id" in _project_routes()[name]:
        ids["note_id"] = alice.note.id
    before = _snapshot()

    assert alice.client.get(reverse(name, kwargs=ids)).status_code == 405
    assert _snapshot() == before


@pytest.mark.parametrize("name", [n for n, m in ROUTES.items() if "post" in m] + ["project_create"])
def test_posts_need_a_csrf_token(name, alice, deletion):
    client = Client(enforce_csrf_checks=True)
    client.force_login(get_user_model().objects.get(id=alice.id))
    ids = {"project_id": alice.project.id} if ROUTES[name] else {}
    if "note_id" in _project_routes()[name]:
        ids["note_id"] = alice.note.id
    before = _snapshot()

    response = client.post(reverse(name, kwargs=ids), {"name": "x", "text": "x", "archived": "1"})

    assert response.status_code == 403
    assert _snapshot() == before
    assert deletion.calls == []


# --- list, create, edit, archive --------------------------------------------------------


def test_the_empty_list_says_what_a_project_is_for(store):
    client, _ = _client("new")

    html = _html(client.get(reverse("project_list")))

    assert "No projects yet." in html
    assert "A project is for work you come back to" in html
    assert "not yet separated between projects" in html


def test_there_is_no_nav_link(alice):
    html = _html(alice.client.get(_detail(alice)))
    nav = html[html.index('<nav class="flex-1') : html.index("</nav>")]

    assert reverse("project_list") not in nav


def test_archived_projects_are_hidden_until_asked_for(alice):
    archive = reverse("project_archive", args=[alice.project.id])

    assert alice.client.post(archive, {"archived": "1"}).status_code == 302
    hidden = _html(alice.client.get(reverse("project_list")))
    shown = _html(alice.client.get(reverse("project_list") + "?archived=1"))

    assert "Garden" not in hidden and "Show archived (1)" in hidden
    assert "Garden" in shown and "Hide archived" in shown

    alice.client.post(archive, {"archived": "0"})
    assert "Garden" in _html(alice.client.get(reverse("project_list")))


def test_archive_without_a_value_changes_nothing(alice):
    before = _snapshot()

    alice.client.post(reverse("project_archive", args=[alice.project.id]), {})

    assert _snapshot() == before


def test_create_shows_the_limits_and_opens_the_new_project(alice):
    form = _html(alice.client.get(reverse("project_create")))
    for limit in (MAX_NAME_CHARS, MAX_TOPIC_CHARS, MAX_INSTRUCTIONS_CHARS):
        assert f"Up to {limit:,} characters." in form

    response = alice.client.post(
        reverse("project_create"),
        {"name": " Trip ", "topic": "Japan", "instructions": "One\r\nTwo"},
    )

    created = ProjectModel.objects.get(name="Trip")
    assert response.url == reverse("project_detail", args=[created.id])
    assert (created.user_id, created.instructions) == (alice.id, "One\nTwo")


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("name", "   ", "A project needs a name"),
        ("name", "n" * (MAX_NAME_CHARS + 1), "limited to 200"),
        ("topic", "t" * (MAX_TOPIC_CHARS + 1), "limited to 2,000"),
        ("instructions", "i" * (MAX_INSTRUCTIONS_CHARS + 1), "limited to 8,000"),
    ],
)
@pytest.mark.parametrize("view", ["project_create", "project_edit"])
def test_a_refused_form_keeps_the_text(view, field, value, message, alice):
    data = {"name": "Kept name", "topic": "Kept topic", "instructions": "Kept words"}
    data[field] = value
    url = reverse(view, args=[alice.project.id] if view == "project_edit" else [])
    before = _snapshot()

    response = alice.client.post(url, data)

    html = _html(response)
    assert response.status_code == 400
    assert message in html and "Nothing was saved" in html
    for text in data.values():
        assert text in html
    assert _snapshot() == before


def test_text_at_the_limit_with_crlf_line_endings_is_accepted(alice):
    text = "a\r\n" * (MAX_INSTRUCTIONS_CHARS // 2)

    response = alice.client.post(
        reverse("project_edit", args=[alice.project.id]),
        {"name": "Garden", "topic": "", "instructions": text},
    )

    assert response.status_code == 302


def test_edit_shows_current_text_and_saves(alice):
    url = reverse("project_edit", args=[alice.project.id])
    assert "Metric units only" in _html(alice.client.get(url))

    response = alice.client.post(url, {"name": "Allotment", "topic": "", "instructions": "New"})

    assert response.url == _detail(alice)
    row = ProjectModel.objects.get(id=alice.project.id)
    assert (row.name, row.instructions, row.topic or "") == ("Allotment", "New", "")


# --- project page and goal form ---------------------------------------------------------


def test_the_project_page(alice, history):
    html = _html(alice.client.get(_detail(alice)))

    for text in ("Garden", "Growing veg", "Metric units only", "Heavy clay"):
        assert text in html
    assert f"14 of {MAX_NOTES_CHARS:,} characters used" in html  # "Soil" + "Heavy clay"
    assert f'name="project_id" value="{alice.project.id}"' in html
    assert f'hx-post="{reverse("run_goal_execute")}"' in html
    assert f'hx-post="{reverse("run_goal_queue")}"' in html
    for field in ("goal", "model", "priority", "deadline"):
        assert f'name="{field}"' in html
    assert "No goals have run in this project yet." in html
    assert history.calls == [(alice.id, alice.project.id, 50)]


def test_an_archived_project_has_no_goal_form(alice):
    alice.client.post(reverse("project_archive", args=[alice.project.id]), {"archived": "1"})

    html = _html(alice.client.get(_detail(alice)))

    assert 'name="project_id"' not in html
    assert reverse("run_goal_queue") not in html
    assert "Restore project" in html


def test_history_shows_each_status_in_words_and_links_runs(alice, history):
    statuses = {
        "queued": "Queued",
        "running": "Running",
        "waiting": "Waiting",
        "succeeded": "Succeeded",
        "failed": "Failed",
        "rejected": "Rejected",
    }
    history.rows = [_row(s, error="Because" if s == "rejected" else None) for s in statuses]

    html = _html(alice.client.get(_detail(alice)))

    for status, label in statuses.items():
        assert f">{label}</span>" in html
        assert f'href="{reverse("run_detail", args=[f"run-{status}"])}"' in html
    assert "Because" in html


@pytest.mark.parametrize(
    ("kind", "target"),
    [("human", ("human_task_form", ["task-9"])), ("review", ("pending_tasks", []))],
)
def test_a_waiting_goal_links_to_its_task(kind, target, alice, history, monkeypatch):
    history.rows = [_row("waiting")]

    async def inbox_items(store, viewer):
        return [
            {"id": "other", "kind": "human", "root_process_id": "someone-elses"},
            {"id": "task-9", "kind": kind, "root_process_id": "proc-waiting"},
        ]

    monkeypatch.setattr(inbox, "inbox_items", inbox_items)

    html = _html(alice.client.get(_detail(alice)))

    assert f'href="{reverse(target[0], args=target[1])}" class="text-needs' in html
    assert reverse("human_task_form", args=["other"]) not in html


def test_the_page_survives_a_failed_task_lookup(alice, history, monkeypatch):
    history.rows = [_row("waiting")]

    async def inbox_items(store, viewer):
        raise RuntimeError("store down")

    monkeypatch.setattr(inbox, "inbox_items", inbox_items)

    html = _html(alice.client.get(_detail(alice)))

    assert "Waiting" in html and "Open the task" not in html


# --- notes -------------------------------------------------------------------------------


def test_add_edit_and_delete_a_note(alice):
    add = reverse("project_note_add", args=[alice.project.id])
    response = alice.client.post(add, {"title": "Seeds", "text": "Beans\r\nPeas"})
    assert response.url == _detail(alice) + "#notes"
    note = ProjectDocumentModel.objects.get(title="Seeds")
    assert note.text == "Beans\nPeas"

    edit = reverse("project_note_edit", args=[alice.project.id, note.id])
    assert "Beans" in _html(alice.client.get(edit))
    assert alice.client.post(edit, {"title": "Seeds", "text": "Kale"}).status_code == 302
    assert ProjectDocumentModel.objects.get(id=note.id).text == "Kale"

    delete = reverse("project_note_delete", args=[alice.project.id, note.id])
    assert alice.client.post(delete).status_code == 302
    assert not ProjectDocumentModel.objects.filter(id=note.id).exists()
    assert alice.client.post(delete).status_code == 404
    assert alice.client.get(edit).status_code == 404


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"title": "Kept title", "text": "  "}, "Write something in the note."),
        ({"title": "t" * (MAX_NOTE_TITLE_CHARS + 1), "text": "Kept text"}, "limited to 200"),
        ({"title": "Kept title", "text": "x" * MAX_NOTES_CHARS}, "limited to 20,000"),
    ],
)
@pytest.mark.parametrize("view", ["project_note_add", "project_note_edit"])
def test_a_refused_note_keeps_the_text(view, data, message, alice, store):
    async_to_sync(store.add_document)(alice.id, alice.project.id, "Other", "note")
    ids = [alice.project.id] + ([alice.note.id] if view == "project_note_edit" else [])
    before = _snapshot()

    response = alice.client.post(reverse(view, args=ids), data)

    html = _html(response)
    assert response.status_code == 400
    assert message in html
    assert data["title"] in html and data["text"] in html
    assert _snapshot() == before


# --- delete ------------------------------------------------------------------------------


def test_delete_asks_first_and_says_what_goes(alice, deletion):
    url = reverse("project_delete", args=[alice.project.id])

    html = _html(alice.client.get(url))

    assert 'Delete the project "Garden"?' in html
    for text in ("its notes", "its goals", "their results", "the memories"):
        assert text in html
    assert "ethics audit entries" in html
    assert "workflows Zebra wrote for its goals" in html
    assert deletion.calls == []

    response = alice.client.post(url)

    assert response.url == reverse("project_list") + "?deleted=1"
    assert deletion.calls == [(alice.id, alice.project.id)]
    assert "Project deleted." in _html(alice.client.get(response.url))


def test_delete_of_a_busy_project_says_why(alice, deletion):
    deletion.error = ProjectBusyError("busy")

    response = alice.client.post(reverse("project_delete", args=[alice.project.id]))

    assert response.status_code == 409
    assert "Nothing was deleted." in _html(response)
    assert "still running or waiting on you" in _html(response)


# --- escaping ----------------------------------------------------------------------------


def test_user_text_is_escaped_everywhere(alice, store, history):
    async_to_sync(store.update_project)(
        alice.id, alice.project.id, name=SCRIPT, topic=SCRIPT, instructions=SCRIPT
    )
    async_to_sync(store.update_document)(
        alice.id, alice.project.id, alice.note.id, title=SCRIPT, text="</textarea>" + SCRIPT
    )
    history.rows = [_row("failed", goal=SCRIPT, error=SCRIPT, workflow_name=SCRIPT)]
    pages = [
        reverse("project_list"),
        _detail(alice),
        reverse("project_edit", args=[alice.project.id]),
        reverse("project_delete", args=[alice.project.id]),
        reverse("project_note_edit", args=[alice.project.id, alice.note.id]),
    ]

    for url in pages:
        html = _html(alice.client.get(url))
        assert SCRIPT not in html, url
        assert "&lt;script&gt;" in html, url

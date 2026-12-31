"""Only a goal's user can see and act on its tasks, processes and runs (#370).

The routes come from the URL config: a new task, process or run route fails
``test_the_route_table_covers_every_route`` until it is covered here.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import zebra_agent_web.api.agent_engine as agent_engine
import zebra_agent_web.api.engine as engine_module
from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import AsyncClient
from django.urls import URLResolver, get_resolver, reverse
from zebra.core.engine import MANUAL_REVIEW_FLAG, WorkflowEngine
from zebra.core.models import (
    ProcessDefinition,
    ProcessInstance,
    ProcessState,
    RoutingDefinition,
    TaskDefinition,
    TaskInstance,
    TaskResult,
    TaskState,
)
from zebra.definitions.loader import load_definition_from_yaml
from zebra.tasks.base import TaskAction
from zebra.tasks.registry import ActionRegistry
from zebra_agent.metrics import WorkflowRun
from zebra_agent.storage.projects import InMemoryProjectStore
from zebra_agent_web.api import bug_reports, bulk_tasks, manual_review, web_views
from zebra_agent_web.api.models import (
    ProcessEventModel,
    ProcessInstanceModel,
    TaskInstanceModel,
    WorkflowRunModel,
)
from zebra_agent_web.api.ownership import active_run_users
from zebra_agent_web.api.routing import websocket_urlpatterns
from zebra_agent_web.metrics_store import DjangoMetricsStore
from zebra_agent_web.middleware import get_current_user_id
from zebra_agent_web.storage import DjangoStore
from zebra_tasks.commons.supervised import supervised_run_definition

pytestmark = pytest.mark.django_db(transaction=True)

MARKER = "ZEBRA-370-SECRET"
MISSING = "no-such-id"
WORKFLOWS = Path(__file__).parents[3] / "zebra-agent" / "workflows"

ASK = ProcessDefinition(
    id="ask-flow",
    name="Ask Flow",
    first_task_id="ask",
    tasks={
        "ask": TaskDefinition(id="ask", name="Ask", auto=False),
        "send": TaskDefinition(id="send", name="Send", action="noop"),
    },
    routings=[RoutingDefinition(id="r", source_task_id="ask", dest_task_id="send")],
)
WORK = ProcessDefinition(
    id="work-flow",
    name="Work Flow",
    first_task_id="work",
    tasks={"work": TaskDefinition(id="work", name="Work", action="noop")},
)


class NoopAction(TaskAction):
    async def run(self, task, context) -> TaskResult:
        return TaskResult.ok(output="done")


class Library:
    def __init__(self) -> None:
        self.bug_report = load_definition_from_yaml((WORKFLOWS / "bug_report.yaml").read_text())

    def get_workflow(self, name):
        found = {"Work Flow": WORK, "Bug Report": self.bug_report}.get(name)
        if found is None:
            raise ValueError(name)
        return found

    async def list_workflows(self):
        return []


async def _noop() -> None:
    return None


def _not_ready():
    raise RuntimeError("not initialized in tests")


@pytest.fixture
def zebra(monkeypatch):
    """The web app on Django stores, with three users: the Zebra's owner, Alice and Bob."""
    from zebra_agent_web.api.identity import set_identity_sync

    set_identity_sync("Test User")
    registry = ActionRegistry()
    registry.register_defaults()
    registry.register_action("noop", NoopAction)
    registry.register_action("commons_supervised_run", NoopAction)
    store, metrics = DjangoStore(), DjangoMetricsStore()
    wf_engine = WorkflowEngine(store, registry)
    calls: list[tuple] = []

    async def record_rating(run_id, rating):
        calls.append(("rate", run_id))

    async def record_feedback(run_id, feedback):
        calls.append(("feedback", run_id))
        return True

    async def queue_goal(goal, **kwargs):
        calls.append(("queue", goal))
        return SimpleNamespace(id="queued-process", properties={"run_id": "queued-run"})

    monkeypatch.setattr(engine_module, "ensure_initialized", _noop)
    monkeypatch.setattr(engine_module, "_store", store)
    monkeypatch.setattr(engine_module, "_engine", wf_engine)
    monkeypatch.setattr(agent_engine, "ensure_initialized", _noop)
    monkeypatch.setattr(agent_engine, "_library", Library())
    monkeypatch.setattr(agent_engine, "_metrics", metrics)
    monkeypatch.setattr(agent_engine, "_projects", InMemoryProjectStore())
    monkeypatch.setattr(agent_engine, "get_budget_manager", _not_ready)
    monkeypatch.setattr(agent_engine, "get_trust", _not_ready)
    monkeypatch.setattr(
        agent_engine,
        "get_agent_loop",
        lambda: SimpleNamespace(
            engine=wf_engine,
            goal_timeout=60.0,
            record_rating=record_rating,
            record_feedback=record_feedback,
        ),
    )
    monkeypatch.setattr("zebra_agent_web.api.goals.queue_goal", queue_goal)
    # A retry's re-run is test_manual_review's; here it only has to be reached.
    monkeypatch.setattr(manual_review, "_run_in_background", lambda *args: None)
    monkeypatch.setattr(manual_review, "_in_flight", set())

    users = {
        name: get_user_model().objects.create_user(username=name)
        for name in ("owner", "alice", "bob")
    }
    clients = {}
    for name, user in users.items():
        clients[name] = AsyncClient()
        clients[name].force_login(user)
    return SimpleNamespace(
        store=store, engine=wf_engine, metrics=metrics, calls=calls, users=users, **clients
    )


async def _goal(zebra, prefix: str, user_id: int | None) -> dict[str, str]:
    """A goal waiting on a person two subflows down, one finished goal, and its run.

    Only the top-level processes carry the user.
    """
    now = datetime.now(UTC)
    for definition in (ASK, WORK):
        await zebra.store.save_definition(definition)
    who = {} if user_id is None else {"__user_id__": user_id}
    ids = {k: f"{prefix}-{k}" for k in ("root", "child", "leaf", "task", "flagged", "run")}
    parent = None
    for key, definition_id, props in (
        ("root", "work-flow", {"goal": f"{MARKER} {prefix}", "run_id": ids["run"], **who}),
        ("child", "work-flow", {"note": MARKER}),
        ("leaf", "ask-flow", {"note": MARKER}),
    ):
        await zebra.store.save_process(
            ProcessInstance(
                id=ids[key],
                definition_id=definition_id,
                state=ProcessState.RUNNING,
                parent_process_id=parent,
                properties=props,
                created_at=now,
                updated_at=now,
            )
        )
        parent = ids[key]
    for key, task_def, state, props in (
        ("task", "ask", TaskState.READY, {}),
        ("flagged", "send", TaskState.RUNNING, {MANUAL_REVIEW_FLAG: True}),
    ):
        await zebra.store.save_task(
            TaskInstance(
                id=ids[key],
                process_id=ids["leaf"],
                task_definition_id=task_def,
                state=state,
                foe_id="f",
                properties=props,
                created_at=now,
                updated_at=now,
            )
        )

    done = await zebra.engine.create_process(WORK, properties={"goal": f"{MARKER} done", **who})
    await zebra.engine.start_process(done.id)
    ids["done"] = done.id
    ids["event"] = (await zebra.store.load_process_events([done.id], system=True))[0].id

    ids["done_run"] = f"{prefix}-done-run"
    await zebra.metrics.record_run(
        WorkflowRun(
            id=ids["done_run"],
            workflow_name="Work Flow",
            goal=f"{MARKER} ran",
            started_at=now,
            completed_at=now,
            success=True,
            user_id=user_id,
        )
    )
    return ids


@pytest.fixture
async def goal(zebra) -> dict[str, str]:
    return await _goal(zebra, "alice", zebra.users["alice"].id)


@sync_to_async
def _snapshot() -> list:
    return [
        list(model.objects.order_by("pk").values())
        for model in (ProcessInstanceModel, TaskInstanceModel, ProcessEventModel, WorkflowRunModel)
    ]


# --- every route that names a task, process or run ----------------------------------------

#: ``{route name: (method, id to use from ``goal``, data)}``; a list where a route has several.
ROUTES = {
    "human_task_form": ("get", "task", {}),
    "human_task_submit": ("post", "task", {"response": "hi"}),
    "review_task_retry": ("post", "flagged", {}),
    "review_task_fail": ("post", "flagged", {}),
    "cancel_process": ("post", "leaf", {}),
    "process_trace": ("get", "leaf", {}),
    "process_trace_properties": ("get", "done", {}),
    "process_replay": ("post", "done", {}),
    "run_detail": ("get", "done_run", {}),
    "run_context_partial": ("get", "done_run", {}),
    "run_rate": ("post", "done_run", {"rating": "4"}),
    "run_feedback": ("post", "done_run", {"feedback": "good"}),
    "run_continue": ("post", "done_run", {"comment": "go on", "mode": "queue"}),
    "run_trace": ("get", "run", {}),
    "api_process_detail": ("get", "leaf", {}),
    "api_process_tasks": ("get", "leaf", {}),
    "api_process_pending_tasks": ("get", "leaf", {}),
    "api_process_cancel": ("post", "leaf", {}),
    "api_process_delete": ("delete", "leaf", {}),
    "api_task_detail": ("get", "task", {}),
    "api_task_complete": ("post", "task", {"result": {}}),
    "api_task_retry": ("post", "flagged", {}),
    "api_task_fail": ("post", "flagged", {}),
    "api_run_detail": ("get", "done_run", {}),
    "api_run_rate": ("post", "done_run", {"rating": 4}),
    "api_run_continue": ("post", "done_run", {"comment": "go on"}),
    "api_run_status": ("get", "done_run", {}),
    "api_run_diagram": ("get", "done_run", {}),
}

#: Routes under the same paths that name no id: covered by the tests named here.
NO_ID = {
    "bulk_cancel_processes": "test_bulk_cancel_skips_another_users_process",
    "bulk_answer": "test_bulk_inbox_actions_skip_another_users_tasks",
    "bulk_clear": "test_bulk_inbox_actions_skip_another_users_tasks",
    "pending_tasks": "LISTS",
    "api_processes_list": "LISTS",
    "api_review_tasks_list": "LISTS",
    "api_runs_list": "already limited to the user by the metrics store",
    "recent_runs": "redirect",
    "in_progress_runs": "redirect",
}

ID_KWARGS = {"process_id", "task_id", "run_id"}
PREFIXES = tuple(f"{api}{p}" for api in ("", "api/") for p in ("processes", "tasks", "runs"))

#: URL arguments that name something else. A new argument must be added to one of the two
#: sets, so a process id under another name cannot slip past the inventory.
OTHER_KWARGS = {
    "action", "content_sha256", "device_pubkey", "domain", "entry_id", "event_id", "name",
    "note_id", "project_id", "suggestion_id", "token", "workflow_name",
}  # fmt: skip


def _patterns(patterns=None, prefix=""):
    """``(full route, name, argument names)`` of every URL pattern, includes too."""
    for p in get_resolver().url_patterns if patterns is None else patterns:
        route = prefix + str(p.pattern)
        if isinstance(p, URLResolver):
            yield from _patterns(p.url_patterns, route)
        else:
            yield route, p.name, set(p.pattern.converters)


def test_the_route_table_covers_every_route():
    found = {
        name
        for route, name, kwargs in _patterns()
        if kwargs & ID_KWARGS or route.startswith((*PREFIXES, "api/review-tasks"))
    }
    assert found == set(ROUTES) | set(NO_ID)


def test_no_url_argument_is_unclassified():
    used = set().union(*(kwargs for _, _, kwargs in _patterns()))
    assert used - ID_KWARGS == OTHER_KWARGS


def test_the_websocket_routes_are_covered():
    assert [str(p.pattern) for p in websocket_urlpatterns] == ["ws/goal/<str:run_id>/"]


def _url(name: str, value: str, event: str) -> str:
    (kwargs,) = [k for _, n, k in _patterns() if n == name]
    return reverse(name, kwargs={k: event if k == "event_id" else value for k in kwargs})


async def _call(client, name: str, value: str, event: str):
    method, _, data = ROUTES[name]
    kwargs = {"content_type": "application/json"} if name.startswith("api_") else {}
    response = await getattr(client, method)(_url(name, value, event), data, **kwargs)
    await asyncio.gather(*web_views._active_tasks.values())
    return response


def _body(response, value: str) -> str:
    """The body with the id and the CSRF token, which change per request, taken out."""
    text = response.content.decode().replace(value, "ID")
    return re.sub(r"[A-Za-z0-9]{64}", "TOKEN", text)


@pytest.mark.parametrize("name", ROUTES)
async def test_another_user_gets_the_same_404_as_for_a_missing_id(name, zebra, goal):
    value = goal[ROUTES[name][1]]
    before = await _snapshot()

    foreign = await _call(zebra.bob, name, value, goal["event"])
    missing = await _call(zebra.bob, name, MISSING, goal["event"])

    assert foreign.status_code == missing.status_code == 404
    assert _body(foreign, value) == _body(missing, MISSING)
    assert MARKER not in foreign.content.decode()
    assert await _snapshot() == before
    assert zebra.calls == []


@pytest.mark.parametrize("name", ROUTES)
async def test_the_zebras_owner_gets_404_for_another_users_goal(name, zebra, goal):
    before = await _snapshot()

    response = await _call(zebra.owner, name, goal[ROUTES[name][1]], goal["event"])

    assert response.status_code == 404
    assert await _snapshot() == before


@pytest.mark.parametrize("name", ROUTES)
async def test_the_goals_own_user_gets_through(name, zebra, goal):
    response = await _call(zebra.alice, name, goal[ROUTES[name][1]], goal["event"])

    assert response.status_code in (200, 202, 302), response.content.decode()[:500]


@pytest.mark.parametrize("name", ROUTES)
async def test_a_visitor_who_is_not_signed_in_gets_nothing(name, zebra, goal):
    # The unit settings drop LoginRequiredMiddleware, so this is the check on its own.
    before = await _snapshot()

    response = await _call(AsyncClient(), name, goal[ROUTES[name][1]], goal["event"])

    assert response.status_code in (403, 404)
    assert await _snapshot() == before


async def test_another_user_with_bad_input_still_gets_404(zebra, goal):
    for name, value in (("run_rate", "done_run"), ("run_feedback", "done_run")):
        assert (await zebra.bob.post(reverse(name, args=[goal[value]]), {})).status_code == 404


async def test_bulk_cancel_skips_another_users_process(zebra, goal):
    url = reverse("bulk_cancel_processes")
    before = await _snapshot()

    foreign = await zebra.bob.post(url, {"process_ids": [goal["root"], MISSING]})
    assert await _snapshot() == before

    mine = await zebra.alice.post(url, {"process_ids": [goal["root"]]})
    assert foreign.status_code == mine.status_code == 302
    assert (await zebra.store.load_process(goal["root"], system=True)).state == ProcessState.FAILED


async def test_bulk_inbox_actions_skip_another_users_tasks(zebra, goal):
    answer, clear = reverse("bulk_answer"), reverse("bulk_clear")
    ids = {"bulk_task_ids": [goal["task"], goal["flagged"]]}
    before = await _snapshot()

    for other in (zebra.bob, zebra.owner):
        for response in (
            await other.get(answer, ids),
            await other.post(answer, {**ids, "response": "hi"}),
            await other.post(clear, ids),
        ):
            assert response.status_code == 302
            assert MARKER not in response.content.decode()
    await asyncio.gather(*bulk_tasks._background)
    assert await _snapshot() == before

    page = await zebra.alice.get(answer, {"bulk_task_ids": [goal["task"]]})
    assert MARKER in page.content.decode()
    await zebra.alice.post(clear, ids)
    assert (await zebra.store.load_process(goal["root"], system=True)).state == ProcessState.FAILED


async def test_a_bug_report_does_not_describe_another_users_process(zebra, goal):
    for user, seen in ((zebra.bob, False), (zebra.alice, True)):
        for url in (f"/processes/{goal['leaf']}/trace/", f"/tasks/{goal['task']}/"):
            response = await user.post(
                "/bugs/report/",
                {
                    "title": "t",
                    "description": "d",
                    "client_context": f'{{"url": "{url}"}}',
                },
            )
            assert response.status_code == 200
            newest = await ProcessInstanceModel.objects.order_by("-created_at").afirst()
            assert ("process_state" in newest.properties) is seen


# --- lists --------------------------------------------------------------------------------

LISTS = [
    "/",
    "/tasks/",
    "/activity/",
    "/activity/?human_only=false&show_completed=true",
    "/api/processes/?include_completed=true",
]


@pytest.mark.parametrize("url", LISTS)
async def test_lists_show_a_goal_to_its_own_user_only(url, zebra, goal):
    mine = (await zebra.alice.get(url)).content.decode()
    assert (goal["root"] if url.startswith("/api/") else MARKER) in mine

    for other in (zebra.bob, zebra.owner):
        response = await other.get(url)
        assert response.status_code == 200
        text = response.content.decode()
        assert MARKER not in text
        assert not any(value in text for value in goal.values())


async def test_the_badge_counts_only_your_own(zebra, goal):
    async def badge(client):
        return (await client.get("/nav/needs-you/")).content.decode()

    assert 'aria-label="2 waiting on you"' in await badge(zebra.alice)
    for other in (zebra.bob, zebra.owner):
        assert "waiting on you" not in await badge(other)


async def test_review_tasks_are_listed_to_their_own_user_only(zebra, goal):
    assert [t["id"] for t in (await zebra.alice.get("/api/review-tasks/")).json()] == [
        goal["flagged"]
    ]
    assert (await zebra.bob.get("/api/review-tasks/")).json() == []


# --- processes with no user -----------------------------------------------------------------


@pytest.mark.parametrize("name", ROUTES)
async def test_a_process_with_no_user_is_the_owners(name, zebra):
    ids = await _goal(zebra, "system", None)
    value = ids[ROUTES[name][1]]

    assert (await _call(zebra.alice, name, value, ids["event"])).status_code == 404
    if name != "run_trace":  # finds runs through the user-scoped list, which has only yours
        response = await _call(zebra.owner, name, value, ids["event"])
        assert response.status_code in (200, 202, 302)


async def test_waiting_system_work_is_listed_for_the_owner_only(zebra):
    form = reverse("human_task_form", args=[(await _goal(zebra, "system", None))["task"]])

    for url in ("/", "/tasks/", "/activity/"):
        assert form in (await zebra.owner.get(url)).content.decode()
        text = (await zebra.alice.get(url)).content.decode()
        assert form not in text and MARKER not in text


async def test_with_no_owner_nobody_sees_a_process_with_no_user(zebra, settings):
    settings.ZEBRA_AGENT_SETTINGS = {
        **settings.ZEBRA_AGENT_SETTINGS,
        "COMMONS_OWNER_USERNAME": "nobody",
    }
    ids = await _goal(zebra, "system", None)

    for client in (zebra.owner, zebra.alice):
        response = await client.get(reverse("process_trace", args=[ids["root"]]))
        assert response.status_code == 404


async def test_the_dreams_page_shows_system_work_to_the_owner_only(zebra):
    for id_, name in (("dream", "Dream Cycle"), ("request", "Zebra Improvement Request")):
        definition = WORK.model_copy(update={"id": id_, "name": name})
        await zebra.store.save_definition(definition)
        await zebra.engine.create_process(
            definition,
            properties={"dream_summary": f"{MARKER} {id_}", "improvement_title": f"{MARKER} {id_}"},
        )

    owner = (await zebra.owner.get("/dreams/")).content.decode()
    assert f"{MARKER} dream" in owner and f"{MARKER} request" in owner
    assert MARKER not in (await zebra.alice.get("/dreams/")).content.decode()


# --- tasks meant for the owner --------------------------------------------------------------


async def _pending_task(zebra, process_id: str) -> str:
    (task,) = await zebra.engine.get_pending_tasks(process_id)
    return task.id


async def test_the_owner_approves_an_imported_workflow_on_another_users_goal(zebra):
    await zebra.store.save_definition(WORK)
    root = await zebra.engine.create_process(
        WORK, properties={"goal": f"{MARKER} goal", "__user_id__": zebra.users["alice"].id}
    )
    wrapper = await zebra.engine.create_process(
        supervised_run_definition(WORK), properties={}, parent_process_id=root.id
    )
    await zebra.engine.start_process(wrapper.id)
    task_id = await _pending_task(zebra, wrapper.id)
    form, submit = (reverse(n, args=[task_id]) for n in ("human_task_form", "human_task_submit"))
    api = reverse("api_task_complete", args=[task_id])
    answer = {"decision": "run"}

    # It waits on the owner, not on Alice; the goal's own pages stay hers.
    inbox = (await zebra.owner.get("/tasks/")).content.decode()
    assert f'href="{form}"' in inbox
    assert f"/processes/{root.id}/trace/" not in inbox
    assert f'name="bulk_task_ids" value="{task_id}"' not in inbox
    assert form not in (await zebra.alice.get("/tasks/")).content.decode()
    for process in (root, wrapper):
        url = reverse("process_trace", args=[process.id])
        assert (await zebra.owner.get(url)).status_code == 404
        assert (await zebra.alice.get(url)).status_code == 200

    assert (await zebra.alice.get(form)).status_code == 200
    assert (await zebra.alice.post(submit, answer)).status_code == 403
    assert (await zebra.alice.post(api, {}, content_type="application/json")).status_code == 403
    assert (await zebra.bob.get(form)).status_code == 404
    assert (await zebra.bob.post(submit, answer)).status_code == 404

    # Approvals are answered one at a time (#372), even by the owner posting the id.
    ids = {"bulk_task_ids": [task_id]}
    refused = await zebra.owner.post(reverse("bulk_answer"), {**ids, **answer})
    assert refused.status_code == 409
    for client in (zebra.alice, zebra.bob):
        ignored = await client.post(reverse("bulk_answer"), {**ids, **answer})
        assert ignored["Location"] == "/tasks/"
    assert await _pending_task(zebra, wrapper.id) == task_id

    # Clearing would stop Alice's goal, so the owner can only answer.
    cleared = await zebra.owner.post(reverse("bulk_clear"), {"bulk_task_ids": [task_id]})
    assert cleared["Location"] == "/tasks/?cleared=0"
    assert (await zebra.store.load_process(root.id, system=True)).state != ProcessState.FAILED

    assert (await zebra.owner.get(form)).status_code == 200
    assert (await zebra.owner.post(submit, answer)).status_code == 200
    assert (await zebra.store.load_process(wrapper.id, system=True)).state == ProcessState.COMPLETE


async def test_the_owner_reviews_another_users_bug_report(zebra):
    report = {"title": MARKER, "description": "It broke"}
    assert (await zebra.alice.post("/bugs/report/", report)).status_code == 200
    process = await ProcessInstanceModel.objects.aget()
    assert process.user_id == zebra.users["alice"].id
    task_id = await _pending_task(zebra, process.id)
    form = reverse("human_task_form", args=[task_id])

    pages = {
        name: (await getattr(zebra, name).get("/bugs/")).content.decode()
        for name in ("owner", "alice", "bob")
    }
    assert MARKER in pages["owner"] and form in pages["owner"]
    assert MARKER in pages["alice"] and form not in pages["alice"]
    assert MARKER not in pages["bob"]
    assert form in (await zebra.owner.get("/tasks/")).content.decode()

    submit = reverse("human_task_submit", args=[task_id])
    verdict = {"verdict": next(iter(bug_reports.VERDICTS))}
    assert (await zebra.alice.post(submit, verdict)).status_code == 403
    assert (await zebra.owner.post(submit, verdict)).status_code == 200
    await process.arefresh_from_db()
    assert (process.state, process.user_id) == ("complete", zebra.users["alice"].id)


# --- the daemon -------------------------------------------------------------------------------


async def test_a_goal_the_daemon_runs_stays_with_its_user(zebra, goal):
    """Started without a request user, answered by Alice, finished: still hers."""
    alice_id = zebra.users["alice"].id
    assert get_current_user_id() is None  # as in the daemon
    process = await zebra.engine.create_process(ASK, properties={"__user_id__": alice_id})
    await zebra.engine.start_process(process.id)
    task_id = await _pending_task(zebra, process.id)
    waiting = {t.id for t in await zebra.store.get_ready_tasks(system=True)}
    assert waiting == {goal["task"], task_id}

    response = await zebra.alice.post(
        reverse("human_task_submit", args=[task_id]), {"response": "yes"}
    )

    assert response.status_code == 200
    row = await ProcessInstanceModel.objects.aget(id=process.id)
    assert (row.state, row.user_id) == ("complete", alice_id)


async def test_a_later_save_does_not_change_the_user(zebra):
    from zebra_agent_web.middleware import _current_user_id_var

    async def save_as(user_id, process_id):
        token = _current_user_id_var.set(user_id)
        try:
            await zebra.store.save_process(
                ProcessInstance(id=process_id, definition_id="work-flow", properties={})
            )
        finally:
            _current_user_id_var.reset(token)
        return (await ProcessInstanceModel.objects.aget(id=process_id)).user_id

    alice_id, bob_id = zebra.users["alice"].id, zebra.users["bob"].id
    assert await save_as(alice_id, "p") == alice_id
    assert await save_as(None, "p") == alice_id
    assert await save_as(bob_id, "p") == alice_id
    assert await save_as(None, "system") is None
    assert await save_as(bob_id, "system") is None
    # Such a process, with no __user_id__ property, is still hers by its column.
    assert (await zebra.alice.get("/processes/p/trace/")).status_code == 200
    assert (await zebra.owner.get("/processes/p/trace/")).status_code == 404


async def test_a_replay_stays_with_the_goals_user(zebra, goal):
    response = await _call(zebra.alice, "process_replay", goal["done"], "")

    replay_id = response["Location"].split("/")[2]
    row = await ProcessInstanceModel.objects.aget(id=replay_id)
    assert row.user_id == zebra.users["alice"].id
    assert (await zebra.bob.get(response["Location"])).status_code == 404


# --- live progress ------------------------------------------------------------------------------


async def _connects(client: AsyncClient | None, run_id: str) -> bool:
    from zebra_agent_web.asgi import _inner_app

    headers = []
    if client is not None:
        cookie = "; ".join(f"{k}={m.value}" for k, m in client.cookies.items())
        headers.append((b"cookie", cookie.encode()))
    socket = WebsocketCommunicator(_inner_app, f"/ws/goal/{run_id}/", headers=headers)
    connected, _ = await socket.connect(timeout=10)
    if connected:
        assert (await socket.receive_json_from(timeout=10))["event"] in ("completed", "pending")
        await socket.disconnect()
    return connected


@pytest.mark.parametrize("run", ["done_run", "run", "starting"])
async def test_only_the_goals_user_can_watch_it(run, zebra, goal, monkeypatch):
    # A goal that has just started has neither a process nor a run record yet.
    monkeypatch.setitem(active_run_users, "just-started", zebra.users["alice"].id)
    run_id = goal.get(run, "just-started")

    assert await _connects(zebra.alice, run_id)
    assert not await _connects(zebra.bob, run_id)
    assert not await _connects(None, run_id)
    assert not await _connects(zebra.alice, MISSING)


async def test_run_status_says_not_found_for_another_users_active_goal(zebra, monkeypatch):
    monkeypatch.setitem(active_run_users, "just-started", zebra.users["alice"].id)

    mine = await zebra.alice.get("/api/runs/just-started/status/")
    assert mine.json()["status"] == "processing"
    assert (await zebra.bob.get("/api/runs/just-started/status/")).status_code == 404

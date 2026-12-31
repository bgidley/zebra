"""Tests for answering and clearing several inbox tasks at once (#372)."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import pytest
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
from zebra.storage.memory import InMemoryStore
from zebra.tasks.base import ExecutionContext, TaskAction
from zebra.tasks.registry import ActionRegistry
from zebra_agent_web.api import agent_engine, bulk_tasks, engine, inbox
from zebra_agent_web.api.inbox import inbox_items
from zebra_agent_web.api.ownership import Viewer

pytestmark = pytest.mark.django_db(transaction=True)

ANSWER = "/tasks/bulk/answer/"
CLEAR = "/tasks/bulk/clear/"


class Carry(TaskAction):
    """The rest of the goal: records its process, and can be held up."""

    seen: list[str] = []
    gate: asyncio.Event | None = None

    async def run(self, task: TaskInstance, context: ExecutionContext) -> TaskResult:
        if Carry.gate is not None:
            await Carry.gate.wait()
        Carry.seen.append(context.process.id)
        return TaskResult.ok(output="done")


class Spawn(TaskAction):
    """Starts a "stuck" goal as a subflow and waits for it."""

    async def run(self, task: TaskInstance, context: ExecutionContext) -> TaskResult:
        if context.subflow_results is not None:
            return TaskResult.ok(output="resumed")
        definition = await context.store.load_definition("stuck")
        child = await context.engine.create_process(
            definition,
            properties={"goal": "child", "what": "it broke"},
            parent_process_id=context.process.id,
            parent_task_id=task.id,
        )
        return TaskResult.suspend([child.id])


def _stuck(**changes) -> dict:
    decision = {"type": "string", "enum": ["retry", "abandon"], "default": "retry"} | changes
    return {
        "type": "object",
        "title": "I'm stuck",
        "description": "Goal {{goal}} failed",
        "required": ["decision"],
        "properties": {
            "what": {"type": "string", "title": "What", "default": "{{what}}", "readOnly": True},
            "decision": decision,
            "guidance": {"type": "string"},
        },
    }


def _definition(did: str, name: str, schema: dict, *, routed=False, **props) -> ProcessDefinition:
    route = {"condition": "route_name", "name": "yes"} if routed else {}
    return ProcessDefinition(
        id=did,
        name=name,
        first_task_id="ask",
        tasks={
            "ask": TaskDefinition(
                id="ask", name="Ask", auto=False, properties={"schema": schema, **props}
            ),
            "carry": TaskDefinition(id="carry", name="Carry", action="carry", auto=True),
        },
        routings=[RoutingDefinition(id="r1", source_task_id="ask", dest_task_id="carry", **route)],
    )


@pytest.fixture
async def wf(monkeypatch):
    from zebra_agent_web.api.identity import set_identity_sync

    await asyncio.to_thread(set_identity_sync, "Test User")
    Carry.seen, Carry.gate = [], None
    inbox.answering.clear()
    registry = ActionRegistry()
    registry.register_action("carry", Carry)
    registry.register_action("spawn", Spawn)
    wf_engine = WorkflowEngine(InMemoryStore(), registry)
    for definition in (
        _definition("stuck", "Main Loop", _stuck()),
        _definition("stuck-v2", "Main Loop", _stuck()),
        _definition("stuck-other", "Main Loop", _stuck(enum=["retry", "give up"])),
        _definition("routed", "Routed", _stuck(), routed=True),
        _definition("owned", "Import", _stuck(), owner_only=True),
    ):
        await wf_engine.store.save_definition(definition)

    async def _noop():
        return None

    monkeypatch.setattr(engine, "ensure_initialized", _noop)
    monkeypatch.setattr(agent_engine, "ensure_initialized", _noop)
    monkeypatch.setattr(engine, "get_store", lambda: wf_engine.store)
    monkeypatch.setattr(engine, "get_engine", lambda: wf_engine)
    monkeypatch.setattr(agent_engine, "get_agent_loop", lambda: SimpleNamespace(goal_timeout=30))
    yield wf_engine
    inbox.answering.clear()


async def _ask(wf, definition_id="stuck", parent=None, **props) -> tuple[str, str]:
    """Start a goal waiting on its question; returns (process id, task id)."""
    definition = await wf.store.load_definition(definition_id)
    process = await wf.create_process(
        definition,
        properties={"goal": "news", "what": "it broke", **props},
        parent_process_id=parent,
    )
    await wf.start_process(process.id)
    [task] = await wf.get_pending_tasks(process.id)
    return process.id, task.id


async def _interrupted(wf) -> tuple[str, str]:
    """A goal whose auto task recovery flagged for review."""
    process = ProcessInstance(
        id="p-review", definition_id="stuck", state=ProcessState.RUNNING, properties={}
    )
    task = TaskInstance(
        id="t-review",
        process_id=process.id,
        task_definition_id="carry",
        state=TaskState.RUNNING,
        foe_id="f",
        properties={MANUAL_REVIEW_FLAG: True},
    )
    await wf.store.save_process(process)
    await wf.store.save_task(task)
    return process.id, task.id


async def _settle() -> None:
    if bulk_tasks._background:
        await asyncio.wait_for(asyncio.gather(*bulk_tasks._background), 5)


async def _waiting(wf) -> list[str]:
    return [i["id"] for i in await inbox_items(wf.store, Viewer(wf.store, 0, is_owner=True))]


async def _state(wf, process_id: str) -> ProcessState:
    return (await wf.store.load_process(process_id, system=True)).state


def _form(*task_ids: str, **fields) -> dict:
    return {"bulk_task_ids": list(task_ids), **fields}


# --- answering ---------------------------------------------------------------------------


async def test_one_answer_reaches_every_task(authenticated_async_client, wf):
    a, ta = await _ask(wf, what="disk full")
    b, tb = await _ask(wf, "stuck-v2", what="no network")
    c, tc = await _ask(wf)

    response = await authenticated_async_client.post(
        ANSWER, _form(ta, tb, decision="abandon", guidance="stop")
    )
    await _settle()

    assert (response.status_code, response["Location"]) == (302, "/tasks/?answering=2")
    for pid, what in ((a, "disk full"), (b, "no network")):
        process = await wf.store.load_process(pid, system=True)
        assert process.state == ProcessState.COMPLETE
        # The task's own read-only text is stored with the answer, as its single form does
        assert process.properties["__task_output_ask"] == {
            "what": what,
            "decision": "abandon",
            "guidance": "stop",
        }
    assert sorted(Carry.seen) == sorted([a, b])
    assert await _waiting(wf) == [tc]
    assert await _state(wf, c) == ProcessState.RUNNING


async def test_same_output_as_the_single_form(authenticated_async_client, wf):
    a, ta = await _ask(wf)
    b, tb = await _ask(wf)
    page = (await authenticated_async_client.get(f"/tasks/{ta}/")).content.decode()
    fields = {"what": re.search(r'name="what" value="([^"]*)"', page)[1]}

    fields |= {"decision": "retry", "guidance": ""}
    await authenticated_async_client.post(f"/tasks/{ta}/submit/", fields)
    await authenticated_async_client.post(ANSWER, _form(tb, decision="retry", guidance=""))
    await _settle()

    single, bulk = [
        (await wf.store.load_process(p, system=True)).properties["__task_output_ask"]
        for p in (a, b)
    ]
    assert single == bulk


@pytest.mark.parametrize("other", ["stuck-other", "routed", "owned", "review"])
async def test_different_questions_are_refused(authenticated_async_client, wf, other):
    _, ta = await _ask(wf)
    _, tb = await _interrupted(wf) if other == "review" else await _ask(wf, other)
    before = await _waiting(wf)

    for response in (
        await authenticated_async_client.get(ANSWER, _form(ta, tb)),
        await authenticated_async_client.post(ANSWER, _form(ta, tb, decision="retry")),
    ):
        assert response.status_code == 409
        assert 'data-testid="bulk-mixed"' in response.content.decode()
    await _settle()

    assert await _waiting(wf) == before
    assert Carry.seen == []


async def test_a_different_prefilled_value_is_a_different_question(wf):
    await wf.store.save_definition(
        _definition("prefilled", "Prefilled", _stuck(enum=None, default="{{what}}"))
    )
    for what in ("x", "x", "y"):
        await _ask(wf, "prefilled", what=what)

    items = await inbox_items(wf.store, Viewer(wf.store, 0, is_owner=True))

    by_what = {}
    for i in items:
        what = i["question"].read_only["what"]["default"]
        by_what.setdefault(what, set()).add(i["question"].key)
    assert len(by_what["x"]) == 1
    assert by_what["x"].isdisjoint(by_what["y"])


async def test_page_shows_each_tasks_details(authenticated_async_client, wf):
    _, ta = await _ask(wf, what="disk full")
    _, tb = await _ask(wf, what="no network")

    response = await authenticated_async_client.get(ANSWER, _form(ta, tb))

    html = response.content.decode()
    assert response.status_code == 200
    assert "disk full" in html and "no network" in html
    assert re.findall(r'data-bulk-item="([^"]+)"', html) == [ta, tb]
    assert html.count('name="decision"') == 1
    assert 'name="what"' not in html
    assert "Answer 2 tasks" in html


async def test_invalid_answer_changes_nothing(authenticated_async_client, wf):
    _, ta = await _ask(wf)
    _, tb = await _ask(wf)

    response = await authenticated_async_client.post(
        ANSWER, _form(ta, tb, decision="nonsense", guidance="keep me")
    )
    await _settle()

    assert response.status_code == 400
    assert "keep me" in response.content.decode()
    assert await _waiting(wf) == [ta, tb]


async def test_route_is_required_and_passed_on(authenticated_async_client, wf):
    a, ta = await _ask(wf, "routed")
    b, tb = await _ask(wf, "routed")
    for route in ({}, {"next_route": "nope"}):
        refused = await authenticated_async_client.post(
            ANSWER, _form(ta, tb, decision="retry", **route)
        )
        assert refused.status_code == 400

    await authenticated_async_client.post(ANSWER, _form(ta, tb, decision="retry", next_route="yes"))
    await _settle()

    assert sorted(Carry.seen) == sorted([a, b])


async def test_failed_answer_comes_back_and_others_go_through(
    authenticated_async_client, wf, monkeypatch
):
    _, ta = await _ask(wf)
    b, tb = await _ask(wf)
    complete = wf.complete_task

    async def _flaky(task_id, result=None):
        if task_id == ta:
            raise RuntimeError("database unavailable")
        return await complete(task_id, result)

    monkeypatch.setattr(wf, "complete_task", _flaky)

    await authenticated_async_client.post(ANSWER, _form(ta, tb, decision="retry"))
    await _settle()

    assert await _state(wf, b) == ProcessState.COMPLETE
    assert await _waiting(wf) == [ta]


async def test_returns_at_once_and_second_submit_does_nothing(authenticated_async_client, wf):
    tasks = [(await _ask(wf))[1] for _ in range(5)]
    Carry.gate = asyncio.Event()

    form = _form(*tasks, decision="retry")
    response = await asyncio.wait_for(authenticated_async_client.post(ANSWER, form), 5)
    # More goals than run at a time: the ones still queued are hidden too
    assert await _waiting(wf) == []
    again = await authenticated_async_client.post(ANSWER, form)
    Carry.gate.set()
    await _settle()

    assert response["Location"] == "/tasks/?answering=5"
    assert again["Location"] == "/tasks/"
    assert len(Carry.seen) == 5
    assert inbox.answering == set()


async def test_ids_not_in_the_inbox_are_ignored(authenticated_async_client, wf):
    a, ta = await _ask(wf)
    done, t_done = await _ask(wf)
    await wf.fail_process(done, "over")

    nothing = await authenticated_async_client.post(
        ANSWER, _form(t_done, "missing", decision="retry")
    )
    some = await authenticated_async_client.post(
        ANSWER, _form(ta, t_done, "missing", decision="retry")
    )
    await _settle()

    assert nothing["Location"] == "/tasks/"
    assert some["Location"] == "/tasks/?answering=1"
    assert Carry.seen == [a]


async def test_answer_refused_by_the_process_lock_comes_back(
    authenticated_async_client, wf, monkeypatch
):
    pid, task = await _ask(wf)
    acquire = wf.store.acquire_lock

    async def _refused(*args, **kwargs):
        return False

    monkeypatch.setattr(wf.store, "acquire_lock", _refused)
    await authenticated_async_client.post(ANSWER, _form(task, decision="retry"))
    await _settle()
    assert await _waiting(wf) == [task]

    monkeypatch.setattr(wf.store, "acquire_lock", acquire)
    await authenticated_async_client.post(ANSWER, _form(task, decision="retry"))
    await _settle()
    assert await _state(wf, pid) == ProcessState.COMPLETE


async def test_hung_goal_is_failed_and_does_not_hold_up_the_rest(
    authenticated_async_client, wf, monkeypatch
):
    monkeypatch.setattr(agent_engine, "get_agent_loop", lambda: SimpleNamespace(goal_timeout=0.05))
    asked = [await _ask(wf) for _ in range(4)]
    Carry.gate = asyncio.Event()  # never set

    await authenticated_async_client.post(ANSWER, _form(*(t for _, t in asked), decision="retry"))
    await _settle()

    assert {await _state(wf, p) for p, _ in asked} == {ProcessState.FAILED}
    assert inbox.answering == set()


async def test_page_shows_what_the_single_page_shows(authenticated_async_client, wf):
    schema = _stuck() | {"title": "Review #{{issue}}"}
    await wf.store.save_definition(_definition("review", "Review", schema))
    ids = []
    for issue in ("12", "15"):
        _, task = await _ask(
            wf, "review", issue=issue, __task_output_carry={"response": f"draft {issue}"}
        )
        ids.append(task)

    html = (await authenticated_async_client.get(ANSWER, _form(*ids))).content.decode()

    for text in ("Review #12", "Review #15", "draft 12", "draft 15"):
        assert text in html
    assert re.search(r"<h1[^>]*>Ask</h1>", html)


# --- clearing ----------------------------------------------------------------------------


async def test_clear_mixed_selection(authenticated_async_client, wf):
    a, ta = await _ask(wf)
    r, tr = await _interrupted(wf)
    c, tc = await _ask(wf)

    response = await authenticated_async_client.post(
        CLEAR, _form(ta, tr, "missing"), headers={"HX-Request": "true"}
    )

    assert response["HX-Redirect"] == "/tasks/?cleared=2"
    assert [await _state(wf, p) for p in (a, r, c)] == [
        ProcessState.FAILED,
        ProcessState.FAILED,
        ProcessState.RUNNING,
    ]
    # The page, badge and dashboard strip all read inbox_items
    assert await _waiting(wf) == [tc]
    badge = (await authenticated_async_client.get("/nav/needs-you/")).content.decode()
    assert re.search(r">\s*1\s*</span>", badge)
    assert Carry.seen == []


async def test_clear_stops_the_parent_goal(authenticated_async_client, wf):
    """The parent waits on the cleared child; it must be failed, not resumed."""
    parent = ProcessDefinition(
        id="parent",
        name="Parent",
        first_task_id="spawn",
        tasks={
            "spawn": TaskDefinition(id="spawn", name="Spawn", action="spawn", auto=True),
            "carry": TaskDefinition(id="carry", name="Carry", action="carry", auto=True),
        },
        routings=[RoutingDefinition(id="r1", source_task_id="spawn", dest_task_id="carry")],
    )
    await wf.store.save_definition(parent)
    root = await wf.create_process(parent, properties={"goal": "news"})
    await wf.start_process(root.id)
    [child] = await wf.store.list_child_processes(root.id, system=True)
    [task] = await _waiting(wf)

    await authenticated_async_client.post(CLEAR, _form(task))

    assert await _state(wf, child.id) == ProcessState.FAILED
    assert await _state(wf, root.id) == ProcessState.FAILED
    assert Carry.seen == []


@pytest.mark.parametrize("owner", [True, False])
async def test_only_the_owner_clears_owner_only_tasks(
    authenticated_async_client, wf, monkeypatch, owner
):
    pid, task = await _ask(wf, "owned")

    async def _is_owner(user):
        return owner

    monkeypatch.setattr("zebra_agent_web.api.ownership.is_owner", _is_owner)

    response = await authenticated_async_client.post(CLEAR, _form(task))

    assert response["Location"] == f"/tasks/?cleared={int(owner)}"
    assert (await _state(wf, pid) == ProcessState.FAILED) is owner


async def test_clear_needs_post(authenticated_async_client, wf):
    _, task = await _ask(wf)

    response = await authenticated_async_client.get(CLEAR, _form(task))

    assert response.status_code == 405
    assert await _waiting(wf) == [task]


# --- inbox page --------------------------------------------------------------------------


async def test_inbox_offers_repeated_questions(authenticated_async_client, wf):
    for definition in ("stuck", "stuck-v2", "stuck-other", "owned", "owned"):
        await _ask(wf, definition)
    await _interrupted(wf)

    html = (await authenticated_async_client.get("/tasks/?cleared=3")).content.decode()

    assert html.count('type="checkbox" name="bulk_task_ids"') == 6
    keys = re.findall(r'data-question="([^"]*)"', html)
    assert keys.count("") == 3  # two owner approvals and the interrupted task
    [offered] = re.findall(r'data-select-question="([^"]+)"', html)
    assert keys.count(offered) == 2
    assert "Cleared 3 tasks." in html


@pytest.mark.parametrize("broken", [{"required": None}, {"required": True}, {"properties": None}])
async def test_malformed_form_does_not_hide_the_inbox(authenticated_async_client, wf, broken):
    await wf.store.save_definition(_definition("broken", "Broken", _stuck() | broken))
    pid, bad = await _ask(wf, "broken")
    _, good = await _ask(wf)

    html = (await authenticated_async_client.get("/tasks/")).content.decode()

    assert re.findall(r'data-inbox-item="([^"]+)"', html) == [bad, good]
    response = await authenticated_async_client.get(ANSWER, _form(bad))
    assert response.status_code == 409
    await authenticated_async_client.post(CLEAR, _form(bad))
    assert await _state(wf, pid) == ProcessState.FAILED

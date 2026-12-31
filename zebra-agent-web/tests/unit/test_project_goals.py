"""Goals in a project, through both goal paths and every entry point (#361).

The real Agent Main Loop runs on an in-memory engine with a scripted LLM, so these tests see
the prompts each step really sends.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import zebra_agent
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import AsyncClient, RequestFactory
from django.urls import reverse
from rest_framework.test import APIRequestFactory, force_authenticate
from zebra.core.engine import WorkflowEngine
from zebra.core.models import ProcessState
from zebra.storage.memory import InMemoryStore
from zebra_agent.ioc import IoCActionRegistry
from zebra_agent.library import WorkflowLibrary
from zebra_agent.loop import AgentLoop
from zebra_agent.metrics import WorkflowRun
from zebra_agent.projects import ProjectArchivedError, ProjectNotFoundError
from zebra_agent.storage import (
    InMemoryMemoryStore,
    InMemoryMetricsStore,
    InMemoryProjectStore,
)
from zebra_agent.storage.ethics_audit import InMemoryEthicsAuditStore
from zebra_agent_web.api import views, web_views
from zebra_agent_web.api.goals import queue_goal
from zebra_agent_web.api.identity import set_identity_sync
from zebra_agent_web.api.models import ProcessInstanceModel, ProjectModel, WorkflowRunModel
from zebra_agent_web.memory_store import DjangoMemoryStore
from zebra_agent_web.metrics_store import DjangoMetricsStore
from zebra_agent_web.project_store import DjangoProjectStore
from zebra_agent_web.storage import DjangoStore
from zebra_tasks.agent.continuation_assessor import SYSTEM_PROMPT as CONTINUATION_PROMPT
from zebra_tasks.agent.creator import WorkflowCreatorAction
from zebra_tasks.agent.selector import WorkflowSelectorAction
from zebra_tasks.agent.variant_creator import WorkflowVariantCreatorAction
from zebra_tasks.llm.base import LLMProvider, LLMResponse, TokenUsage
from zebra_tasks.llm.client import set_llm_factory

ALICE, BOB = 1, 2
GOAL = "Plan the spring beds"
TOPIC, INSTRUCTIONS, NOTE = "Growing vegetables", "Always use metric units", "The soil is clay"
PROJECT_TEXTS = (TOPIC, INSTRUCTIONS, NOTE)
MAIN_LOOP = Path(zebra_agent.__file__).parent.parent / "workflows" / "agent_main_loop.yaml"

WORKFLOW = """name: {name}
description: Answers a goal
use_when: Any goal
version: 1
first_task: answer
tasks:
  answer:
    name: Answer
    action: llm_call
    properties:
      system_prompt: EXECUTED WORKFLOW
      prompt: "{{{{goal}}}}"
      output_key: answer
routings: []
"""

GATED_WORKFLOW = """name: Answer
description: Answers a goal after its own ethics check
use_when: Any goal
version: 1
first_task: gate
tasks:
  gate:
    name: Gate
    action: ethics_gate
    properties:
      goal: "Think about: {{goal}}"
"""


class ScriptedLLM(LLMProvider):
    """Answers each step of the main loop and keeps the prompts it was sent."""

    def __init__(self, selection: dict | None = None) -> None:
        self.selection = selection or {"workflow_name": "Answer", "reasoning": "fits"}
        self.prompts: list[tuple[str, str]] = []

    @property
    def model(self) -> str:
        return "scripted"

    def sent(self, step: str) -> list[str]:
        return [prompt for name, prompt in self.prompts if name == step]

    @staticmethod
    def _step(system: str, user: str) -> str:
        if system == "EXECUTED WORKFLOW":
            return "execute"
        if system == WorkflowSelectorAction.SYSTEM_PROMPT:
            return "select"
        if system.startswith(WorkflowCreatorAction._PROMPT_HEADER):
            return "create"
        if system == WorkflowVariantCreatorAction.SYSTEM_PROMPT:
            return "variant"
        if system == CONTINUATION_PROMPT:
            return "continuation"
        if "Kantian" in system and "completed AI action" not in system:
            return "plan_review" if "Answer" in user or "Made" in user else "input_gate"
        return "other"

    async def complete(self, messages, **kwargs) -> LLMResponse:
        system, user = messages[0].content, messages[-1].content
        step = self._step(system, user)
        self.prompts.append((step, user))
        content = {
            "select": json.dumps(self.selection),
            "create": WORKFLOW.format(name="Made"),
            "variant": WORKFLOW.format(name="Made"),
            "continuation": json.dumps({"decision": "same_workflow", "rationale": "again"}),
            "execute": "done",
        }.get(step, json.dumps({"approved": True, "ethical": True, "concerns": []}))
        return LLMResponse(
            content=content,
            tool_calls=None,
            finish_reason="end_turn",
            usage=TokenUsage(input_tokens=1, output_tokens=1),
            model="scripted",
        )


@pytest.fixture
def llm():
    scripted = ScriptedLLM()
    previous = set_llm_factory(lambda model: scripted)
    yield scripted
    set_llm_factory(previous)


@pytest.fixture
async def zebra(tmp_path, llm):
    """An in-memory Zebra behind the web app's module-level accessors."""
    (tmp_path / "agent_main_loop.yaml").write_text(MAIN_LOOP.read_text())
    (tmp_path / "answer.yaml").write_text(WORKFLOW.format(name="Answer"))
    metrics, memory, projects = (
        InMemoryMetricsStore(),
        InMemoryMemoryStore(),
        InMemoryProjectStore(),
    )
    registry = IoCActionRegistry()
    registry.discover_and_register()
    engine = WorkflowEngine(InMemoryStore(), registry, extras={"__project_store__": projects})
    engine.extras["__ethics_audit_store__"] = InMemoryEthicsAuditStore()
    library = WorkflowLibrary(tmp_path, metrics)
    loop = AgentLoop(library=library, engine=engine, metrics=metrics, memory=memory)
    identity = {"user_display_name": "", "user_identity_id": ""}
    api = "zebra_agent_web.api."
    with (
        patch(api + "agent_engine.ensure_initialized", AsyncMock()),
        patch(api + "engine.ensure_initialized", AsyncMock()),
        patch(api + "agent_engine.get_library", return_value=library),
        patch(api + "agent_engine.get_metrics", return_value=metrics),
        patch(api + "agent_engine.get_projects", return_value=projects),
        patch(api + "agent_engine.get_agent_loop", return_value=loop),
        patch(api + "engine.get_engine", return_value=engine),
        # Alice is not the Zebra's owner; who that is comes from the database
        patch(api + "ownership.is_owner", AsyncMock(return_value=False)),
        patch(api + "identity.goal_identity", AsyncMock(return_value=identity)),
        patch(api + "identity.goal_identity_sync", return_value=identity),
        patch.object(web_views, "render", return_value=HttpResponse("started")),
        patch.object(
            web_views, "get_channel_layer", return_value=MagicMock(group_send=AsyncMock())
        ),
    ):
        yield SimpleNamespace(
            engine=engine,
            metrics=metrics,
            memory=memory,
            projects=projects,
            loop=loop,
            llm=llm,
            library_path=tmp_path,
        )


async def _garden(zebra) -> str:
    project = await zebra.projects.create_project(ALICE, "Garden", TOPIC, INSTRUCTIONS)
    await zebra.projects.add_document(ALICE, project.id, "Soil", NOTE)
    return project.id


async def _run(zebra, path: str, **kwargs):
    """Run GOAL as Alice through one of the two goal paths; return its root process."""
    kwargs.setdefault("user_id", ALICE)
    if path == "queue":
        process = await queue_goal(GOAL, **kwargs)
        await zebra.engine.start_process(process.id)
        return await zebra.engine.store.load_process(process.id, system=True)
    result = await zebra.loop.process_goal(GOAL, **kwargs)
    return await _process_of(zebra, result.run_id)


async def _all_processes(zebra):
    return await zebra.engine.store.list_processes(include_completed=True)


async def _process_of(zebra, run_id: str):
    (process,) = [p for p in await _all_processes(zebra) if p.properties.get("run_id") == run_id]
    return process


async def _finish_background() -> None:
    await asyncio.gather(*web_views._active_tasks.values())


both_paths = pytest.mark.parametrize("path", ["now", "queue"])


# --- prompts -----------------------------------------------------------------


@both_paths
@pytest.mark.parametrize(
    ("selection", "steps"),
    [
        ({"workflow_name": "Answer"}, ("input_gate", "select", "plan_review", "execute")),
        ({"create_new": True, "suggested_name": "Made"}, ("create", "execute")),
        (
            {"workflow_name": "Answer", "create_variant": True, "suggested_name": "Made"},
            ("variant", "execute"),
        ),
    ],
    ids=["existing", "new", "variant"],
)
async def test_project_texts_reach_every_prompt(zebra, path, selection, steps):
    zebra.llm.selection = selection
    project_id = await _garden(zebra)

    process = await _run(zebra, path, project_id=project_id)

    assert process.state == ProcessState.COMPLETE, process.properties.get("__error__")
    for step in steps:
        assert zebra.llm.sent(step), f"{step} made no LLM call"
        for prompt in zebra.llm.sent(step):
            assert GOAL in prompt
            for text in PROJECT_TEXTS:
                assert text in prompt, f"{text!r} missing from the {step} prompt"
    assert process.properties["goal"] == GOAL  # the stored goal is unchanged
    (goal,) = await zebra.projects.list_goals(ALICE, project_id)
    assert (goal.goal, goal.run_id, goal.process_id) == (
        GOAL,
        process.properties["run_id"],
        process.id,
    )


@both_paths
async def test_goal_outside_the_project_sees_none_of_it(zebra, path):
    await _garden(zebra)

    process = await _run(zebra, path)

    assert process.state == ProcessState.COMPLETE
    assert "__project_id__" not in process.properties
    assert "project_context" not in process.properties
    assert zebra.llm.sent("execute") == [GOAL]  # byte-identical to before projects
    everything = "\n".join(prompt for _, prompt in zebra.llm.prompts)
    assert not [t for t in (*PROJECT_TEXTS, "<project_") if t in everything]


async def test_queued_goal_uses_the_instructions_as_they_are_when_it_starts(zebra):
    project_id = await _garden(zebra)
    process = await queue_goal(GOAL, user_id=ALICE, project_id=project_id)
    await zebra.projects.update_project(ALICE, project_id, instructions="Use imperial units")

    await zebra.engine.start_process(process.id)

    for step in ("input_gate", "select", "plan_review", "execute"):
        (prompt,) = zebra.llm.sent(step)
        assert "Use imperial units" in prompt
        assert INSTRUCTIONS not in prompt
        assert NOTE in prompt


async def test_goal_queued_before_archiving_still_runs(zebra):
    project_id = await _garden(zebra)
    process = await queue_goal(GOAL, user_id=ALICE, project_id=project_id)
    await zebra.projects.set_archived(ALICE, project_id, True)

    await zebra.engine.start_process(process.id)

    process = await zebra.engine.store.load_process(process.id, system=True)
    assert process.state == ProcessState.COMPLETE
    assert INSTRUCTIONS in zebra.llm.sent("execute")[0]


async def test_goal_fails_when_its_project_was_deleted(zebra):
    project_id = await _garden(zebra)
    process = await queue_goal(GOAL, user_id=ALICE, project_id=project_id)
    await zebra.projects.delete_project(ALICE, project_id)

    await zebra.engine.start_process(process.id)

    process = await zebra.engine.store.load_process(process.id, system=True)
    assert process.state == ProcessState.FAILED
    assert "project no longer exists" in process.properties["__error__"]
    assert zebra.llm.prompts == []


@both_paths
async def test_child_processes_carry_the_project(zebra, path):
    project_id = await _garden(zebra)

    root = await _run(zebra, path, project_id=project_id)

    (child,) = await zebra.engine.store.list_child_processes(root.id, system=True)
    assert child.properties["__project_id__"] == project_id


@both_paths
async def test_project_goal_leaves_shared_memory_alone(zebra, path):
    """No conceptual memory and no personal knowledge, and the run says so."""
    process = await _run(zebra, path, project_id=await _garden(zebra))

    assert process.properties["conceptual_memory_update"]["skipped"] == "project"
    assert process.properties["knowledge_candidates"]["skipped"] == "project"
    assert await zebra.memory.get_conceptual_memories() == []


async def _audit(zebra) -> list:
    return await zebra.engine.extras["__ethics_audit_store__"].list_entries(limit=50)


@both_paths
async def test_ethics_audit_keeps_the_plain_goal(zebra, path):
    """The audit is never deleted, so project text must not be in its goals."""
    process = await _run(zebra, path, project_id=await _garden(zebra))

    assert process.state == ProcessState.COMPLETE
    entries = await _audit(zebra)
    assert {e.goal for e in entries} == {GOAL}
    assert "post_review" in {e.check_type for e in entries}


@both_paths
async def test_ethics_audit_of_a_gate_in_the_executed_workflow(zebra, path):
    """That gate judges the goal with the project, but records it without."""
    (zebra.library_path / "answer.yaml").write_text(GATED_WORKFLOW)
    await _run(zebra, path, project_id=await _garden(zebra))

    (judged,) = [p for _, p in zebra.llm.prompts if "Think about:" in p]
    for text in PROJECT_TEXTS:
        assert text in judged
    goals = [e.goal for e in await _audit(zebra)]
    assert f"Think about: {GOAL}" in goals
    assert set(goals) == {GOAL, f"Think about: {GOAL}"}


async def test_feedback_on_project_runs_never_reaches_conceptual_memory(zebra):
    """Not when it is given, nor through a later goal with the same workflow."""
    project_id = await _garden(zebra)
    inside = await _run(zebra, "now", project_id=project_id)
    outside = await _run(zebra, "now")
    zebra.llm.prompts.clear()

    assert await zebra.loop.record_feedback(inside.properties["run_id"], "SECRET feedback")
    await asyncio.sleep(0.05)
    assert zebra.llm.prompts == []
    assert await zebra.loop.record_feedback(outside.properties["run_id"], "OPEN feedback")
    await asyncio.sleep(0.05)
    assert len(zebra.llm.prompts) == 1
    await _run(zebra, "now")

    everything = "\n".join(prompt for _, prompt in zebra.llm.prompts)
    assert everything.count("User feedback on recent runs") >= 2
    assert "OPEN feedback" in everything
    learnt = [p for _, p in zebra.llm.prompts if "User feedback on recent runs" in p]
    assert not [p for p in learnt if "SECRET feedback" in p]


# --- refusals ----------------------------------------------------------------


@both_paths
@pytest.mark.parametrize(
    ("change", "user_id", "error"),
    [
        (None, BOB, ProjectNotFoundError),
        ("delete", ALICE, ProjectNotFoundError),
        ("archive", ALICE, ProjectArchivedError),
        (None, None, ValueError),
    ],
    ids=["second-user", "missing", "archived", "no-user"],
)
async def test_refused_goal_creates_nothing(zebra, path, change, user_id, error):
    project_id = await _garden(zebra)
    if change == "delete":
        await zebra.projects.delete_project(ALICE, project_id)
    if change == "archive":
        await zebra.projects.set_archived(ALICE, project_id, True)

    with pytest.raises(error):
        await _run(zebra, path, project_id=project_id, user_id=user_id)

    assert await _all_processes(zebra) == []
    assert zebra.llm.prompts == []


@both_paths
async def test_project_without_a_store_is_refused(zebra, path):
    project_id = await _garden(zebra)
    del zebra.engine.extras["__project_store__"]
    with pytest.raises(ValueError, match="no project store"):
        await _run(zebra, path, project_id=project_id)
    assert await _all_processes(zebra) == []


@both_paths
async def test_project_deleted_while_the_goal_is_created(zebra, path):
    """The process is removed before it starts, and the caller hears why."""
    project_id = await _garden(zebra)
    create = zebra.engine.create_process

    async def create_then_lose_the_project(*args, **kwargs):
        process = await create(*args, **kwargs)
        await zebra.projects.delete_project(ALICE, project_id)
        return process

    with (
        patch.object(zebra.engine, "create_process", create_then_lose_the_project),
        pytest.raises(ProjectNotFoundError),
    ):
        await _run(zebra, path, project_id=project_id)

    assert await _all_processes(zebra) == []


@both_paths
async def test_process_store_refuses_a_project_that_is_gone(zebra, path):
    """The process store checks the project too, as it saves a new process."""
    project_id = await _garden(zebra)
    refuse = AsyncMock(side_effect=ProjectNotFoundError())
    with (
        patch.object(zebra.engine.store, "save_process", refuse),
        pytest.raises(ProjectNotFoundError),
    ):
        await _run(zebra, path, project_id=project_id)
    assert await _all_processes(zebra) == []
    assert zebra.llm.prompts == []
    assert "__progress_callback__" not in zebra.engine.extras


async def test_queue_view_is_404_when_the_process_store_refuses(zebra):
    project_id = await _garden(zebra)
    refuse = AsyncMock(side_effect=ProjectNotFoundError())
    with patch.object(zebra.engine.store, "save_process", refuse):
        response = await _post(web_views.run_goal_queue, goal=GOAL, project_id=project_id)
    assert response.status_code == 404


@pytest.mark.django_db(transaction=True)
async def test_project_rows_deleted_before_a_queued_goal_starts(zebra):
    """The same on the real stores: queue the goal, delete the project's rows, start it."""
    store, projects = DjangoStore(), DjangoProjectStore()
    zebra.engine.store = store
    zebra.engine.extras["__project_store__"] = projects
    project = await projects.create_project(ALICE, "Garden", TOPIC, INSTRUCTIONS)
    process = await queue_goal(GOAL, user_id=ALICE, project_id=project.id)
    (goal,) = await projects.list_goals(ALICE, project.id)
    assert goal.process_id == process.id
    await ProjectModel.objects.filter(id=project.id).adelete()

    await zebra.engine.start_process(process.id)

    process = await store.load_process(process.id, system=True)
    assert process.state == ProcessState.FAILED
    assert "project no longer exists" in process.properties["__error__"]
    assert zebra.llm.prompts == []


@pytest.mark.parametrize("key", ["__project_id__", "project_context"])
async def test_extra_properties_cannot_name_a_project(zebra, key):
    with pytest.raises(ValueError, match="project_id"):
        await queue_goal(GOAL, user_id=BOB, extra_properties={key: await _garden(zebra)})
    assert await _all_processes(zebra) == []


# --- web views ---------------------------------------------------------------


async def _post(view, *args, user_id: int | None = ALICE, **data):
    request = RequestFactory().post("/", data)
    request.user = SimpleNamespace(id=user_id, is_authenticated=user_id is not None)
    response = await view(request, *args)
    await _finish_background()
    return response


both_views = pytest.mark.parametrize(
    "view", [web_views.run_goal_execute, web_views.run_goal_queue], ids=["execute", "queue"]
)


@both_views
async def test_views_run_the_goal_in_the_project(zebra, view):
    project_id = await _garden(zebra)

    response = await _post(view, goal=GOAL, project_id=project_id)

    assert response.status_code == 200
    (goal,) = await zebra.projects.list_goals(ALICE, project_id)
    process = await zebra.engine.store.load_process(goal.process_id, system=True)
    assert process.properties["__project_id__"] == project_id


@both_views
async def test_views_treat_a_blank_project_as_none(zebra, view):
    response = await _post(view, goal=GOAL, project_id=" ")
    assert response.status_code == 200
    processes = await _all_processes(zebra)
    assert processes and not [p for p in processes if "__project_id__" in p.properties]


@both_views
@pytest.mark.parametrize(
    ("case", "status"), [("second-user", 404), ("signed-out", 404), ("missing", 404), ("arch", 409)]
)
async def test_views_refuse_before_starting_anything(zebra, view, case, status):
    project_id = await _garden(zebra)
    if case == "arch":
        await zebra.projects.set_archived(ALICE, project_id, True)
    user_id = {"second-user": BOB, "signed-out": None}.get(case, ALICE)

    with patch.object(web_views, "_execute_goal_background", AsyncMock()) as background:
        response = await _post(
            view,
            user_id=user_id,
            goal=GOAL,
            project_id="nope" if case == "missing" else project_id,
        )

    assert response.status_code == status
    background.assert_not_called()
    assert await _all_processes(zebra) == []


async def test_queue_view_refusal_when_the_project_goes_after_the_check(zebra):
    project_id = await _garden(zebra)
    refuse = AsyncMock(side_effect=ProjectArchivedError("The project is archived"))
    with patch.object(zebra.projects, "record_goal", refuse):
        response = await _post(web_views.run_goal_queue, goal=GOAL, project_id=project_id)
    assert response.status_code == 409


# --- continue and follow-up --------------------------------------------------


async def _finished_run(zebra, project_id: str | None, run_id: str = "run-1") -> str:
    now = datetime.now(UTC)
    if project_id:
        await zebra.projects.record_goal(ALICE, project_id, GOAL, run_id)
    await zebra.metrics.record_run(
        WorkflowRun(
            id=run_id,
            workflow_name="Answer",
            goal=GOAL,
            started_at=now,
            completed_at=now,
            success=True,
            output="Beds planned",
            user_id=ALICE,
        )
    )
    return run_id


async def _api_continue(run_id: str, user_id: int = ALICE):
    request = APIRequestFactory().post("/", {"comment": "go on"}, format="json")
    force_authenticate(request, user=SimpleNamespace(id=user_id, is_authenticated=True))
    return await asyncio.to_thread(views.run_continue, request, run_id)


CONTINUES = {
    "web-now": lambda run_id: _post(web_views.run_continue, run_id, comment="go on"),
    "web-queue": lambda run_id: _post(
        web_views.run_continue, run_id, comment="go on", mode="queue"
    ),
    "api": _api_continue,
    "follow-up-now": lambda run_id: _post(
        web_views.run_goal_execute, goal="More", previous_run_id=run_id
    ),
    "follow-up-queue": lambda run_id: _post(
        web_views.run_goal_queue, goal="More", previous_run_id=run_id
    ),
}
continues = pytest.mark.parametrize("how", CONTINUES)


@continues
async def test_continued_run_stays_in_its_project(zebra, how):
    project_id = await _garden(zebra)
    run_id = await _finished_run(zebra, project_id)

    response = await CONTINUES[how](run_id)

    assert response.status_code in (200, 202)
    newest, first = await zebra.projects.list_goals(ALICE, project_id)
    assert first.run_id == run_id
    process = await zebra.engine.store.load_process(newest.process_id, system=True)
    if process.state == ProcessState.CREATED:
        await zebra.engine.start_process(process.id)
        process = await zebra.engine.store.load_process(process.id, system=True)
    # The assessor chose the same workflow: the selector never ran, the project still counts.
    assert process.properties["continuation_decision"] == "same_workflow"
    assert zebra.llm.sent("select") == []
    (executed,) = zebra.llm.sent("execute")
    assert "Beds planned" in executed
    for text in PROJECT_TEXTS:
        assert text in executed


@continues
async def test_continuing_a_run_in_an_archived_project_is_409(zebra, how):
    project_id = await _garden(zebra)
    run_id = await _finished_run(zebra, project_id)
    await zebra.projects.set_archived(ALICE, project_id, True)

    response = await CONTINUES[how](run_id)

    assert response.status_code == 409
    body = response.data["error"] if how == "api" else response.content.decode()
    assert "archived" in body
    assert await _all_processes(zebra) == []


@continues
async def test_continuing_a_run_in_no_project_stays_outside(zebra, how):
    await _garden(zebra)
    response = await CONTINUES[how](await _finished_run(zebra, None))
    assert response.status_code in (200, 202)
    processes = await _all_processes(zebra)
    assert processes and not [p for p in processes if "__project_id__" in p.properties]


@both_views
async def test_follow_up_cannot_move_a_run_to_another_project(zebra, view):
    run_id = await _finished_run(zebra, await _garden(zebra))
    other = await zebra.projects.create_project(ALICE, "Boat")

    response = await _post(view, goal="More", previous_run_id=run_id, project_id=other.id)

    assert response.status_code == 409
    assert await _all_processes(zebra) == []


# --- the pages, goal views, history and deletion together over the Django stores ---


class RejectingLLM(ScriptedLLM):
    """Refuses every goal at the ethics input gate."""

    async def complete(self, messages, **kwargs):
        response = await super().complete(messages, **kwargs)
        if self.prompts[-1][0] == "input_gate":
            response.content = json.dumps({"approved": False, "overall_reasoning": "Not this"})
        return response


@pytest.fixture
async def site(tmp_path, request):
    """The project pages and goal views over the Django stores, signed in."""
    llm = getattr(request, "param", ScriptedLLM)()
    previous = set_llm_factory(lambda model: llm)
    (tmp_path / "agent_main_loop.yaml").write_text(MAIN_LOOP.read_text())
    (tmp_path / "answer.yaml").write_text(WORKFLOW.format(name="Answer"))
    store, metrics, projects = DjangoStore(), DjangoMetricsStore(), DjangoProjectStore()
    registry = IoCActionRegistry()
    registry.discover_and_register()
    engine = WorkflowEngine(store, registry, extras={"__project_store__": projects})
    engine.extras["__ethics_audit_store__"] = InMemoryEthicsAuditStore()
    library = WorkflowLibrary(tmp_path, metrics)
    AgentLoop(library=library, engine=engine, metrics=metrics, memory=DjangoMemoryStore())
    await sync_to_async(set_identity_sync)("Test User")
    user = await get_user_model().objects.acreate_user(username="alice", password="x")
    client = AsyncClient()
    await client.aforce_login(user)
    api = "zebra_agent_web.api."
    with (
        patch(api + "agent_engine.ensure_initialized", AsyncMock()),
        patch(api + "engine.ensure_initialized", AsyncMock()),
        patch(api + "agent_engine.get_library", return_value=library),
        patch(api + "agent_engine.get_metrics", return_value=metrics),
        patch(api + "agent_engine.get_projects", return_value=projects),
        patch(api + "engine.get_engine", return_value=engine),
        patch(api + "engine.get_store", return_value=store),
    ):
        yield SimpleNamespace(client=client, engine=engine, llm=llm)
    set_llm_factory(previous)


async def _queue_goal(site) -> tuple[str, str]:
    """Make a project with a note through its forms and queue a goal; return its URL and process."""
    created = await site.client.post(
        reverse("project_create"),
        {"name": "Garden", "topic": "Vegetables", "instructions": "Use metric units"},
    )
    url = created["Location"]
    project_id = (await ProjectModel.objects.aget()).id
    note = {"title": "Soil", "text": "The soil is clay"}
    assert (
        await site.client.post(reverse("project_note_add", args=[project_id]), note)
    ).status_code == 302
    queued = await site.client.post(
        reverse("run_goal_queue"), {"goal": "Plan the beds", "project_id": project_id}
    )
    assert queued.status_code == 200, queued.content
    return url, (await ProcessInstanceModel.objects.aget()).id


async def _status(site, url: str) -> str:
    html = (await site.client.get(url)).content.decode()
    return html.split('data-testid="history-status"')[1].split(">")[1].split("<")[0]


@pytest.mark.django_db(transaction=True)
async def test_queue_run_and_delete_from_the_pages(site):
    url, process_id = await _queue_goal(site)
    assert await _status(site, url) == "Queued"

    await site.engine.start_process(process_id)

    assert await _status(site, url) == "Succeeded"
    (prompt,) = site.llm.sent("execute")
    assert "Use metric units" in prompt and "The soil is clay" in prompt

    deleted = await site.client.post(f"{url}delete/")

    assert deleted.status_code == 302
    assert (await site.client.get(url)).status_code == 404
    for model in (ProjectModel, ProcessInstanceModel, WorkflowRunModel):
        assert await model.objects.acount() == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("site", [RejectingLLM], indirect=True)
async def test_a_goal_the_ethics_gate_refuses_shows_as_rejected(site):
    url, process_id = await _queue_goal(site)

    await site.engine.start_process(process_id)

    assert await _status(site, url) == "Rejected"
    assert site.llm.sent("execute") == []

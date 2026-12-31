"""Deleting a project removes everything its goals left behind, and nothing else (#361).

The marker search reads every column of every installed model, so a table added later is
covered without changing this test.
"""

from __future__ import annotations

import asyncio
import io
import json
import threading
import uuid
import zipfile
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from zebra.core.engine import WorkflowEngine
from zebra.core.models import ProcessDefinition, ProcessState, TaskDefinition, TaskResult
from zebra.tasks.base import TaskAction
from zebra.tasks.registry import ActionRegistry
from zebra_agent.deletion import DataDeletor
from zebra_agent.export import DataExporter
from zebra_agent.postmortem import start_postmortem
from zebra_agent.projects import ProjectBusyError, ProjectNotFoundError
from zebra_agent.scheduler.goal_tracker import GoalTracker
from zebra_agent_web import project_deletion
from zebra_agent_web.api.models import (
    EthicsAuditEntryModel,
    FlowOfExecutionModel,
    LLMSpendModel,
    PostmortemModel,
    ProcessEventModel,
    ProcessInstanceModel,
    ProcessLockModel,
    ProjectDocumentModel,
    ProjectGoalModel,
    ProjectModel,
    TaskExecutionModel,
    TaskInstanceModel,
    WorkflowMemoryModel,
    WorkflowRunModel,
)
from zebra_agent_web.project_store import DjangoProjectStore
from zebra_agent_web.storage import DjangoStore

pytestmark = pytest.mark.django_db(transaction=True)

ALICE, BOB = 1, 2
#: The only models allowed to keep a deleted project's text: the append-only ethics audit.
ALLOWED_TO_KEEP = {"EthicsAuditEntryModel"}
#: Where the fixture data puts the marker, so an empty search cannot pass by accident.
SEEDED = {
    "EthicsAuditEntryModel",
    "PostmortemModel",
    "ProcessEventModel",
    "ProcessInstanceModel",
    "ProcessLockModel",
    "ProjectDocumentModel",
    "ProjectGoalModel",
    "ProjectModel",
    "TaskExecutionModel",
    "TaskInstanceModel",
    "WorkflowMemoryModel",
    "WorkflowRunModel",
}


@pytest.fixture
def store() -> DjangoProjectStore:
    return DjangoProjectStore()


def _id() -> str:
    return str(uuid.uuid4())


def _rows_with(marker: str) -> set[tuple[str, str, str]]:
    """``(model, pk, every column)`` of each row mentioning *marker*, in any installed model."""
    found = set()
    for model in apps.get_models():
        for values in model._default_manager.values():
            text = json.dumps(values, default=str, sort_keys=True)
            if marker in text:
                found.add((model.__name__, str(values[model._meta.pk.attname]), text))
    return found


def _models_with(marker: str) -> set[str]:
    return {model for model, _, _ in _rows_with(marker)}


def _everything() -> set[tuple[str, str, str]]:
    return _rows_with("")


def _process(*, state: str = "complete", user_id=ALICE, parent=None, pid=None, **props) -> str:
    pid = pid or _id()
    now = timezone.now()
    ProcessInstanceModel.objects.create(
        id=pid,
        definition_id="def-1",
        state=state,
        user_id=user_id,
        project_id=props.get("__project_id__"),  # as DjangoStore.save_process does
        properties=json.dumps(props),
        parent_process_id=parent,
        created_at=now,
        updated_at=now,
    )
    return pid


def _engine_rows(pid: str, marker: str, user_id=ALICE) -> None:
    """A task, flow, expired lock and journal event of process *pid*."""
    now = timezone.now()
    foe = _id()
    FlowOfExecutionModel.objects.create(id=foe, process_id=pid, created_at=now)
    TaskInstanceModel.objects.create(
        id=_id(),
        process_id=pid,
        task_definition_id="t",
        user_id=user_id,
        state="complete",
        foe_id=foe,
        properties=json.dumps({"prompt": marker}),
        result=json.dumps({"output": marker}),
        error=marker,
        created_at=now,
        updated_at=now,
    )
    ProcessEventModel.objects.create(
        id=_id(),
        process_id=pid,
        kind="task_completed",
        occurred_at=now,
        changed=json.dumps({"answer": marker}),
        error=marker,
    )
    ProcessLockModel.objects.create(
        process_id=pid, owner=marker, expires_at=now - timedelta(hours=1)
    )


def _run_rows(run_id: str, marker: str, user_id=ALICE) -> None:
    now = timezone.now()
    run = WorkflowRunModel.objects.create(
        id=run_id,
        workflow_name="Answer",
        user_id=user_id,
        goal=marker,
        started_at=now,
        output=marker,
        error=marker,
        continuation_comment=marker,
        continuation_rationale=marker,
    )
    TaskExecutionModel.objects.create(
        id=_id(),
        user_id=user_id,
        run=run,
        task_definition_id="t",
        task_name="T",
        execution_order=1,
        state="complete",
        started_at=now,
        output=marker,
        error=marker,
    )
    WorkflowMemoryModel.objects.create(
        id=_id(),
        user_id=user_id,
        timestamp=now,
        workflow_name="Answer",
        goal=marker,
        input_summary=marker,
        output_summary=marker,
        effectiveness_notes=marker,
        user_feedback=marker,
        run_id=run_id,
    )


def _postmortem(run_id: str, marker: str, user_id=ALICE) -> None:
    PostmortemModel.objects.create(
        id=_id(),
        user_id=user_id,
        timestamp=timezone.now(),
        run_id=run_id,
        goal=marker,
        trigger="failure",
        what_happened=marker,
        root_cause=marker,
        lesson=marker,
        voice=marker,
    )


async def _seed(store: DjangoProjectStore, marker: str, user_id: int = ALICE) -> SimpleNamespace:
    """A project with every kind of trace a goal can leave, all carrying *marker*."""
    project = await store.create_project(user_id, marker, marker, marker)
    await store.add_document(user_id, project.id, marker, marker)
    own = {"__project_id__": project.id, "__user_id__": user_id, "goal": marker}

    # A finished goal: main loop, goal workflow child, grandchild and llm_agent tool child.
    run_id, tool_run_id = _id(), _id()
    await store.record_goal(user_id, project.id, marker, run_id)
    root = _process(user_id=user_id, run_id=run_id, project_context={"name": marker}, **own)
    await store.set_goal_process(user_id, run_id, root)
    child = _process(user_id=None, parent=root, goal=marker)
    grandchild = _process(user_id=None, parent=child, answer=marker)
    tool_ids = {"run_id": tool_run_id, "__tool_run_id__": tool_run_id}
    tool_child = _process(user_id=user_id, parent=child, **tool_ids, goal=marker)

    # Its postmortem process and a replay: separate root processes.
    postmortem = _process(user_id=user_id, run_id=run_id, **own)
    replay = _process(user_id=user_id, __replay__={"of": child}, **own)

    # A queued goal, and a failed one that crashed before its process was linked.
    queued_run, unlinked_run = _id(), _id()
    await store.record_goal(user_id, project.id, marker, queued_run)
    queued = _process(user_id=user_id, state="created", run_id=queued_run, **own)
    await store.set_goal_process(user_id, queued_run, queued)
    await store.record_goal(user_id, project.id, marker, unlinked_run)
    unlinked = _process(
        user_id=user_id, state="failed", run_id=unlinked_run, __error__=marker, **own
    )

    processes = [root, child, grandchild, tool_child, postmortem, replay]
    processes += [queued, unlinked]
    for pid in processes:
        _engine_rows(pid, marker, user_id)
    for rid in (run_id, tool_run_id, unlinked_run):
        _run_rows(rid, marker, user_id)
    _postmortem(run_id, marker, user_id)
    EthicsAuditEntryModel.objects.create(
        id=_id(),
        process_id=root,
        goal=marker,
        approved=True,
        overall_reasoning=marker,
        check_type="kantian",
        user_id=user_id,
        evaluated_at=timezone.now(),
    )
    LLMSpendModel.objects.create(occurred_at=timezone.now(), process_id=root, model="m")
    return SimpleNamespace(
        project=project,
        root=root,
        child=child,
        run_id=run_id,
        processes=processes,
    )


# --- nothing left ------------------------------------------------------------------------


async def test_no_text_of_the_project_is_left_anywhere_but_the_ethics_audit(store):
    a = await _seed(store, "ZZMARKER-alpha")
    assert _models_with("ZZMARKER-alpha") == SEEDED

    counts = await store.delete_project(ALICE, a.project.id)

    assert _models_with("ZZMARKER-alpha") == ALLOWED_TO_KEEP
    assert counts == {
        "projects": 1,
        "documents": 1,
        "goals": 3,
        "processes": 8,
        "tasks": 8,
        "flows_of_execution": 8,
        "process_locks": 8,
        "process_events": 8,
        "runs": 3,
        "task_executions": 3,
        "workflow_memories": 3,
        "postmortems": 1,
    }
    assert LLMSpendModel.objects.count() == 1


async def test_other_projects_and_users_keep_everything(store):
    a = await _seed(store, "ZZMARKER-alpha")
    await _seed(store, "ZZMARKER-second")
    await _seed(store, "ZZMARKER-bob", user_id=BOB)

    # Rows that only look related. None of them may go.
    keep = "ZZMARKER-keep"
    goal_mentioning_id = _process(state="running", goal=f"{keep} delete project {a.project.id}")
    mentioning_run = _process(goal=f"{keep} what happened in run {a.run_id}?")
    nested = _process(goal=keep, previous={"__project_id__": a.project.id, "run_id": a.run_id})
    bobs_claim = _process(user_id=BOB, goal=keep, __project_id__=a.project.id)
    bobs_child = _process(user_id=BOB, parent=a.root, goal=keep)
    WorkflowMemoryModel.objects.create(
        id=_id(),
        user_id=BOB,
        timestamp=timezone.now(),
        workflow_name="Answer",
        goal=keep,
        input_summary="",
        output_summary="",
        run_id=a.run_id,
    )
    before = {m: _rows_with(f"ZZMARKER-{m}") for m in ("second", "bob", "keep")}
    assert all(before.values())

    await store.delete_project(ALICE, a.project.id)

    assert {m: _rows_with(f"ZZMARKER-{m}") for m in before} == before
    survivors = [goal_mentioning_id, mentioning_run, nested, bobs_claim, bobs_child]
    assert ProcessInstanceModel.objects.filter(id__in=survivors).count() == len(survivors)


async def test_another_user_cannot_delete(store):
    a = await _seed(store, "ZZMARKER-alpha")
    before = _everything()

    with pytest.raises(ProjectNotFoundError):
        await store.delete_project(BOB, a.project.id)

    assert _everything() == before


async def test_a_run_another_project_recorded_is_not_taken(store):
    mine = await store.create_project(ALICE, "Mine")
    other = await store.create_project(ALICE, "Other")
    theirs = _id()
    await store.record_goal(ALICE, other.id, "g", theirs)
    _run_rows(theirs, "ZZMARKER-other")
    _process(__project_id__=mine.id, run_id=theirs, __tool_run_id__=theirs)

    counts = await store.delete_project(ALICE, mine.id)

    assert (counts["processes"], counts["runs"], counts["workflow_memories"]) == (1, 0, 0)
    assert WorkflowRunModel.objects.filter(id=theirs).exists()


async def test_a_run_a_workflow_was_only_told_about_is_not_taken(store):
    """A project goal's sub-workflow gets another run's id as an input ("explain that run")."""
    a = await _seed(store, "ZZMARKER-alpha")
    outside_run = _id()
    outside = _process(run_id=outside_run, goal="ZZMARKER-outside")
    _run_rows(outside_run, "ZZMARKER-outside")
    _postmortem(outside_run, "ZZMARKER-outside")
    explainer = _process(parent=a.child, run_id=outside_run, __project_id__=a.project.id)
    before = _rows_with("ZZMARKER-outside")

    await store.delete_project(ALICE, a.project.id)

    assert _rows_with("ZZMARKER-outside") == before
    assert ProcessInstanceModel.objects.filter(id=outside).exists()
    assert not ProcessInstanceModel.objects.filter(id=explainer).exists()


async def test_lookups_do_not_grow_with_the_number_of_goals(store):
    project = await store.create_project(ALICE, "Many")
    for i in range(60):
        await store.record_goal(ALICE, project.id, "g", f"run-{i}")
        root = _process(run_id=f"run-{i}", __project_id__=project.id)
        await store.set_goal_process(ALICE, f"run-{i}", root)
        _process(parent=root)

    with CaptureQueriesContext(connection) as queries:
        with transaction.atomic():
            states, runs = project_deletion._lock_processes(ALICE, project.id)

    assert (len(states), len(runs)) == (120, 60)
    assert len(queries) < 15
    assert not any("LIKE" in q["sql"].upper() for q in queries)


async def test_a_replay_of_a_project_goal_belongs_to_the_project(store):
    engine = _engine(store)
    project, process = await _queued(engine, store)
    await engine.start_process(process.id)
    [task] = await engine.get_pending_tasks(process.id)
    await engine.complete_task(task.id)

    replay = await engine.create_replay(process.id)
    counts = await store.delete_project(ALICE, project.id)

    assert counts["processes"] == 2
    assert not ProcessInstanceModel.objects.filter(id=replay.id).exists()


async def test_a_step_finishing_after_the_deletion_writes_nothing_back(store):
    """A cancelled goal's call returns after its project, which looked abandoned, is gone."""
    started, release = asyncio.Event(), asyncio.Event()

    class Slow(TaskAction):
        async def run(self, task, context):
            started.set()
            await release.wait()
            return TaskResult.ok(output="ZZMARKER-queued")

    engine = _engine(store)
    engine.actions.register_action("slow", Slow)
    definition = ProcessDefinition(
        id="slow-def",
        name="Slow",
        first_task_id="slow",
        tasks={"slow": TaskDefinition(id="slow", name="Slow", action="slow")},
        routings=[],
    )
    project = await store.create_project(ALICE, "ZZMARKER-queued")
    process = await engine.create_process(
        definition, properties={"__project_id__": project.id, "__user_id__": ALICE}
    )
    run = asyncio.create_task(engine.start_process(process.id))
    await started.wait()
    await engine.fail_process(process.id, "Cancelled")
    ProcessLockModel.objects.update(expires_at=timezone.now() - timedelta(hours=1))
    await store.delete_project(ALICE, project.id)

    release.set()
    await asyncio.gather(run, return_exceptions=True)

    assert _models_with("ZZMARKER-queued") == set()
    assert not TaskInstanceModel.objects.filter(process_id=process.id).exists()


async def test_a_cancelled_goal_blocks_deletion_until_its_step_has_returned(store):
    """The step writes a memory itself, so discarding its result afterwards is too late."""
    started, release = asyncio.Event(), asyncio.Event()

    class Remembers(TaskAction):
        async def run(self, task, context):
            started.set()
            await release.wait()
            _run_rows(context.get_process_property("run_id"), "ZZMARKER-late")
            return TaskResult.ok()

    engine = _engine(store)
    engine.actions.register_action("remembers", Remembers)
    definition = ProcessDefinition(
        id="late-def",
        name="Late",
        first_task_id="late",
        tasks={"late": TaskDefinition(id="late", name="Late", action="remembers")},
        routings=[],
    )
    project = await store.create_project(ALICE, "ZZMARKER-late")
    run_id = _id()
    await store.record_goal(ALICE, project.id, "ZZMARKER-late", run_id)
    process = await engine.create_process(
        definition,
        properties={"__project_id__": project.id, "__user_id__": ALICE, "run_id": run_id},
    )
    run = asyncio.create_task(engine.start_process(process.id))
    await started.wait()
    await engine.fail_process(process.id, "Cancelled")
    # The engine never renews its 30 second lock, so a longer step outlives it.
    ProcessLockModel.objects.update(expires_at=timezone.now() - timedelta(minutes=5))
    with pytest.raises(ProjectBusyError, match="stopped goal"):
        await store.delete_project(ALICE, project.id)

    release.set()
    await asyncio.gather(run, return_exceptions=True)
    assert "WorkflowMemoryModel" in _models_with("ZZMARKER-late")
    await store.delete_project(ALICE, project.id)

    assert _models_with("ZZMARKER-late") == set()


async def test_a_process_that_was_never_linked_is_found_by_its_property(store):
    project = await store.create_project(ALICE, "P")
    pid = _process(state="created", __project_id__=project.id, goal="g")  # no ProjectGoal

    counts = await store.delete_project(ALICE, project.id)

    assert counts["processes"] == 1
    assert not ProcessInstanceModel.objects.filter(id=pid).exists()


async def test_more_ids_than_oracle_allows_in_one_list(store):
    project = await store.create_project(ALICE, "Big")
    now = timezone.now()
    n = 1100
    goals, processes, runs = [], [], []
    for i in range(n):
        run_id, pid = f"run-{i}", f"proc-{i}"
        goals.append(
            ProjectGoalModel(
                id=_id(),
                project_id=project.id,
                user_id=ALICE,
                goal="ZZMARKER-big",
                run_id=run_id,
                process_id=pid,
                created_at=now,
            )
        )
        common = {"definition_id": "d", "state": "complete", "created_at": now, "updated_at": now}
        processes.append(
            ProcessInstanceModel(
                id=pid,
                user_id=ALICE,
                properties=json.dumps({"run_id": run_id, "goal": "ZZMARKER-big"}),
                **common,
            )
        )
        processes.append(
            ProcessInstanceModel(
                id=f"child-{i}",
                parent_process_id=pid,
                properties=json.dumps({"goal": "ZZMARKER-big"}),
                **common,
            )
        )
        runs.append(
            WorkflowRunModel(
                id=run_id, user_id=ALICE, workflow_name="w", goal="ZZMARKER-big", started_at=now
            )
        )
    ProjectGoalModel.objects.bulk_create(goals)
    ProcessInstanceModel.objects.bulk_create(processes)
    WorkflowRunModel.objects.bulk_create(runs)

    counts = await store.delete_project(ALICE, project.id)

    assert (counts["goals"], counts["processes"], counts["runs"]) == (n, 2 * n, n)
    assert _models_with("ZZMARKER-big") == set()


# --- refused while busy ------------------------------------------------------------------


@pytest.mark.parametrize("state", ["running", "paused"])
@pytest.mark.parametrize(
    "who", ["root", "unlinked", "child", "postmortem", "replay"], ids=lambda w: w
)
async def test_refused_while_executing_or_waiting_and_nothing_changes(store, who, state):
    a = await _seed(store, "ZZMARKER-alpha")
    extra = {
        "root": lambda: a.root,
        "unlinked": lambda: _process(__project_id__=a.project.id),
        "child": lambda: a.child,  # under a finished goal, e.g. spawned with wait: false
        "postmortem": lambda: _process(run_id=a.run_id, __project_id__=a.project.id),
        "replay": lambda: _process(__replay__={"of": a.root}, __project_id__=a.project.id),
    }[who]()
    ProcessInstanceModel.objects.filter(id=extra).update(state=state)
    before = _everything()

    with pytest.raises(ProjectBusyError):
        await store.delete_project(ALICE, a.project.id)

    assert _everything() == before


async def test_refused_while_the_engine_holds_a_process_lock(store):
    a = await _seed(store, "ZZMARKER-alpha")
    ProcessLockModel.objects.filter(process_id=a.root).update(
        expires_at=timezone.now() + timedelta(seconds=30)
    )
    before = _everything()

    with pytest.raises(ProjectBusyError):
        await store.delete_project(ALICE, a.project.id)

    assert _everything() == before


async def test_an_error_part_way_rolls_everything_back(store, monkeypatch):
    a = await _seed(store, "ZZMARKER-alpha")
    before = _everything()

    def _boom(*args, **kwargs):
        # Processes and runs of the first batch are already deleted by now.
        assert not ProcessInstanceModel.objects.filter(id=a.root).exists()
        raise RuntimeError("disk full")

    monkeypatch.setattr(PostmortemModel.objects, "filter", _boom)
    with pytest.raises(RuntimeError, match="disk full"):
        await store.delete_project(ALICE, a.project.id)
    monkeypatch.undo()

    assert _everything() == before


# --- the engine and the daemon -------------------------------------------------------------


def _definition() -> ProcessDefinition:
    return ProcessDefinition(
        id="ask-def",
        name="Ask",
        first_task_id="ask",
        tasks={"ask": TaskDefinition(id="ask", name="Ask", auto=False)},
        routings=[],
    )


def _engine(store: DjangoProjectStore) -> WorkflowEngine:
    return WorkflowEngine(DjangoStore(), ActionRegistry(), extras={"__project_store__": store})


async def _queued(engine: WorkflowEngine, store: DjangoProjectStore):
    project = await store.create_project(ALICE, "ZZMARKER-queued")
    await store.record_goal(ALICE, project.id, "ZZMARKER-queued", "run-q")
    process = await engine.create_process(
        _definition(),
        properties={
            "__project_id__": project.id,
            "__user_id__": ALICE,
            "run_id": "run-q",
            "goal": "ZZMARKER-queued",
        },
    )
    await store.set_goal_process(ALICE, "run-q", process.id)
    return project, process


async def test_a_waiting_goal_blocks_deletion_and_a_finished_one_does_not(store):
    engine = _engine(store)
    project, process = await _queued(engine, store)
    await engine.start_process(process.id)

    with pytest.raises(ProjectBusyError):
        await store.delete_project(ALICE, project.id)

    [task] = await engine.get_pending_tasks(process.id)
    await engine.complete_task(task.id)
    assert (await engine.store.load_process(process.id, system=True)).state == ProcessState.COMPLETE
    counts = await store.delete_project(ALICE, project.id)

    # The engine drops finished tasks itself; the flows and the journal stay.
    assert counts["processes"] == 1
    assert counts["flows_of_execution"] >= 1 and counts["process_events"] >= 1
    assert _models_with("ZZMARKER-queued") == set()


async def test_a_daemon_holding_a_deleted_queued_goal_cannot_bring_it_back(store):
    engine = _engine(store)
    project, picked = await _queued(engine, store)  # the daemon has picked it

    await store.delete_project(ALICE, project.id)
    with pytest.raises(ProjectNotFoundError):
        await GoalTracker(engine).start(picked)

    assert _models_with("ZZMARKER-queued") == set()


async def test_deletion_between_the_engine_loading_and_starting_a_goal(store, monkeypatch):
    engine = _engine(store)
    project, process = await _queued(engine, store)
    load_definition = engine.store.load_definition

    async def _delete_first(definition_id):
        # start_process has already read the process as CREATED.
        await store.delete_project(ALICE, project.id)
        return await load_definition(definition_id)

    monkeypatch.setattr(engine.store, "load_definition", _delete_first)
    with pytest.raises(ProjectNotFoundError):
        await engine.start_process(process.id)

    assert _models_with("ZZMARKER-queued") == set()


async def test_no_process_is_created_for_a_project_that_is_gone(store):
    engine = _engine(store)

    with pytest.raises(ProjectNotFoundError):
        await engine.create_process(_definition(), properties={"__project_id__": _id()})

    assert not ProcessInstanceModel.objects.exists()


def _needs_row_locks() -> None:
    if not connection.features.has_select_for_update:
        pytest.skip("needs row locks (runs on PostgreSQL in the unit-postgres CI job)")


async def test_a_goal_starting_during_the_deletion_waits_and_fails(store, monkeypatch):
    _needs_row_locks()
    engine = _engine(store)
    project, stale = await _queued(engine, store)
    locked, release = threading.Event(), threading.Event()
    refuse_if_busy = project_deletion._refuse_if_busy

    def _pause(states):
        refuse_if_busy(states)
        locked.set()
        assert release.wait(10)

    monkeypatch.setattr(project_deletion, "_refuse_if_busy", _pause)
    deletion = asyncio.create_task(store.delete_project(ALICE, project.id))
    assert await asyncio.to_thread(locked.wait, 10)
    start = asyncio.create_task(GoalTracker(engine).start(stale))
    done, _ = await asyncio.wait({start}, timeout=1)
    assert not done, "the goal was saved while its project was being deleted"
    release.set()

    assert (await deletion)["processes"] == 1
    with pytest.raises(ProjectNotFoundError):
        await start
    assert _models_with("ZZMARKER-queued") == set()


async def test_a_deletion_during_a_goal_start_waits_and_is_refused(store, monkeypatch):
    _needs_row_locks()
    engine = _engine(store)
    project, process = await _queued(engine, store)
    saving, release = threading.Event(), threading.Event()
    update_or_create = ProcessInstanceModel.objects.update_or_create

    def _pause(*args, **kwargs):
        saving.set()
        assert release.wait(10)
        return update_or_create(*args, **kwargs)

    monkeypatch.setattr(ProcessInstanceModel.objects, "update_or_create", _pause)
    running = process.model_copy(update={"state": ProcessState.RUNNING})
    start = asyncio.create_task(engine.store.save_process(running))
    assert await asyncio.to_thread(saving.wait, 10)
    deletion = asyncio.create_task(store.delete_project(ALICE, project.id))
    done, _ = await asyncio.wait({deletion}, timeout=1)
    assert not done, "the deletion did not wait for the goal's state"
    release.set()

    await start
    with pytest.raises(ProjectBusyError):
        await deletion
    assert (await engine.store.load_process(process.id, system=True)).state == ProcessState.RUNNING


@pytest.mark.parametrize("carried", [True, False], ids=["from-process", "from-run-only"])
async def test_a_postmortem_process_belongs_to_the_runs_project(store, carried):
    engine = _engine(store)
    project = await store.create_project(ALICE, "P")
    await store.record_goal(ALICE, project.id, "g", "run-pm")
    library = SimpleNamespace(get_workflow=lambda name: _definition())
    source = {"__user_id__": ALICE}
    if carried:
        source["__project_id__"] = project.id

    pid = await start_postmortem(
        engine, library, trigger="low_rating", goal="g", run_id="run-pm", source_properties=source
    )

    process = await engine.store.load_process(pid, system=True)
    assert process.properties["__project_id__"] == project.id


# --- export and "delete my data" -----------------------------------------------------------


async def _export(store: DjangoProjectStore, user_id: int) -> tuple[list, list]:
    archive = await DataExporter().export_user_data(user_id=str(user_id), project_store=store)
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        projects = json.loads(zf.read("projects.json"))["projects"]
        return projects, json.loads(zf.read("manifest.json"))["sections"]


async def test_export_then_hard_delete(store):
    kept = await store.create_project(ALICE, "Garden", "Veg", "Metric")
    await store.add_document(ALICE, kept.id, "Soil", "Clay")
    await store.record_goal(ALICE, kept.id, "Plan", "run-1")
    archived = await store.create_project(ALICE, "Old")
    await store.set_archived(ALICE, archived.id, True)
    bobs = await store.create_project(BOB, "Bob's")
    await store.add_document(BOB, bobs.id, "n", "x")

    projects, sections = await _export(store, ALICE)

    assert "projects" in sections
    by_name = {p["name"]: p for p in projects}
    assert set(by_name) == {"Garden", "Old"}
    assert by_name["Garden"]["instructions"] == "Metric"
    assert [n["text"] for n in by_name["Garden"]["notes"]] == ["Clay"]
    assert [g["run_id"] for g in by_name["Garden"]["goals"]] == ["run-1"]
    assert by_name["Old"]["archived_at"]

    soft = await DataDeletor().delete_user_data(ALICE, hard=False)
    assert soft.projects_deleted == 0 and ProjectModel.objects.filter(user_id=ALICE).count() == 2

    report = await DataDeletor().delete_user_data(ALICE, hard=True)

    totals = report.as_dict()["totals"]
    assert (totals["projects"], totals["project_documents"], totals["project_goals"]) == (2, 1, 1)
    assert totals["grand_total"] == 4
    for model in (ProjectModel, ProjectDocumentModel, ProjectGoalModel):
        assert not model.objects.filter(user_id=ALICE).exists()
    assert ProjectModel.objects.filter(user_id=BOB).count() == 1
    assert ProjectDocumentModel.objects.filter(user_id=BOB).count() == 1


async def test_the_web_export_includes_projects(store, monkeypatch):
    from asgiref.sync import sync_to_async
    from zebra_agent_web.api import agent_engine, engine, views

    await store.create_project(ALICE, "Garden")

    async def _ready():
        return None

    monkeypatch.setattr(agent_engine, "ensure_initialized", _ready)
    monkeypatch.setattr(engine, "ensure_initialized", _ready)
    for name in ("get_memory", "get_metrics", "get_knowledge", "get_library"):
        monkeypatch.setattr(agent_engine, name, lambda: None)
    monkeypatch.setattr(engine, "get_store", lambda: None)
    monkeypatch.setattr(agent_engine, "get_projects", lambda: store)

    archive = await sync_to_async(views._export_data_impl, thread_sensitive=False)(str(ALICE))

    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        assert [p["name"] for p in json.loads(zf.read("projects.json"))["projects"]] == ["Garden"]

"""Tests for goal_outcome() and project_goal_history() (#361).

The outcomes are driven through the real Agent Main Loop (with stubbed LLM steps) where
the way a goal ends matters, so that a change to the loop shows up here.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from zebra.core.engine import MANUAL_REVIEW_FLAG, WorkflowEngine
from zebra.core.models import (
    ProcessDefinition,
    ProcessInstance,
    ProcessState,
    TaskDefinition,
    TaskInstance,
    TaskResult,
    TaskState,
)
from zebra.storage.memory import InMemoryStore
from zebra.tasks.base import TaskAction
from zebra_tasks.agent.assess_and_record import AssessAndRecordAction
from zebra_tasks.agent.execute_workflow import ExecuteGoalWorkflowAction

from tests.test_ethics_workflow import (
    StubEthicsGateApprove,
    StubEthicsGateEscalate,
    StubEthicsGateReject,
    StubExecuteWorkflow,
    StubExecuteWorkflowFails,
    _make_registry,
    _no_help_request_llm,  # noqa: F401 - autouse fixture
    definition,  # noqa: F401 - fixture
)
from zebra_agent import goal_outcome as module
from zebra_agent.goal_outcome import (
    NEVER_LINKED,
    NO_RECORD,
    NO_RESULT,
    UNREADABLE,
    GoalOutcome,
    goal_outcome,
    project_goal_history,
)
from zebra_agent.metrics import WorkflowRun
from zebra_agent.projects import ProjectNotFoundError
from zebra_agent.storage import InMemoryMetricsStore, InMemoryProjectStore

USER = 1
OTHER = 2


@pytest.fixture(autouse=True)
def _no_llm():
    """The real assessment and knowledge steps must not reach an LLM, whatever keys are set."""
    unavailable = RuntimeError("no LLM")
    with (
        patch("zebra_tasks.agent.assess_and_record.get_llm", side_effect=unavailable),
        patch("zebra_tasks.knowledge.extract.get_llm", side_effect=unavailable),
    ):
        yield


class _Env:
    """A project, real in-memory stores and a real engine."""

    def __init__(self, main_loop, gate=StubEthicsGateApprove, execute=StubExecuteWorkflow):
        registry = _make_registry(gate, execute)
        registry.register_action("assess_and_record", AssessAndRecordAction)
        self.registry = registry
        self.definition = main_loop
        self.projects = InMemoryProjectStore()
        self.metrics = InMemoryMetricsStore()
        self.engine = WorkflowEngine(
            InMemoryStore(), registry, extras={"__metrics_store__": self.metrics}
        )
        self.project_id = None
        self._count = 0

    async def setup(self):
        self.project_id = (await self.projects.create_project(USER, "Garden")).id
        return self

    async def goal(self, text="Plant beans", link=True, start=True, **properties):
        """Record a project goal and, unless ``link`` is False, run its main loop."""
        self._count += 1
        run_id = f"run-{self._count}"
        await self.projects.record_goal(USER, self.project_id, text, run_id)
        if not link:
            return run_id, None
        process = await self.engine.create_process(
            self.definition,
            properties={
                "goal": text,
                "run_id": run_id,
                "available_workflows": [],
                "__user_id__": USER,
                **properties,
            },
        )
        await self.projects.set_goal_process(USER, run_id, process.id)
        if start:
            await self.engine.start_process(process.id)
        return run_id, process.id

    async def process(self, process_id):
        return await self.engine.store.load_process(process_id)

    async def answer(self, process_id, task_definition_id, output):
        (task,) = await self.engine.get_pending_tasks(process_id)
        assert task.task_definition_id == task_definition_id
        await self.engine.complete_task(task.id, TaskResult.ok(output=output))

    async def history(self, **kwargs):
        return await project_goal_history(
            self.projects, self.metrics, self.engine, USER, self.project_id, **kwargs
        )

    async def row(self):
        (row,) = await self.history()
        return row


@pytest.fixture
def env(definition):  # noqa: F811
    async def make(**kwargs):
        return await _Env(definition, **kwargs).setup()

    return make


def _process(state, **properties):
    return ProcessInstance(id="p", definition_id="d", state=state, properties=properties)


def _run(success, error=None, run_id="r", user_id=None, workflow="Writer"):
    return WorkflowRun(
        id=run_id,
        workflow_name=workflow,
        goal="g",
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
        success=success,
        error=error,
        user_id=user_id,
    )


# ---------------------------------------------------------------------------
# One test per status, through the real main loop (outcome O3)
# ---------------------------------------------------------------------------


async def test_queued(env):
    e = await env()
    _, process_id = await e.goal(start=False)

    row = await e.row()

    assert (row.status, row.error, row.workflow_name) == ("queued", None, None)
    assert row.process_id == process_id
    assert row.goal == "Plant beans"


async def test_running(env):
    """A step of the loop sees its own goal as running."""
    seen = []

    class LookAtHistory(TaskAction):
        async def run(self, task, context):
            seen.extend(await e.history())
            return await StubExecuteWorkflow().run(task, context)

    e = await env(execute=LookAtHistory)
    await e.goal()

    assert [(r.status, r.workflow_name) for r in seen] == [("running", "Test Workflow")]


async def test_waiting_on_the_dilemma_question(env):
    e = await env(gate=StubEthicsGateEscalate)
    _, process_id = await e.goal()

    assert (await e.process(process_id)).state == ProcessState.RUNNING
    assert (await e.row()).status == "waiting"


async def test_waiting_on_a_question_in_the_goal_workflow(env):
    """The human task is in the child process the main loop is suspended on."""
    child = ProcessDefinition(
        id="ask_wf",
        name="Test Workflow",
        first_task_id="ask",
        tasks={"ask": TaskDefinition(id="ask", name="Ask", auto=False)},
    )

    class Library:
        def get_workflow(self, name):
            return child

    e = await env(execute=ExecuteGoalWorkflowAction)
    e.engine.extras["__workflow_library__"] = Library()
    await e.goal()

    assert (await e.row()).status == "waiting"


async def test_succeeded(env):
    e = await env()
    run_id, process_id = await e.goal()

    assert (await e.process(process_id)).state == ProcessState.COMPLETE
    assert (await e.metrics.get_run(run_id)).success is True
    row = await e.row()
    assert (row.status, row.error, row.workflow_name) == ("succeeded", None, "Test Workflow")


async def test_failed(env):
    e = await env(execute=StubExecuteWorkflowFails)
    run_id, process_id = await e.goal()
    assert (await e.row()).status == "waiting"  # "I'm stuck" asks first

    await e.answer(process_id, "stuck_help_request", {"decision": "abandon"})

    assert (await e.process(process_id)).state == ProcessState.FAILED
    assert (await e.metrics.get_run(run_id)).success is False
    row = await e.row()
    assert (row.status, row.error) == ("failed", "boom (abandoned after asking for help)")


async def test_rejected_by_the_input_gate(env):
    e = await env(gate=StubEthicsGateReject)
    run_id, process_id = await e.goal()

    assert (await e.process(process_id)).state == ProcessState.COMPLETE
    assert await e.metrics.get_run(run_id) is None
    row = await e.row()
    assert row.status == "rejected"
    assert row.error == "Rejected by ethics input_gate: Rejected on ethical grounds"


async def test_rejected_by_a_declined_dilemma(env):
    e = await env(gate=StubEthicsGateEscalate)
    _, process_id = await e.goal()

    await e.answer(process_id, "ethics_dilemma_resolution", {"decision": "decline"})

    assert (await e.process(process_id)).state == ProcessState.COMPLETE
    row = await e.row()
    assert row.status == "rejected"
    assert row.error.startswith("Rejected by ethics dilemma_resolution:")


async def test_a_step_failing_after_a_successful_run_stays_succeeded(env):
    """The post-run ethics review fails: the process ends FAILED, the goal did not."""

    class FailingReview(TaskAction):
        async def run(self, task, context):
            return TaskResult.fail("LLM unavailable")

    e = await env()
    e.registry.register_action("llm_call", FailingReview)
    run_id, process_id = await e.goal()

    assert (await e.process(process_id)).state == ProcessState.FAILED
    assert (await e.metrics.get_run(run_id)).success is True
    assert (await e.row()).status == "succeeded"


async def test_cancelled_goal(env):
    e = await env(gate=StubEthicsGateEscalate)
    _, process_id = await e.goal()

    await e.engine.fail_process(process_id, "Cancelled by user")

    row = await e.row()
    assert (row.status, row.error) == ("failed", "Cancelled by user")


# ---------------------------------------------------------------------------
# goal_outcome() edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("process", "run", "waiting", "expected"),
    [
        # A live process wins over a run already recorded.
        (_process(ProcessState.RUNNING), _run(True), False, ("running", None)),
        (_process(ProcessState.RUNNING), _run(False, "x"), True, ("waiting", None)),
        (_process(ProcessState.CREATED), None, True, ("queued", None)),
        (_process(ProcessState.PAUSED), None, False, ("waiting", None)),
        # COMPLETE is not success by itself.
        (_process(ProcessState.COMPLETE), None, False, ("failed", NO_RESULT)),
        (_process(ProcessState.COMPLETE), _run(False, "bad"), False, ("failed", "bad")),
        (_process(ProcessState.COMPLETE), _run(False), False, ("failed", NO_RESULT)),
        (
            _process(ProcessState.COMPLETE, execution_result={"success": True}),
            _run(False, "bad"),
            False,
            ("failed", "bad"),
        ),
        # No run record (the metrics write failed): the loop's result decides.
        (
            _process(ProcessState.COMPLETE, execution_result={"success": True}),
            None,
            False,
            ("succeeded", None),
        ),
        (
            _process(ProcessState.COMPLETE, execution_result={"success": False, "error": "e"}),
            None,
            False,
            ("failed", "e"),
        ),
        (
            _process(ProcessState.COMPLETE, execution_result={"success": "False"}),
            None,
            False,
            ("failed", NO_RESULT),
        ),
        (
            _process(ProcessState.COMPLETE, execution_result="garbage"),
            None,
            False,
            ("failed", NO_RESULT),
        ),
        # FAILED.
        (
            _process(ProcessState.FAILED, __error__="timed out"),
            _run(False, "x"),
            False,
            ("failed", "timed out"),
        ),
        (_process(ProcessState.FAILED), _run(False, "x"), False, ("failed", "x")),
        (_process(ProcessState.FAILED), None, False, ("failed", "The goal failed")),
        (
            _process(ProcessState.FAILED, execution_result={"success": True}),
            None,
            False,
            ("failed", "The goal failed"),
        ),
        (_process(ProcessState.FAILED, __error__="late"), _run(True), False, ("succeeded", None)),
        # A rejection wins over everything once the process has ended.
        (
            _process(ProcessState.COMPLETE, ethics_rejection={"gate": "g", "reasoning": "no"}),
            _run(True),
            False,
            ("rejected", "Rejected by ethics g: no"),
        ),
        (
            _process(ProcessState.FAILED, ethics_rejection="garbled"),
            None,
            False,
            ("rejected", "Rejected by ethics gate: "),
        ),
        # The process is gone.
        (None, _run(True), False, ("succeeded", None)),
        (None, _run(False, "gone wrong"), False, ("failed", "gone wrong")),
        (None, None, False, ("failed", NO_RECORD)),
    ],
)
def test_goal_outcome(process, run, waiting, expected):
    assert goal_outcome(process, run, waiting) == GoalOutcome(*expected)


# ---------------------------------------------------------------------------
# project_goal_history()
# ---------------------------------------------------------------------------


async def test_newest_first_and_limit(env):
    e = await env()
    for text in ("first", "second", "third"):
        await e.goal(text, start=False)

    assert [r.goal for r in await e.history()] == ["third", "second", "first"]
    assert [r.goal for r in await e.history(limit=2)] == ["third", "second"]
    assert await e.history(limit=0) == []
    assert await e.history(limit=-1) == []


async def test_store_calls_are_bounded_by_the_limit(env):
    e = await env()
    for _ in range(5):
        await e.goal(start=False)

    with (
        patch.object(e.engine.store, "load_process", wraps=e.engine.store.load_process) as loads,
        patch.object(e.metrics, "get_run", wraps=e.metrics.get_run) as runs,
        patch.object(
            e.engine.store, "get_processes_by_state", wraps=e.engine.store.get_processes_by_state
        ) as scans,
    ):
        await e.history(limit=2)

    assert (loads.await_count, runs.await_count, scans.await_count) == (2, 2, 0)


async def test_unlinked_goal_is_queued_then_never_started(env, monkeypatch):
    e = await env()
    await e.goal(link=False)

    with patch.object(e.engine.store, "get_processes_by_state") as scans:
        row = await e.row()
    assert (row.status, row.error, row.process_id) == ("queued", None, None)
    scans.assert_not_called()

    monkeypatch.setattr(module, "UNLINKED_GRACE", timedelta(0))
    row = await e.row()
    assert (row.status, row.error) == ("failed", NEVER_LINKED)


async def test_unlinked_goal_with_a_run_takes_the_run(env, monkeypatch):
    monkeypatch.setattr(module, "UNLINKED_GRACE", timedelta(0))
    e = await env()
    run_id, _ = await e.goal(link=False)
    await e.metrics.record_run(_run(True, run_id=run_id, user_id=USER))

    row = await e.row()

    assert (row.status, row.workflow_name) == ("succeeded", "Writer")


async def test_deleted_process_falls_back_to_the_run(env):
    e = await env()
    _, process_id = await e.goal()
    await e.engine.store.delete_process(process_id)

    row = await e.row()

    assert (row.status, row.workflow_name) == ("succeeded", "Test Workflow")


async def test_deleted_process_with_no_run(env):
    e = await env()
    _, process_id = await e.goal(start=False)
    await e.engine.store.delete_process(process_id)

    row = await e.row()

    assert (row.status, row.error, row.process_id) == ("failed", NO_RECORD, process_id)


async def test_missing_and_foreign_projects_raise(env):
    e = await env()
    await e.goal(start=False)

    for user_id, project_id in ((OTHER, e.project_id), (USER, "nope")):
        with pytest.raises(ProjectNotFoundError):
            await project_goal_history(e.projects, e.metrics, e.engine, user_id, project_id)


async def test_each_user_sees_only_their_goals(env):
    e = await env()
    await e.goal("mine", start=False)
    theirs = (await e.projects.create_project(OTHER, "Theirs")).id
    await e.projects.record_goal(OTHER, theirs, "theirs", "run-theirs")

    mine = await e.history()
    other = await project_goal_history(e.projects, e.metrics, e.engine, OTHER, theirs)

    assert [r.goal for r in mine] == ["mine"]
    assert [r.goal for r in other] == ["theirs"]


async def test_another_users_process_and_run_are_not_shown(env):
    e = await env()
    run_id, process_id = await e.goal(start=False)
    process = await e.process(process_id)
    await e.engine.store.save_process(
        process.model_copy(
            update={
                "state": ProcessState.FAILED,
                "properties": {
                    "__user_id__": OTHER,
                    "__error__": "their secret",
                    "workflow_name": "Their workflow",
                },
            }
        )
    )
    await e.metrics.record_run(_run(True, run_id=run_id, user_id=OTHER))

    row = await e.row()

    assert (row.status, row.error, row.workflow_name) == ("failed", NO_RECORD, None)


async def test_process_and_run_with_no_recorded_user_are_shown(env):
    e = await env()
    run_id, process_id = await e.goal(start=False, __user_id__=None)
    process = await e.process(process_id)
    await e.engine.store.save_process(process.model_copy(update={"state": ProcessState.COMPLETE}))
    await e.metrics.record_run(_run(True, run_id=run_id))

    assert (await e.row()).status == "succeeded"


async def test_one_unreadable_goal_does_not_break_the_list(env):
    e = await env()
    await e.goal("good", start=False)
    bad_run, _ = await e.goal("bad", start=False)
    real_get_run = e.metrics.get_run

    async def get_run(run_id, **_who):
        if run_id == bad_run:
            raise ValueError("corrupt row")
        return await real_get_run(run_id, **_who)

    with patch.object(e.metrics, "get_run", get_run):
        rows = await e.history()

    assert [(r.goal, r.status, r.error) for r in rows] == [
        ("bad", "failed", UNREADABLE),
        ("good", "queued", None),
    ]


async def test_a_broken_human_task_search_leaves_the_goal_running(env):
    e = await env(gate=StubEthicsGateEscalate)
    await e.goal()

    with patch.object(module, "find_pending_human_task", side_effect=RuntimeError("down")):
        row = await e.row()

    assert row.status == "running"


async def test_a_step_left_for_manual_review_is_waiting(env):
    """Crash recovery parks an interrupted step for a person; the task itself stays RUNNING."""
    engine, projects = SimpleNamespace(store=InMemoryStore()), InMemoryProjectStore()
    project = await projects.create_project(1, "P")
    await projects.record_goal(1, project.id, "g", "run-review")
    root = _process(ProcessState.RUNNING, __user_id__=1)
    child = root.model_copy(update={"id": "child-review", "parent_process_id": root.id})
    now = root.created_at
    flagged = TaskInstance(
        id="t-review",
        process_id=child.id,
        task_definition_id="t",
        state=TaskState.RUNNING,
        foe_id="f",
        properties={MANUAL_REVIEW_FLAG: True},
        created_at=now,
        updated_at=now,
    )
    for process in (root, child):
        await engine.store.save_process(process)
    await engine.store.save_task(flagged)
    await projects.set_goal_process(1, "run-review", root.id)
    args = (projects, InMemoryMetricsStore(), engine, 1, project.id)

    assert [row.status for row in await project_goal_history(*args)] == ["waiting"]

    await engine.store.save_task(flagged.model_copy(update={"properties": {}}))
    assert [row.status for row in await project_goal_history(*args)] == ["running"]

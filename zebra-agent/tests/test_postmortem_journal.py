"""Postmortem journal triggers (#175): failed runs, timeouts / crashes and low ratings."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from zebra.core.engine import WorkflowEngine
from zebra.core.models import ProcessState
from zebra.definitions.loader import load_definition_from_yaml
from zebra.storage.memory import InMemoryStore
from zebra.tasks.registry import ActionRegistry
from zebra_tasks.agent.postmortem import WritePostmortemAction
from zebra_tasks.llm.base import LLMResponse, TokenUsage

from tests.test_ethics_workflow import (
    StubEthicsGateApprove,
    StubExecuteWorkflowFails,
    _make_registry,
)
from zebra_agent.library import WorkflowLibrary
from zebra_agent.loop import AgentLoop
from zebra_agent.memory import WorkflowMemoryEntry
from zebra_agent.metrics import WorkflowRun
from zebra_agent.postmortem import (
    needs_failure_postmortem,
    postmortem_failed_goal,
    start_postmortem,
    unreflected_trigger,
)
from zebra_agent.storage.memory import InMemoryMemoryStore
from zebra_agent.storage.metrics import InMemoryMetricsStore
from zebra_agent.storage.projects import InMemoryProjectStore

WORKFLOWS = Path(__file__).parent.parent / "workflows"

_POSTMORTEM_JSON = {
    "what_happened": "The run did not finish.",
    "root_cause": "The workflow waited on a slow search API.",
    "lesson": "When a goal needs a web search, cap it to one query.",
    "voice": "I spent the whole budget waiting on search; one query is enough.",
    "confidence": 0.6,
}


@pytest.fixture
def llm():
    """The postmortem's cheap model returns a fixed postmortem."""
    provider = MagicMock()
    provider.model = "test/model"
    provider.complete = AsyncMock(
        return_value=LLMResponse(
            content=json.dumps(_POSTMORTEM_JSON),
            tool_calls=None,
            finish_reason="end_turn",
            model="test/model",
            usage=TokenUsage(input_tokens=80, output_tokens=40),
        )
    )
    with patch("zebra_tasks.agent.postmortem.get_llm", return_value=provider):
        yield provider


@pytest.fixture
def main_loop():
    return load_definition_from_yaml((WORKFLOWS / "agent_main_loop.yaml").read_text())


@pytest.fixture
def library(tmp_path):
    library = WorkflowLibrary(tmp_path / "workflows")
    library.ensure_initialized()
    library.copy_builtin_workflows(WORKFLOWS)
    return library


def _postmortem_engine(memory: InMemoryMemoryStore) -> WorkflowEngine:
    registry = ActionRegistry()
    registry.register_defaults()
    registry.register_action("write_postmortem", WritePostmortemAction)
    return WorkflowEngine(InMemoryStore(), registry, extras={"__memory_store__": memory})


async def _failed_main_loop(engine, main_loop, **props):
    """An Agent Main Loop process that failed part-way (e.g. at the goal timeout)."""
    process = await engine.create_process(
        main_loop,
        properties={"goal": "Research solar panels", "run_id": "run-t", "__user_id__": 3, **props},
    )
    process = process.model_copy(update={"state": ProcessState.FAILED})
    await engine.store.save_process(process)
    return process


class TestMainLoopPostmortem:
    async def test_failed_run_writes_a_postmortem(self, main_loop, llm):
        memory = InMemoryMemoryStore()
        registry = _make_registry(StubEthicsGateApprove, StubExecuteWorkflowFails)
        engine = WorkflowEngine(InMemoryStore(), registry, extras={"__memory_store__": memory})
        process = await engine.create_process(
            main_loop,
            properties={
                "goal": "Write a poem",
                "run_id": "run-1",
                "available_workflows": [],
                "__help_requests__": 2,  # help budget spent: record and fail
            },
        )
        await engine.start_process(process.id)

        process = await engine.store.load_process(process.id)
        assert process.state == ProcessState.FAILED
        assert process.properties["__error__"] == "boom"
        stored = await memory.get_postmortem_by_run_id("run-1")
        assert stored.trigger == "failure"
        assert stored.lesson == _POSTMORTEM_JSON["lesson"]
        assert "Error: boom" in llm.complete.call_args.kwargs["messages"][1].content
        # The loop reflected itself, so no second (timeout) postmortem is needed
        assert not await needs_failure_postmortem(engine, process)

    async def test_successful_run_writes_none(self, main_loop, llm):
        memory = InMemoryMemoryStore()
        engine = WorkflowEngine(
            InMemoryStore(),
            _make_registry(StubEthicsGateApprove),
            extras={"__memory_store__": memory},
        )
        process = await engine.create_process(
            main_loop, properties={"goal": "Analyze data", "run_id": "run-2"}
        )
        await engine.start_process(process.id)

        assert (await engine.store.load_process(process.id)).state == ProcessState.COMPLETE
        assert await memory.get_recent_postmortems() == []
        llm.complete.assert_not_called()


class TestNeedsFailurePostmortem:
    async def test_timed_out_goal_needs_one(self, main_loop):
        engine = _postmortem_engine(InMemoryMemoryStore())
        process = await _failed_main_loop(engine, main_loop, __error__="Goal timed out after 900s")
        assert await needs_failure_postmortem(engine, process)

    async def test_kill_switch_does_not(self, main_loop):
        engine = _postmortem_engine(InMemoryMemoryStore())
        process = await _failed_main_loop(engine, main_loop, __error__="Kill switch activated")
        assert not await needs_failure_postmortem(engine, process)

    async def test_goal_whose_project_is_gone_does_not(self, main_loop):
        """Nothing ran, and its text must not outlive the deleted project (#361)."""
        engine = _postmortem_engine(InMemoryMemoryStore())
        process = await _failed_main_loop(
            engine,
            main_loop,
            __error__="This goal's project no longer exists, so it was not run",
            __failed_task__="load_project_context",
        )
        assert not await needs_failure_postmortem(engine, process)

    async def test_postmortem_process_carries_the_project(self, main_loop, library, llm):
        """Deleting the project finds the Postmortem process by it (#361)."""
        engine = _postmortem_engine(InMemoryMemoryStore())
        failed = await _failed_main_loop(
            engine, main_loop, __error__="Goal timed out after 900s", __project_id__="p-1"
        )
        process_id = await postmortem_failed_goal(engine, library, failed)
        process = await engine.store.load_process(process_id)
        assert process.properties["__project_id__"] == "p-1"

    async def test_completed_goal_does_not(self, main_loop):
        engine = _postmortem_engine(InMemoryMemoryStore())
        process = await _failed_main_loop(engine, main_loop)
        process = process.model_copy(update={"state": ProcessState.COMPLETE})
        assert not await needs_failure_postmortem(engine, process)

    async def test_other_workflows_do_not(self, library):
        """A failed Postmortem (or any non-goal) process never gets a postmortem."""
        engine = _postmortem_engine(InMemoryMemoryStore())
        process = await engine.create_process(
            library.get_workflow("Postmortem"), properties={"goal": "x"}
        )
        process = process.model_copy(update={"state": ProcessState.FAILED})
        assert not await needs_failure_postmortem(engine, process)


class TestTimeoutPostmortem:
    async def test_postmortem_workflow_stores_a_timeout_lesson(self, main_loop, library, llm):
        memory = InMemoryMemoryStore()
        engine = _postmortem_engine(memory)
        process = await _failed_main_loop(
            engine,
            main_loop,
            workflow_name="Web Research",
            __error__="Goal timed out after 900s",
            __task_executions__=[{"task_name": "Search", "state": "running"}],
        )

        pid = await postmortem_failed_goal(engine, library, process)

        assert pid is not None
        assert (await engine.store.load_process(pid)).state == ProcessState.COMPLETE
        stored = await memory.get_postmortem_by_run_id("run-t")
        assert stored.trigger == "timeout"
        assert stored.workflow_name == "Web Research"
        assert stored.user_id == 3  # carried from the goal for the owner's journal
        prompt = llm.complete.call_args.kwargs["messages"][1].content
        assert "timed out or crashed" in prompt
        assert "Goal timed out after 900s" in prompt
        assert "Search [running]" in prompt

    async def test_crashed_goal_records_failure_not_timeout(self, main_loop, library, llm):
        """The prod case (#199): a goal that crashed on a parse error is not a timeout."""
        memory = InMemoryMemoryStore()
        engine = _postmortem_engine(memory)
        error = "Failed to parse LLM response as JSON: Expecting value: line 1 column 1 (char 0)"
        process = await _failed_main_loop(engine, main_loop, __error__=error)

        await postmortem_failed_goal(engine, library, process)

        stored = await memory.get_postmortem_by_run_id("run-t")
        assert stored.trigger == "failure"
        assert error in llm.complete.call_args.kwargs["messages"][1].content

    @pytest.mark.parametrize(
        ("error", "trigger"),
        [
            ("Timed out after 900.0s", "timeout"),
            ("Agent loop timed out", "timeout"),
            ("Goal timed out after 900s", "timeout"),
            ("Failed to parse LLM response as JSON", "failure"),
            ("", "failure"),
        ],
    )
    def test_unreflected_trigger(self, error, trigger):
        assert unreflected_trigger(error) == trigger

    async def test_start_failure_is_swallowed(self, tmp_path):
        engine = _postmortem_engine(InMemoryMemoryStore())
        empty = WorkflowLibrary(tmp_path / "empty")  # no Postmortem workflow
        assert await start_postmortem(engine, empty, trigger="timeout", goal="g") is None


class TestLowRatingPostmortem:
    async def _loop(self, library, memory, metrics) -> AgentLoop:
        return AgentLoop(
            library=library,
            engine=_postmortem_engine(memory),
            metrics=metrics,
            memory=memory,
        )

    async def _run(self, metrics) -> WorkflowRun:
        run = WorkflowRun.create("Creative Writing", "Write a haiku about autumn")
        run.success = True
        run.user_id = 5
        await metrics.record_run(run)
        return run

    async def test_low_rating_writes_a_postmortem(self, library, llm):
        memory, metrics = InMemoryMemoryStore(), InMemoryMetricsStore()
        run = await self._run(metrics)
        loop = await self._loop(library, memory, metrics)

        await loop.record_rating(run.id, 2)
        await asyncio.gather(*loop._background_tasks)

        stored = await memory.get_postmortem_by_run_id(run.id)
        assert stored.trigger == "low_rating"
        assert stored.user_id == 5
        assert "rated the result 2/5" in llm.complete.call_args.kwargs["messages"][1].content

    async def _in_project(self, loop, run) -> str:
        projects = InMemoryProjectStore()
        loop.engine.extras["__project_store__"] = projects
        project = await projects.create_project(run.user_id, "Poems")
        await projects.record_goal(run.user_id, project.id, run.goal, run.id)
        return project.id

    async def test_low_rating_postmortem_carries_the_project(self, library, llm):
        memory, metrics = InMemoryMemoryStore(), InMemoryMetricsStore()
        run = await self._run(metrics)
        loop = await self._loop(library, memory, metrics)
        project_id = await self._in_project(loop, run)

        await loop.record_rating(run.id, 1)
        await asyncio.gather(*loop._background_tasks)

        (process,) = await loop.engine.store.list_processes(include_completed=True)
        assert process.properties["__project_id__"] == project_id

    @pytest.mark.parametrize("case", ["in_project", "lookup_fails", "outside"])
    async def test_feedback_on_a_project_run_stays_out_of_conceptual_memory(self, library, case):
        """#361: the feedback is kept on the run, the shared index is not refreshed."""
        memory, metrics = InMemoryMemoryStore(), InMemoryMetricsStore()
        run = await self._run(metrics)
        loop = await self._loop(library, memory, metrics)
        if case != "outside":
            await self._in_project(loop, run)
        if case == "lookup_fails":
            loop.engine.extras["__project_store__"].project_for_run = AsyncMock(
                side_effect=OSError("down")
            )
        await memory.add_workflow_memory(
            WorkflowMemoryEntry.create(
                workflow_name=run.workflow_name,
                goal=run.goal,
                success=True,
                input_summary="",
                output_summary="",
                effectiveness_notes="",
                tokens_used=1,
                run_id=run.id,
            )
        )
        with patch.object(loop, "_refresh_conceptual_memory", AsyncMock()) as refresh:
            assert await loop.record_feedback(run.id, "Shorter lines") is True
            await asyncio.sleep(0)

        assert refresh.called is (case == "outside")
        entry = await memory.get_workflow_memory_by_run_id(run.id)
        assert entry.user_feedback == "Shorter lines"

    async def test_low_rating_postmortem_needs_the_project_lookup(self, library, llm):
        """Without it the postmortem could not be found when the project is deleted."""
        memory, metrics = InMemoryMemoryStore(), InMemoryMetricsStore()
        run = await self._run(metrics)
        loop = await self._loop(library, memory, metrics)
        await self._in_project(loop, run)
        loop.engine.extras["__project_store__"].project_for_run = AsyncMock(
            side_effect=OSError("down")
        )

        await loop.record_rating(run.id, 1)
        await asyncio.gather(*loop._background_tasks)

        assert await memory.get_recent_postmortems() == []
        assert await loop.engine.store.list_processes(include_completed=True) == []

    async def test_good_rating_writes_none(self, library, llm):
        memory, metrics = InMemoryMemoryStore(), InMemoryMetricsStore()
        run = await self._run(metrics)
        loop = await self._loop(library, memory, metrics)

        await loop.record_rating(run.id, 4)

        assert loop._background_tasks == set()
        assert await memory.get_recent_postmortems() == []

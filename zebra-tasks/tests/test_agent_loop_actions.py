"""Tests for agent loop task actions.

These actions support the workflow-based agent loop:
- ConsultMemoryAction - Consult conceptual memory for workflow shortlist
- RecordMetricsAction - Record workflow run to metrics store
- AssessAndRecordAction - LLM assessment + memory write after a run
- ExecuteGoalWorkflowAction - Execute a goal workflow by name
- MetricsAnalyzerAction - Analyze metrics via MetricsStore interface
- LoadWorkflowDefinitionsAction - Load workflow YAML via WorkflowLibrary
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from zebra.storage.viewer import UNOWNED


@pytest.fixture
def mock_task():
    """Create a mock task instance."""
    task = MagicMock()
    task.id = "task-1"
    task.properties = {}
    return task


@pytest.fixture
def mock_context():
    """Create a mock execution context."""
    context = MagicMock()
    context.store.process_owner = AsyncMock(
        side_effect=lambda process: process.properties.get("__user_id__")
    )
    context.process = MagicMock()
    context.process.id = "process-1"
    context.process.properties = {}
    context.extras = {}  # For engine-level dependency injection (non-serializable objects)
    context.subflow_results = None  # Set only when a suspended task resumes (#146)
    context.get_process_property = MagicMock(
        side_effect=lambda k, d=None: context.process.properties.get(k, d)
    )
    context.set_process_property = MagicMock(
        side_effect=lambda k, v: context.process.properties.__setitem__(k, v)
    )
    context.resolve_template = MagicMock(side_effect=lambda x: x)
    return context


@pytest.fixture
def mock_memory_store():
    """Create a mock memory store (new workflow-focused interface)."""
    store = MagicMock()
    store.add_workflow_memory = AsyncMock()
    store.get_workflow_memories = AsyncMock(return_value=[])
    store.get_recent_workflow_memories = AsyncMock(return_value=[])
    store.get_conceptual_memories = AsyncMock(return_value=[])
    store.get_conceptual_context_for_llm = AsyncMock(return_value="")
    store.search_conceptual_memories = AsyncMock(return_value=[])
    store.search_workflow_memories = AsyncMock(return_value=[])
    store.save_conceptual_memory = AsyncMock()
    return store


@pytest.fixture
def mock_metrics_store():
    """Create a mock metrics store."""
    store = MagicMock()
    store.record_run = AsyncMock()
    store.record_task_executions = AsyncMock()
    return store


# =============================================================================
# ConsultMemoryAction Tests
# =============================================================================


class TestConsultMemoryAction:
    """Tests for ConsultMemoryAction."""

    async def test_no_memory_store_returns_empty_shortlist(self, mock_task, mock_context):
        """Test that no memory store returns empty shortlist gracefully."""
        from zebra_tasks.agent.consult_memory import ConsultMemoryAction

        mock_task.properties = {"goal": "Test goal"}
        action = ConsultMemoryAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["shortlist"] == []
        assert result.output["memory_context"] == ""
        assert result.output["has_memory"] is False

    async def test_with_empty_memory_store(self, mock_task, mock_context, mock_memory_store):
        """Test with memory store that has no entries."""
        from zebra_tasks.agent.consult_memory import ConsultMemoryAction

        mock_context.extras["__memory_store__"] = mock_memory_store
        mock_task.properties = {"goal": "Test goal"}

        action = ConsultMemoryAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["shortlist"] == []
        assert result.output["has_memory"] is False

    async def test_with_conceptual_memory(self, mock_task, mock_context, mock_memory_store):
        """Goal-relevant concepts produce the shortlist and the memory context (#169)."""
        from zebra_agent.memory import ConceptualMemoryEntry

        from zebra_tasks.agent.consult_memory import ConsultMemoryAction

        entry = ConceptualMemoryEntry.create(
            concept="Code analysis and review",
            recommended_workflows=[
                {"name": "analyze_code", "fit_notes": "great", "avg_rating": 4.5, "use_count": 3},
                {"name": "brainstorm", "fit_notes": "ok", "avg_rating": None, "use_count": 1},
            ],
        )
        mock_memory_store.search_conceptual_memories.return_value = [entry]

        mock_context.extras["__memory_store__"] = mock_memory_store
        mock_task.properties = {"goal": "analyze my code"}

        action = ConsultMemoryAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        mock_memory_store.search_conceptual_memories.assert_awaited_once_with(
            "analyze my code", limit=10, viewer=UNOWNED
        )
        assert result.output["shortlist"] == ["analyze_code", "brainstorm"]
        assert result.output["has_memory"] is True
        assert "Code analysis and review" in result.output["memory_context"]
        assert "analyze_code (avg rating: 4.5/5): great" in result.output["memory_context"]

    async def test_similar_past_runs_added(self, mock_task, mock_context, mock_memory_store):
        """Similar past goals are shown, and their successful workflows shortlisted (#169)."""
        from zebra_agent.memory import WorkflowMemoryEntry

        from zebra_tasks.agent.consult_memory import ConsultMemoryAction

        def run(workflow: str, success: bool) -> WorkflowMemoryEntry:
            return WorkflowMemoryEntry(
                id=workflow,
                timestamp=datetime(2026, 10, 1, tzinfo=UTC),
                workflow_name=workflow,
                goal=f"plan a trip ({workflow})",
                success=success,
                input_summary="",
                output_summary="",
                effectiveness_notes="worked well",
                tokens_used=0,
                rating=5 if success else None,
            )

        mock_memory_store.search_workflow_memories.return_value = [
            run("Trip Planner", True),
            run("Broken Planner", False),
        ]
        mock_context.extras["__memory_store__"] = mock_memory_store
        mock_task.properties = {"goal": "plan a weekend in Rome"}

        result = await ConsultMemoryAction().run(mock_task, mock_context)

        mock_memory_store.search_workflow_memories.assert_awaited_once_with(
            "plan a weekend in Rome", limit=5, viewer=UNOWNED
        )
        assert result.output["shortlist"] == ["Trip Planner"]
        context = result.output["memory_context"]
        assert "## Similar Past Goals" in context
        assert "Trip Planner: SUCCESS | rating: 5/5" in context
        assert "Broken Planner: FAILED" in context
        assert result.output["has_memory"] is True

    async def test_custom_output_key(self, mock_task, mock_context, mock_memory_store):
        """Test using a custom output key."""
        from zebra_tasks.agent.consult_memory import ConsultMemoryAction

        mock_context.extras["__memory_store__"] = mock_memory_store
        mock_task.properties = {"goal": "Test goal", "output_key": "my_shortlist"}

        action = ConsultMemoryAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        mock_context.set_process_property.assert_called()
        call_args = mock_context.set_process_property.call_args
        assert call_args[0][0] == "my_shortlist"

    async def test_graceful_degradation_on_error(self, mock_task, mock_context, mock_memory_store):
        """Test graceful degradation when memory store raises an error."""
        from zebra_tasks.agent.consult_memory import ConsultMemoryAction

        mock_memory_store.search_conceptual_memories.side_effect = Exception("Store error")
        mock_context.extras["__memory_store__"] = mock_memory_store
        mock_task.properties = {"goal": "Test goal"}

        action = ConsultMemoryAction()
        result = await action.run(mock_task, mock_context)

        # Should degrade gracefully
        assert result.success is True
        assert result.output["shortlist"] == []
        assert result.output["has_memory"] is False


# =============================================================================
# RecordMetricsAction Tests
# =============================================================================


class TestRecordMetricsAction:
    """Tests for RecordMetricsAction."""

    async def test_no_metrics_store_succeeds_silently(self, mock_task, mock_context):
        """Test that no metrics store still succeeds but marks as not recorded."""
        from zebra_tasks.agent.record_metrics import RecordMetricsAction

        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
        }

        action = RecordMetricsAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["recorded"] is False

    async def test_record_successful_run(self, mock_task, mock_context, mock_metrics_store):
        """Test recording a successful workflow run."""
        from zebra_tasks.agent.record_metrics import RecordMetricsAction

        mock_context.extras["__metrics_store__"] = mock_metrics_store
        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
            "output": {"result": "success"},
            "tokens_used": 100,
        }

        action = RecordMetricsAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["recorded"] is True
        mock_metrics_store.record_run.assert_called_once()

        # Verify the recorded run
        recorded_run = mock_metrics_store.record_run.call_args[0][0]
        assert recorded_run.id == "run-1"
        assert recorded_run.workflow_name == "Test Workflow"
        assert recorded_run.goal == "Test goal"
        assert recorded_run.success is True
        assert recorded_run.tokens_used == 100

    async def test_record_failed_run(self, mock_task, mock_context, mock_metrics_store):
        """Test recording a failed workflow run."""
        from zebra_tasks.agent.record_metrics import RecordMetricsAction

        mock_context.extras["__metrics_store__"] = mock_metrics_store
        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": False,
            "error": "Something went wrong",
        }

        action = RecordMetricsAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["recorded"] is True

        recorded_run = mock_metrics_store.record_run.call_args[0][0]
        assert recorded_run.success is False
        assert recorded_run.error == "Something went wrong"

    async def test_record_with_task_executions(self, mock_task, mock_context, mock_metrics_store):
        """Test recording run with task executions."""
        from zebra_tasks.agent.record_metrics import RecordMetricsAction

        mock_context.extras["__metrics_store__"] = mock_metrics_store
        mock_context.process.properties["__task_executions__"] = [
            {"id": "exec-1", "task_name": "Task 1"},
            {"id": "exec-2", "task_name": "Task 2"},
        ]
        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
        }

        action = RecordMetricsAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        mock_metrics_store.record_task_executions.assert_called_once()

    async def test_record_with_started_at(self, mock_task, mock_context, mock_metrics_store):
        """Test recording run with explicit started_at timestamp."""
        from zebra_tasks.agent.record_metrics import RecordMetricsAction

        mock_context.extras["__metrics_store__"] = mock_metrics_store
        started_at = datetime(2024, 1, 15, 10, 0, 0, tzinfo=UTC)
        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
            "started_at": started_at.isoformat(),
        }

        action = RecordMetricsAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        recorded_run = mock_metrics_store.record_run.call_args[0][0]
        assert recorded_run.started_at == started_at

    async def test_injected_metrics_store(self, mock_task, mock_context, mock_metrics_store):
        """Test using an injected metrics store."""
        from zebra_tasks.agent.record_metrics import RecordMetricsAction

        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
        }

        action = RecordMetricsAction(metrics_store=mock_metrics_store)
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["recorded"] is True
        mock_metrics_store.record_run.assert_called_once()

    async def test_record_error_handling(self, mock_task, mock_context, mock_metrics_store):
        """Test error handling when recording fails."""
        from zebra_tasks.agent.record_metrics import RecordMetricsAction

        mock_metrics_store.record_run.side_effect = Exception("Database error")
        mock_context.extras["__metrics_store__"] = mock_metrics_store
        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
        }

        action = RecordMetricsAction()
        result = await action.run(mock_task, mock_context)

        # Should succeed but mark as not recorded
        assert result.success is True
        assert result.output["recorded"] is False
        assert "Database error" in result.output.get("error", "")

    async def test_serialize_complex_output(self, mock_task, mock_context, mock_metrics_store):
        """Test serialization of complex output types."""
        from zebra_tasks.agent.record_metrics import RecordMetricsAction

        mock_context.extras["__metrics_store__"] = mock_metrics_store
        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
            "output": {"nested": {"value": [1, 2, 3]}, "string": "test"},
        }

        action = RecordMetricsAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        recorded_run = mock_metrics_store.record_run.call_args[0][0]
        assert recorded_run.output == {"nested": {"value": [1, 2, 3]}, "string": "test"}


# =============================================================================
# AssessAndRecordAction Tests
# =============================================================================


class TestAssessAndRecordAction:
    """Tests for AssessAndRecordAction."""

    async def test_no_stores_succeeds_silently(self, mock_task, mock_context):
        """Test that missing stores degrade gracefully."""
        from unittest.mock import patch as mock_patch

        from zebra_tasks.agent.assess_and_record import AssessAndRecordAction

        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
        }

        # Mock LLM provider to avoid real API calls
        mock_provider = MagicMock()
        mock_response = MagicMock()
        mock_response.content = '{"effectiveness_notes": "Worked well"}'
        mock_provider.complete = AsyncMock(return_value=mock_response)

        with mock_patch("zebra_tasks.agent.assess_and_record.get_llm", return_value=mock_provider):
            action = AssessAndRecordAction()
            result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["recorded"] is False  # No metrics store
        assert result.output["assessed"] is True  # LLM ran

    async def test_records_to_metrics_store(self, mock_task, mock_context, mock_metrics_store):
        """Test that metrics are recorded when store is available."""
        from unittest.mock import patch as mock_patch

        from zebra_tasks.agent.assess_and_record import AssessAndRecordAction

        mock_context.extras["__metrics_store__"] = mock_metrics_store
        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
            "tokens_used": 100,
        }

        mock_provider = MagicMock()
        mock_response = MagicMock()
        mock_response.content = '{"effectiveness_notes": "Good result"}'
        mock_provider.complete = AsyncMock(return_value=mock_response)

        with mock_patch("zebra_tasks.agent.assess_and_record.get_llm", return_value=mock_provider):
            action = AssessAndRecordAction()
            result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["recorded"] is True
        mock_metrics_store.record_run.assert_called_once()

        recorded_run = mock_metrics_store.record_run.call_args[0][0]
        assert recorded_run.id == "run-1"
        assert recorded_run.workflow_name == "Test Workflow"
        assert recorded_run.success is True
        assert recorded_run.user_id is None  # no __user_id__ on the process

    async def test_records_run_owner(self, mock_task, mock_context, mock_metrics_store):
        """The run carries __user_id__ so the dream cycle can review per user (F153)."""
        from unittest.mock import patch as mock_patch

        from zebra_tasks.agent.assess_and_record import AssessAndRecordAction

        mock_context.extras["__metrics_store__"] = mock_metrics_store
        mock_context.process.properties["__user_id__"] = 7
        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
        }
        mock_provider = MagicMock()
        mock_provider.complete = AsyncMock(return_value=MagicMock(content="{}"))

        with mock_patch("zebra_tasks.agent.assess_and_record.get_llm", return_value=mock_provider):
            await AssessAndRecordAction().run(mock_task, mock_context)

        assert mock_metrics_store.record_run.call_args[0][0].user_id == 7

    async def test_records_long_output_untruncated(
        self, mock_task, mock_context, mock_metrics_store
    ):
        """Long markdown output is recorded whole (it is the user-facing Final Output)."""
        from unittest.mock import patch as mock_patch

        from zebra_tasks.agent.assess_and_record import AssessAndRecordAction

        long_output = "# Report\n\n" + ("Some findings with a [link](https://x.y/). " * 200)
        assert len(long_output) > 2000
        mock_context.extras["__metrics_store__"] = mock_metrics_store
        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
            "output": long_output,
        }

        mock_provider = MagicMock()
        mock_response = MagicMock()
        mock_response.content = '{"effectiveness_notes": "Good result"}'
        mock_provider.complete = AsyncMock(return_value=mock_response)

        with mock_patch("zebra_tasks.agent.assess_and_record.get_llm", return_value=mock_provider):
            await AssessAndRecordAction().run(mock_task, mock_context)

        recorded_run = mock_metrics_store.record_run.call_args[0][0]
        assert recorded_run.output == long_output

    async def test_writes_to_memory_store(self, mock_task, mock_context, mock_memory_store):
        """Test that a WorkflowMemoryEntry is written when store is available."""
        from unittest.mock import patch as mock_patch

        from zebra_tasks.agent.assess_and_record import AssessAndRecordAction

        mock_context.extras["__memory_store__"] = mock_memory_store
        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
        }

        mock_provider = MagicMock()
        mock_response = MagicMock()
        mock_response.content = '{"effectiveness_notes": "Worked well"}'
        mock_provider.complete = AsyncMock(return_value=mock_response)

        with mock_patch("zebra_tasks.agent.assess_and_record.get_llm", return_value=mock_provider):
            action = AssessAndRecordAction()
            result = await action.run(mock_task, mock_context)

        assert result.success is True
        mock_memory_store.add_workflow_memory.assert_called_once()

        entry = mock_memory_store.add_workflow_memory.call_args[0][0]
        assert entry.workflow_name == "Test Workflow"
        assert entry.goal == "Test goal"
        assert entry.success is True
        assert entry.effectiveness_notes == "Worked well"

    async def test_llm_assessment_failure_degrades_gracefully(self, mock_task, mock_context):
        """Test that LLM failure still records metrics and writes partial memory."""
        from unittest.mock import patch as mock_patch

        from zebra_tasks.agent.assess_and_record import AssessAndRecordAction

        mock_task.properties = {
            "run_id": "run-1",
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "success": True,
        }

        with mock_patch(
            "zebra_tasks.agent.assess_and_record.get_llm",
            side_effect=Exception("No provider"),
        ):
            action = AssessAndRecordAction()
            result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["assessed"] is False
        assert "effectiveness_notes" in result.output


# =============================================================================
# ExecuteGoalWorkflowAction Tests
# =============================================================================


class TestExecuteGoalWorkflowAction:
    """Tests for ExecuteGoalWorkflowAction."""

    @pytest.fixture
    def mock_workflow_library(self):
        """Create a mock workflow library."""
        library = MagicMock()
        library.get_workflow = MagicMock()
        return library

    @pytest.fixture
    def mock_definition(self):
        """Create a mock process definition."""
        definition = MagicMock()
        definition.tasks = {"task1": MagicMock(name="Task 1")}
        return definition

    @pytest.fixture
    def mock_engine(self):
        """Create a mock workflow engine."""
        engine = MagicMock()
        engine.create_process = AsyncMock()
        engine.start_process = AsyncMock()
        engine.start_process_with_timeout = AsyncMock()
        return engine

    @pytest.fixture
    def mock_store(self):
        """Create a mock state store."""
        store = MagicMock()
        store.load_process = AsyncMock()
        store.save_process = AsyncMock()
        store.save_task = AsyncMock()  # F129: child id is recorded on the task
        store.load_definition = AsyncMock()
        return store

    @staticmethod
    async def _run_and_resume(task, context, definition):
        """Run the action, check it suspends on the child, then resume it (#185)."""
        from zebra_tasks.agent.execute_workflow import ExecuteGoalWorkflowAction

        action = ExecuteGoalWorkflowAction()
        suspended = await action.run(task, context)
        assert suspended.suspend_children == ["sub-process-1"]

        context.store.load_definition.return_value = definition
        context.subflow_results = [{"process_id": "sub-process-1"}]
        return await action.run(task, context)

    async def test_no_workflow_name(self, mock_task, mock_context):
        """Test error when no workflow_name provided."""
        from zebra_tasks.agent.execute_workflow import ExecuteGoalWorkflowAction

        mock_task.properties = {"goal": "Test goal"}

        action = ExecuteGoalWorkflowAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is False
        assert "No workflow_name provided" in result.error

    async def test_no_goal(self, mock_task, mock_context):
        """Test error when no goal provided."""
        from zebra_tasks.agent.execute_workflow import ExecuteGoalWorkflowAction

        mock_task.properties = {"workflow_name": "Test Workflow"}

        action = ExecuteGoalWorkflowAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is False
        assert "No goal provided" in result.error

    async def test_no_workflow_library(self, mock_task, mock_context):
        """Test error when no workflow library available."""
        from zebra_tasks.agent.execute_workflow import ExecuteGoalWorkflowAction

        mock_task.properties = {
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
        }

        action = ExecuteGoalWorkflowAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is False
        assert "No workflow library available" in result.error

    async def test_workflow_not_found(self, mock_task, mock_context, mock_workflow_library):
        """Test error when workflow not found."""
        from zebra_tasks.agent.execute_workflow import ExecuteGoalWorkflowAction

        mock_workflow_library.get_workflow.side_effect = ValueError("Workflow not found: Unknown")
        mock_context.extras["__workflow_library__"] = mock_workflow_library
        mock_task.properties = {
            "workflow_name": "Unknown",
            "goal": "Test goal",
        }

        action = ExecuteGoalWorkflowAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is False
        assert "Failed to load workflow" in result.error

    async def test_successful_execution(
        self,
        mock_task,
        mock_context,
        mock_workflow_library,
        mock_definition,
        mock_engine,
        mock_store,
    ):
        """Test successful workflow execution."""
        from zebra.core.models import ProcessState

        # Setup mocks
        mock_workflow_library.get_workflow.return_value = mock_definition
        mock_context.extras["__workflow_library__"] = mock_workflow_library
        mock_context.engine = mock_engine
        mock_context.store = mock_store

        # Create mock sub-process
        mock_sub_process = MagicMock()
        mock_sub_process.id = "sub-process-1"
        mock_sub_process.state = ProcessState.COMPLETE
        mock_sub_process.properties = {"answer": "The answer is 42", "__total_tokens__": 50}
        mock_engine.create_process.return_value = mock_sub_process
        mock_store.load_process.return_value = mock_sub_process

        mock_task.properties = {
            "workflow_name": "Test Workflow",
            "goal": "What is the answer?",
            "timeout": 5,
        }

        result = await self._run_and_resume(mock_task, mock_context, mock_definition)

        assert result.success is True
        assert result.output["success"] is True
        assert result.output["output"] == "The answer is 42"
        assert result.output["tokens_used"] == 50

    async def test_failed_execution(
        self,
        mock_task,
        mock_context,
        mock_workflow_library,
        mock_definition,
        mock_engine,
        mock_store,
    ):
        """Test failed workflow execution."""
        from zebra.core.models import ProcessState

        # Setup mocks
        mock_workflow_library.get_workflow.return_value = mock_definition
        mock_context.extras["__workflow_library__"] = mock_workflow_library
        mock_context.engine = mock_engine
        mock_context.store = mock_store

        # Create mock sub-process that fails
        mock_sub_process = MagicMock()
        mock_sub_process.id = "sub-process-1"
        mock_sub_process.state = ProcessState.FAILED
        mock_sub_process.properties = {"__error__": "Task failed", "__total_tokens__": 25}
        mock_engine.create_process.return_value = mock_sub_process
        mock_store.load_process.return_value = mock_sub_process

        mock_task.properties = {
            "workflow_name": "Test Workflow",
            "goal": "What is the answer?",
            "timeout": 5,
        }

        result = await self._run_and_resume(mock_task, mock_context, mock_definition)

        assert result.success is False
        assert "Task failed" in result.error

    async def test_custom_output_key(
        self,
        mock_task,
        mock_context,
        mock_workflow_library,
        mock_definition,
        mock_engine,
        mock_store,
    ):
        """Test using a custom output key."""
        from zebra.core.models import ProcessState

        # Setup mocks
        mock_workflow_library.get_workflow.return_value = mock_definition
        mock_context.extras["__workflow_library__"] = mock_workflow_library
        mock_context.engine = mock_engine
        mock_context.store = mock_store

        mock_sub_process = MagicMock()
        mock_sub_process.id = "sub-process-1"
        mock_sub_process.state = ProcessState.COMPLETE
        mock_sub_process.properties = {"result": "done"}
        mock_engine.create_process.return_value = mock_sub_process
        mock_store.load_process.return_value = mock_sub_process

        mock_task.properties = {
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "timeout": 5,
            "output_key": "custom_result",
        }

        result = await self._run_and_resume(mock_task, mock_context, mock_definition)

        assert result.success is True
        # Verify custom key was set
        mock_context.set_process_property.assert_called()
        call_args = mock_context.set_process_property.call_args
        assert call_args[0][0] == "custom_result"

    async def test_inherits_llm_settings(
        self,
        mock_task,
        mock_context,
        mock_workflow_library,
        mock_definition,
        mock_engine,
        mock_store,
    ):
        """Test that LLM settings are inherited from parent process."""
        from zebra.core.models import ProcessState

        from zebra_tasks.agent.execute_workflow import ExecuteGoalWorkflowAction

        # Setup mocks with LLM settings
        mock_workflow_library.get_workflow.return_value = mock_definition
        mock_context.extras["__workflow_library__"] = mock_workflow_library
        mock_context.process.properties["__llm_model__"] = "test/model"
        mock_context.engine = mock_engine
        mock_context.store = mock_store

        mock_sub_process = MagicMock()
        mock_sub_process.id = "sub-process-1"
        mock_sub_process.state = ProcessState.COMPLETE
        mock_sub_process.properties = {"result": "done"}
        mock_engine.create_process.return_value = mock_sub_process
        mock_store.load_process.return_value = mock_sub_process

        mock_task.properties = {
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "timeout": 5,
        }

        action = ExecuteGoalWorkflowAction()
        await action.run(mock_task, mock_context)

        # Check that create_process was called with LLM settings
        create_call = mock_engine.create_process.call_args
        props = create_call[1]["properties"]
        assert props["__llm_model__"] == "test/model"

    async def test_inherits_submitting_user(
        self,
        mock_task,
        mock_context,
        mock_workflow_library,
        mock_definition,
        mock_engine,
        mock_store,
    ):
        """#151: the goal workflow runs as the user who submitted the goal."""
        from zebra.core.models import ProcessState

        from zebra_tasks.agent.execute_workflow import ExecuteGoalWorkflowAction

        mock_workflow_library.get_workflow.return_value = mock_definition
        mock_context.extras["__workflow_library__"] = mock_workflow_library
        mock_context.process.properties["__user_id__"] = 7
        mock_context.process.properties["__user_display_name__"] = "Ben"
        mock_context.process.properties["__user_identity_id__"] = "id-1"
        mock_context.engine = mock_engine
        mock_context.store = mock_store

        mock_sub_process = MagicMock()
        mock_sub_process.id = "sub-process-1"
        mock_sub_process.state = ProcessState.COMPLETE
        mock_sub_process.properties = {"result": "done"}
        mock_engine.create_process.return_value = mock_sub_process
        mock_store.load_process.return_value = mock_sub_process

        mock_task.properties = {"workflow_name": "Test Workflow", "goal": "Test goal", "timeout": 5}

        await ExecuteGoalWorkflowAction().run(mock_task, mock_context)

        props = mock_engine.create_process.call_args[1]["properties"]
        assert props["__user_id__"] == 7
        assert props["__user_display_name__"] == "Ben"
        assert props["__user_identity_id__"] == "id-1"

    async def test_injected_workflow_library(
        self,
        mock_task,
        mock_context,
        mock_workflow_library,
        mock_definition,
        mock_engine,
        mock_store,
    ):
        """Test using an injected workflow library."""
        from zebra.core.models import ProcessState

        from zebra_tasks.agent.execute_workflow import ExecuteGoalWorkflowAction

        # Setup mocks
        mock_workflow_library.get_workflow.return_value = mock_definition
        mock_context.engine = mock_engine
        mock_context.store = mock_store

        mock_sub_process = MagicMock()
        mock_sub_process.id = "sub-process-1"
        mock_sub_process.state = ProcessState.COMPLETE
        mock_sub_process.properties = {"result": "done"}
        mock_engine.create_process.return_value = mock_sub_process
        mock_store.load_process.return_value = mock_sub_process

        mock_task.properties = {
            "workflow_name": "Test Workflow",
            "goal": "Test goal",
            "timeout": 5,
        }

        # Inject via constructor
        action = ExecuteGoalWorkflowAction(workflow_library=mock_workflow_library)
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        mock_workflow_library.get_workflow.assert_called_once_with("Test Workflow")

    async def test_extract_output_keys(self):
        """Test output extraction from process properties."""
        from zebra_tasks.agent.execute_workflow import ExecuteGoalWorkflowAction

        action = ExecuteGoalWorkflowAction()

        # Test standard keys
        assert action._extract_output({"answer": "test"}) == "test"
        assert action._extract_output({"summary": "test"}) == "test"
        assert action._extract_output({"result": "test"}) == "test"
        assert action._extract_output({"output": "test"}) == "test"

        # Test fallback to non-internal properties
        result = action._extract_output(
            {"custom": "value", "__internal__": "hidden", "other": "data"}
        )
        assert result == {"custom": "value", "other": "data"}


# =============================================================================
# MetricsAnalyzerAction Tests
# =============================================================================


def _make_workflow_run(
    workflow_name="Test Workflow",
    goal="Test goal",
    success=True,
    user_rating=None,
    tokens_used=100,
    error=None,
    days_ago=0,
):
    """Helper to create a mock WorkflowRun-like object."""
    run = MagicMock()
    run.id = f"run-{id(run)}"
    run.workflow_name = workflow_name
    run.goal = goal
    run.success = success
    run.user_rating = user_rating
    run.tokens_used = tokens_used
    run.error = error
    run.started_at = datetime.now(UTC) - timedelta(days=days_ago)
    run.completed_at = datetime.now(UTC) - timedelta(days=days_ago)
    return run


def _make_workflow_stats(workflow_name="Test Workflow", total_runs=5, successful_runs=4):
    """Helper to create a mock WorkflowStats-like object."""
    stats = MagicMock()
    stats.workflow_name = workflow_name
    stats.total_runs = total_runs
    stats.successful_runs = successful_runs
    stats.success_rate = successful_runs / total_runs if total_runs > 0 else 0
    stats.avg_rating = None
    stats.last_used = datetime.now(UTC)
    return stats


class TestMetricsAnalyzerAction:
    """Tests for MetricsAnalyzerAction (uses MetricsStore interface, not SQLite)."""

    @pytest.fixture
    def mock_metrics_store_for_analyzer(self):
        """Create a mock metrics store with get_runs_since and get_all_stats."""
        store = MagicMock()
        store.get_runs_since = AsyncMock(return_value=[])
        store.get_all_stats = AsyncMock(return_value=[])
        store.record_run = AsyncMock()
        return store

    async def test_no_metrics_store_fails(self, mock_task, mock_context):
        """Test that missing metrics store returns a failure."""
        from zebra_tasks.agent.analyzer import MetricsAnalyzerAction

        mock_task.properties = {"days_to_analyze": 7}

        action = MetricsAnalyzerAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is False
        assert "No metrics store available" in result.error

    async def test_empty_metrics(self, mock_task, mock_context, mock_metrics_store_for_analyzer):
        """Test analysis with no runs produces valid empty output."""
        from zebra_tasks.agent.analyzer import MetricsAnalyzerAction

        mock_context.extras["__metrics_store__"] = mock_metrics_store_for_analyzer
        mock_task.properties = {"days_to_analyze": 7, "output_key": "metrics_analysis"}

        action = MetricsAnalyzerAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        output = result.output
        assert output["analysis_period_days"] == 7
        assert output["total_runs_analyzed"] == 0
        assert output["unique_workflows"] == 0
        assert output["workflow_stats"] == []
        assert output["low_performers"] == []
        assert output["high_performers"] == []
        assert output["failure_patterns"] == []
        assert len(output["recommendations"]) > 0  # At least the "all performing well" message

    async def test_with_runs(self, mock_task, mock_context, mock_metrics_store_for_analyzer):
        """Test analysis with actual run data."""
        from zebra_tasks.agent.analyzer import MetricsAnalyzerAction

        runs = [
            _make_workflow_run("Answer Question", "What is 2+2?", True, 5, 50, days_ago=1),
            _make_workflow_run("Answer Question", "What is 3+3?", True, 4, 60, days_ago=2),
            _make_workflow_run("Answer Question", "What is pi?", False, None, 80, "Timed out", 3),
            _make_workflow_run("Brainstorm Ideas", "Ideas for app", True, None, 200, days_ago=1),
        ]
        stats = [
            _make_workflow_stats("Answer Question", 3, 2),
            _make_workflow_stats("Brainstorm Ideas", 1, 1),
        ]

        mock_metrics_store_for_analyzer.get_runs_since.return_value = runs
        mock_metrics_store_for_analyzer.get_all_stats.return_value = stats

        mock_context.extras["__metrics_store__"] = mock_metrics_store_for_analyzer
        mock_task.properties = {"days_to_analyze": 7, "min_runs_for_analysis": 2}

        action = MetricsAnalyzerAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        output = result.output
        assert output["total_runs_analyzed"] == 4
        assert output["unique_workflows"] == 2
        assert len(output["workflow_stats"]) == 2
        assert output["unrated_runs_count"] == 2  # two runs without ratings
        assert len(output["failure_patterns"]) == 1  # Answer Question has failures

    async def test_identifies_low_performers(
        self, mock_task, mock_context, mock_metrics_store_for_analyzer
    ):
        """Test that low-performing workflows are identified."""
        from zebra_tasks.agent.analyzer import MetricsAnalyzerAction

        # Create a workflow with < 70% success rate
        runs = [
            _make_workflow_run("Bad Workflow", "goal 1", False, None, 100, "Error", 1),
            _make_workflow_run("Bad Workflow", "goal 2", False, None, 100, "Error", 2),
            _make_workflow_run("Bad Workflow", "goal 3", True, None, 100, days_ago=3),
        ]
        stats = [_make_workflow_stats("Bad Workflow", 3, 1)]

        mock_metrics_store_for_analyzer.get_runs_since.return_value = runs
        mock_metrics_store_for_analyzer.get_all_stats.return_value = stats

        mock_context.extras["__metrics_store__"] = mock_metrics_store_for_analyzer
        mock_task.properties = {"days_to_analyze": 7, "min_runs_for_analysis": 3}

        action = MetricsAnalyzerAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert len(result.output["low_performers"]) == 1
        assert result.output["low_performers"][0]["workflow_name"] == "Bad Workflow"

    async def test_custom_output_key(
        self, mock_task, mock_context, mock_metrics_store_for_analyzer
    ):
        """Test using a custom output key."""
        from zebra_tasks.agent.analyzer import MetricsAnalyzerAction

        mock_context.extras["__metrics_store__"] = mock_metrics_store_for_analyzer
        mock_task.properties = {"output_key": "my_analysis"}

        action = MetricsAnalyzerAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        mock_context.set_process_property.assert_called()
        call_args = mock_context.set_process_property.call_args
        assert call_args[0][0] == "my_analysis"


# =============================================================================
# LoadWorkflowDefinitionsAction Tests
# =============================================================================


class TestLoadWorkflowDefinitionsAction:
    """Tests for LoadWorkflowDefinitionsAction."""

    @pytest.fixture
    def mock_workflow_library(self):
        """Create a mock workflow library."""
        library = MagicMock()
        library.list_workflows = AsyncMock(return_value=[])
        library.get_workflow_yaml = MagicMock(return_value="name: Test\ntasks: {}")
        return library

    async def test_no_library_fails(self, mock_task, mock_context):
        """Test that missing library returns a failure."""
        from zebra_tasks.agent.load_definitions import LoadWorkflowDefinitionsAction

        mock_task.properties = {}

        action = LoadWorkflowDefinitionsAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is False
        assert "No workflow library available" in result.error

    async def test_empty_library(self, mock_task, mock_context, mock_workflow_library):
        """Test with an empty workflow library."""
        from zebra_tasks.agent.load_definitions import LoadWorkflowDefinitionsAction

        mock_context.extras["__workflow_library__"] = mock_workflow_library
        mock_task.properties = {}

        action = LoadWorkflowDefinitionsAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output == {}

    async def test_loads_non_system_workflows(self, mock_task, mock_context, mock_workflow_library):
        """Test that system workflows are excluded by default."""
        from zebra_tasks.agent.load_definitions import LoadWorkflowDefinitionsAction

        # Create mock workflow infos
        wf1 = MagicMock()
        wf1.name = "Answer Question"
        wf2 = MagicMock()
        wf2.name = "Agent Main Loop"
        wf3 = MagicMock()
        wf3.name = "Dream Cycle"
        wf4 = MagicMock()
        wf4.name = "Brainstorm Ideas"

        mock_workflow_library.list_workflows.return_value = [wf1, wf2, wf3, wf4]
        mock_workflow_library.get_workflow_yaml.return_value = "name: Test\ntasks: {}"

        mock_context.extras["__workflow_library__"] = mock_workflow_library
        mock_task.properties = {"exclude_system": True}

        action = LoadWorkflowDefinitionsAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        # Should only have Answer Question and Brainstorm Ideas
        assert "Answer Question" in result.output
        assert "Brainstorm Ideas" in result.output
        assert "Agent Main Loop" not in result.output
        assert "Dream Cycle" not in result.output

    async def test_system_tagged_workflows_are_excluded(
        self, mock_task, mock_context, mock_workflow_library
    ):
        """Any workflow tagged system is internal, not just the core four (#251)."""
        from zebra_tasks.agent.load_definitions import LoadWorkflowDefinitionsAction

        tagged = MagicMock()
        tagged.name = "Improve Zebra"
        tagged.tags = ["system", "code"]
        plain = MagicMock()
        plain.name = "Answer Question"
        plain.tags = ["qa"]
        mock_workflow_library.list_workflows.return_value = [tagged, plain]
        mock_context.extras["__workflow_library__"] = mock_workflow_library
        mock_task.properties = {}

        result = await LoadWorkflowDefinitionsAction().run(mock_task, mock_context)

        assert list(result.output) == ["Answer Question"]

    async def test_include_system_workflows(self, mock_task, mock_context, mock_workflow_library):
        """Test that system workflows can be included."""
        from zebra_tasks.agent.load_definitions import LoadWorkflowDefinitionsAction

        wf1 = MagicMock()
        wf1.name = "Answer Question"
        wf2 = MagicMock()
        wf2.name = "Agent Main Loop"

        mock_workflow_library.list_workflows.return_value = [wf1, wf2]
        mock_workflow_library.get_workflow_yaml.return_value = "name: Test\ntasks: {}"

        mock_context.extras["__workflow_library__"] = mock_workflow_library
        mock_task.properties = {"exclude_system": False}

        action = LoadWorkflowDefinitionsAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert "Answer Question" in result.output
        assert "Agent Main Loop" in result.output

    async def test_custom_output_key(self, mock_task, mock_context, mock_workflow_library):
        """Test using a custom output key."""
        from zebra_tasks.agent.load_definitions import LoadWorkflowDefinitionsAction

        mock_context.extras["__workflow_library__"] = mock_workflow_library
        mock_task.properties = {"output_key": "my_definitions"}

        action = LoadWorkflowDefinitionsAction()
        result = await action.run(mock_task, mock_context)

        assert result.success is True
        mock_context.set_process_property.assert_called()
        call_args = mock_context.set_process_property.call_args
        assert call_args[0][0] == "my_definitions"


# =============================================================================
# UpdateConceptualMemoryAction — user_feedback in LLM prompt
# =============================================================================


class TestUpdateConceptualMemoryActionUserFeedback:
    """Verify that user_feedback from wf_memories appears in the LLM prompt."""

    async def test_user_feedback_included_in_prompt(
        self, mock_task, mock_context, mock_memory_store
    ):
        """When wf_memories contain user_feedback, it must appear in the LLM prompt."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from zebra_tasks.agent.update_conceptual_memory import UpdateConceptualMemoryAction
        from zebra_tasks.llm.base import LLMResponse

        # Two workflow memories, one with feedback
        mem1 = MagicMock()
        mem1.rating = 4
        mem1.user_feedback = "Great workflow, very accurate"

        mem2 = MagicMock()
        mem2.rating = None
        mem2.user_feedback = ""

        mock_memory_store.get_workflow_memories = AsyncMock(return_value=[mem1, mem2])

        captured_prompt = {}

        async def fake_complete(messages, **kwargs):
            captured_prompt["messages"] = messages
            return LLMResponse(
                content='{"concept":"test concept","recommended_workflows":[],"anti_patterns":""}',
                model="test",
                usage={},
            )

        mock_provider = MagicMock()
        mock_provider.complete = fake_complete

        mock_context.extras["__memory_store__"] = mock_memory_store
        mock_task.properties = {
            "workflow_name": "TestWorkflow",
            "goal": "Write a report",
            "success": True,
            "effectiveness_notes": "Good",
        }

        action = UpdateConceptualMemoryAction()
        patch_target = "zebra_tasks.agent.update_conceptual_memory.get_llm"
        with patch(patch_target, return_value=mock_provider):
            result = await action.run(mock_task, mock_context)

        assert result.success is True
        user_msg = next(m for m in captured_prompt["messages"] if m.role == "user")
        assert "Great workflow, very accurate" in user_msg.content
        assert "User feedback on recent runs" in user_msg.content

    async def test_no_user_feedback_omits_section(self, mock_task, mock_context, mock_memory_store):
        """When no wf_memories have user_feedback, the feedback section is absent."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from zebra_tasks.agent.update_conceptual_memory import UpdateConceptualMemoryAction
        from zebra_tasks.llm.base import LLMResponse

        mem = MagicMock()
        mem.rating = None
        mem.user_feedback = ""

        mock_memory_store.get_workflow_memories = AsyncMock(return_value=[mem])

        captured_prompt = {}

        async def fake_complete(messages, **kwargs):
            captured_prompt["messages"] = messages
            return LLMResponse(
                content='{"concept":"test","recommended_workflows":[],"anti_patterns":""}',
                model="test",
                usage={},
            )

        mock_provider = MagicMock()
        mock_provider.complete = fake_complete

        mock_context.extras["__memory_store__"] = mock_memory_store
        mock_task.properties = {
            "workflow_name": "TestWorkflow",
            "goal": "Write a report",
            "success": True,
        }

        action = UpdateConceptualMemoryAction()
        patch_target = "zebra_tasks.agent.update_conceptual_memory.get_llm"
        with patch(patch_target, return_value=mock_provider):
            result = await action.run(mock_task, mock_context)

        assert result.success is True
        user_msg = next(m for m in captured_prompt["messages"] if m.role == "user")
        assert "User feedback" not in user_msg.content


# =============================================================================
# CompactMemoryAction Tests
# =============================================================================


class TestCompactMemoryAction:
    """Tests for CompactMemoryAction."""

    def _make_memory_store(self, batch=None):
        from unittest.mock import AsyncMock, MagicMock

        from zebra_agent.storage.interfaces import CompactionBatch

        store = MagicMock()
        store.get_entries_for_compaction = AsyncMock(return_value=batch or CompactionBatch())
        store.update_workflow_memory_tier = AsyncMock()
        store.update_conceptual_memory_tier = AsyncMock()
        return store

    async def test_no_memory_store_skips_gracefully(self, mock_task, mock_context):
        """Returns success with zeros when no memory store is present."""
        from zebra_tasks.agent.compact_memory import CompactMemoryAction

        action = CompactMemoryAction()
        result = await action.run(mock_task, mock_context)
        assert result.success is True
        assert result.output["warm_workflow"] == 0

    async def test_empty_batch_skips(self, mock_task, mock_context):
        """Nothing to compact → success with zeros."""
        from zebra_tasks.agent.compact_memory import CompactMemoryAction

        store = self._make_memory_store()
        mock_context.extras["__memory_store__"] = store
        action = CompactMemoryAction()
        result = await action.run(mock_task, mock_context)
        assert result.success is True
        assert result.output["warm_workflow"] == 0

    async def test_warm_workflow_entry_compressed(self, mock_task, mock_context):
        """Warm workflow entries are LLM-compressed and tier updated."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from zebra_agent.memory import WorkflowMemoryEntry
        from zebra_agent.storage.interfaces import CompactionBatch

        from zebra_tasks.agent.compact_memory import CompactMemoryAction
        from zebra_tasks.llm.base import LLMResponse

        entry = WorkflowMemoryEntry.create(
            workflow_name="W",
            goal="g",
            success=True,
            input_summary="i",
            output_summary="long output",
            effectiveness_notes="notes",
            tokens_used=0,
        )
        batch = CompactionBatch(warm_workflow=[entry])
        store = self._make_memory_store(batch)
        mock_context.extras["__memory_store__"] = store

        mock_provider = MagicMock()
        mock_provider.complete = AsyncMock(
            return_value=LLMResponse(
                content='{"digest": "compressed"}',
                model="t",
                usage={},
                tool_calls=None,
                finish_reason="end_turn",
            )
        )

        action = CompactMemoryAction()
        patch_target = "zebra_tasks.agent.compact_memory.get_llm"
        with patch(patch_target, return_value=mock_provider):
            result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["warm_workflow"] == 1
        store.update_workflow_memory_tier.assert_called_once_with(
            entry.id, tier="warm", output_summary="compressed", effectiveness_notes=""
        )

    async def test_cold_workflow_entry_stripped(self, mock_task, mock_context):
        """Cold workflow entries are stripped without LLM call."""
        from unittest.mock import patch

        from zebra_agent.memory import WorkflowMemoryEntry
        from zebra_agent.storage.interfaces import CompactionBatch

        from zebra_tasks.agent.compact_memory import CompactMemoryAction

        entry = WorkflowMemoryEntry.create(
            workflow_name="W",
            goal="g",
            success=True,
            input_summary="i",
            output_summary="o",
            effectiveness_notes="",
            tokens_used=0,
        )
        batch = CompactionBatch(cold_workflow=[entry])
        store = self._make_memory_store(batch)
        mock_context.extras["__memory_store__"] = store

        action = CompactMemoryAction()
        patch_target = "zebra_tasks.agent.compact_memory.get_llm"
        with patch(patch_target, return_value=None):
            result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["cold_workflow"] == 1
        store.update_workflow_memory_tier.assert_called_once_with(
            entry.id, tier="cold", output_summary="", effectiveness_notes=""
        )

    async def test_warm_conceptual_trimmed_and_compressed(self, mock_task, mock_context):
        """Warm conceptual entries: top-3 trim + anti_patterns compressed."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from zebra_agent.memory import ConceptualMemoryEntry
        from zebra_agent.storage.interfaces import CompactionBatch

        from zebra_tasks.agent.compact_memory import CompactMemoryAction
        from zebra_tasks.llm.base import LLMResponse

        entry = ConceptualMemoryEntry.create(
            concept="c",
            recommended_workflows=[
                {"name": "a", "use_count": 5},
                {"name": "b", "use_count": 3},
                {"name": "c", "use_count": 2},
                {"name": "d", "use_count": 1},
            ],
            anti_patterns="long anti patterns text",
        )
        batch = CompactionBatch(warm_conceptual=[entry])
        store = self._make_memory_store(batch)
        mock_context.extras["__memory_store__"] = store

        mock_provider = MagicMock()
        mock_provider.complete = AsyncMock(
            return_value=LLMResponse(
                content='{"compressed": "short"}',
                model="t",
                usage={},
                tool_calls=None,
                finish_reason="end_turn",
            )
        )

        action = CompactMemoryAction()
        patch_target = "zebra_tasks.agent.compact_memory.get_llm"
        with patch(patch_target, return_value=mock_provider):
            result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["warm_conceptual"] == 1
        call_kwargs = store.update_conceptual_memory_tier.call_args
        assert call_kwargs.kwargs["tier"] == "warm"
        assert len(call_kwargs.kwargs["recommended_workflows"]) == 3
        assert call_kwargs.kwargs["anti_patterns"] == "short"

    async def test_cold_conceptual_top1_and_cleared(self, mock_task, mock_context):
        """Cold conceptual entries: trimmed to top-1, anti_patterns cleared."""
        from unittest.mock import patch

        from zebra_agent.memory import ConceptualMemoryEntry
        from zebra_agent.storage.interfaces import CompactionBatch

        from zebra_tasks.agent.compact_memory import CompactMemoryAction

        entry = ConceptualMemoryEntry.create(
            concept="c",
            recommended_workflows=[
                {"name": "best", "use_count": 10},
                {"name": "other", "use_count": 1},
            ],
            anti_patterns="stuff",
        )
        batch = CompactionBatch(cold_conceptual=[entry])
        store = self._make_memory_store(batch)
        mock_context.extras["__memory_store__"] = store

        action = CompactMemoryAction()
        patch_target = "zebra_tasks.agent.compact_memory.get_llm"
        with patch(patch_target, return_value=None):
            result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["cold_conceptual"] == 1
        call_kwargs = store.update_conceptual_memory_tier.call_args
        assert call_kwargs.kwargs["tier"] == "cold"
        assert len(call_kwargs.kwargs["recommended_workflows"]) == 1
        assert call_kwargs.kwargs["recommended_workflows"][0]["name"] == "best"
        assert call_kwargs.kwargs["anti_patterns"] == ""

    async def test_llm_failure_degrades_gracefully(self, mock_task, mock_context):
        """LLM failure on one entry is logged and skipped; others processed."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from zebra_agent.memory import WorkflowMemoryEntry
        from zebra_agent.storage.interfaces import CompactionBatch

        from zebra_tasks.agent.compact_memory import CompactMemoryAction

        entry = WorkflowMemoryEntry.create(
            workflow_name="W",
            goal="g",
            success=True,
            input_summary="i",
            output_summary="o",
            effectiveness_notes="",
            tokens_used=0,
        )
        batch = CompactionBatch(warm_workflow=[entry])
        store = self._make_memory_store(batch)
        mock_context.extras["__memory_store__"] = store

        mock_provider = MagicMock()
        mock_provider.complete = AsyncMock(side_effect=RuntimeError("LLM down"))

        action = CompactMemoryAction()
        patch_target = "zebra_tasks.agent.compact_memory.get_llm"
        with patch(patch_target, return_value=mock_provider):
            result = await action.run(mock_task, mock_context)

        assert result.success is True
        assert result.output["warm_workflow"] == 0
        store.update_workflow_memory_tier.assert_not_called()

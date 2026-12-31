"""In-memory implementation of the MetricsStore interface.

This module provides a pure Python in-memory storage backend for workflow metrics.
Data is lost when the process exits - suitable for testing and ephemeral use cases.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from zebra.storage.viewer import owned_by

from zebra_agent.storage.interfaces import (
    SEARCH_RUNS_DEFAULT_LIMIT,
    SEARCH_RUNS_MAX_LIMIT,
    MetricsStore,
    search_keywords,
)

if TYPE_CHECKING:
    from zebra_agent.metrics import GymScore, TaskExecution, WorkflowRun, WorkflowStats

logger = logging.getLogger(__name__)


class InMemoryMetricsStore(MetricsStore):
    """In-memory implementation of workflow metrics storage.

    Stores all data in Python dicts. Data is not persisted.
    """

    def __init__(self):
        self._runs: dict[str, WorkflowRun] = {}
        self._tasks: dict[str, list[TaskExecution]] = {}  # run_id -> list of tasks
        self._gym_scores: list[GymScore] = []
        # LLM spend ledger (#206): (at, cost, input_tokens, output_tokens, process_id, user_id)
        self._spend: list[tuple[datetime, float, int, int, str | None, int | None]] = []
        self._initialized = False

    async def initialize(self) -> None:
        """Initialize the metrics store."""
        self._initialized = True
        logger.info("InMemoryMetricsStore initialized")

    async def close(self) -> None:
        """Close the metrics store."""
        pass

    async def _ensure_initialized(self) -> None:
        """Ensure the store is initialized."""
        if not self._initialized:
            await self.initialize()

    def _visible(self, viewer: int | None) -> list[WorkflowRun]:
        return [r for r in self._runs.values() if owned_by(r.user_id, viewer)]

    # =========================================================================
    # Workflow Run Operations
    # =========================================================================

    async def record_run(self, run: WorkflowRun) -> None:
        """Record a workflow run (insert or update)."""
        await self._ensure_initialized()
        self._runs[run.id] = run

    async def update_rating(
        self, run_id: str, rating: int, *, viewer: int | None = None, system: bool = False
    ) -> None:
        """Update the user rating for a run (1-5)."""
        if not 1 <= rating <= 5:
            raise ValueError("Rating must be between 1 and 5")

        await self._ensure_initialized()
        run = self._runs.get(run_id)
        if run is not None and owned_by(run.user_id, viewer):
            self._runs[run_id] = dataclasses.replace(run, user_rating=rating)

    async def get_run(
        self, run_id: str, *, viewer: int | None = None, system: bool = False
    ) -> WorkflowRun | None:
        """Get a specific run by ID."""
        await self._ensure_initialized()
        run = self._runs.get(run_id)
        return run if run is not None and owned_by(run.user_id, viewer) else None

    async def get_stats(
        self, workflow_name: str, *, viewer: int | None = None, system: bool = False
    ) -> WorkflowStats:
        """Get aggregated stats for a workflow."""
        # Import here to avoid circular import
        from zebra_agent.metrics import WorkflowStats

        await self._ensure_initialized()

        runs = [r for r in self._visible(viewer) if r.workflow_name == workflow_name]

        if not runs:
            return WorkflowStats(workflow_name=workflow_name)

        total_runs = len(runs)
        successful_runs = sum(1 for r in runs if r.success)

        ratings = [r.user_rating for r in runs if r.user_rating is not None]
        avg_rating = sum(ratings) / len(ratings) if ratings else None

        last_used = max(r.started_at for r in runs)

        continued_ids = {r.extends_run_id for r in self._runs.values() if r.extends_run_id}
        continued_runs = sum(1 for r in runs if r.id in continued_ids)

        return WorkflowStats(
            workflow_name=workflow_name,
            total_runs=total_runs,
            successful_runs=successful_runs,
            avg_rating=avg_rating,
            last_used=last_used,
            continued_runs=continued_runs,
        )

    async def get_all_stats(
        self, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowStats]:
        """Get stats for all workflows, ordered by total runs descending."""
        await self._ensure_initialized()

        # Get unique workflow names
        workflow_names = {r.workflow_name for r in self._visible(viewer)}

        # Get stats for each
        stats = []
        for name in workflow_names:
            stats.append(await self.get_stats(name, viewer=viewer, system=system))

        # Sort by total_runs descending
        stats.sort(key=lambda s: s.total_runs, reverse=True)
        return stats

    async def get_recent_runs(
        self, limit: int = 10, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowRun]:
        """Get the most recent workflow runs."""
        await self._ensure_initialized()

        runs = self._visible(viewer)
        runs.sort(key=lambda r: r.started_at, reverse=True)
        return runs[:limit]

    async def get_runs_since(
        self, cutoff: datetime, limit: int = 500, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowRun]:
        """Get all workflow runs since the cutoff datetime, newest first."""
        await self._ensure_initialized()

        runs = [r for r in self._visible(viewer) if r.started_at >= cutoff]
        runs.sort(key=lambda r: r.started_at, reverse=True)
        return runs[:limit]

    async def get_runs_for_workflow(
        self,
        workflow_name: str,
        limit: int = 10,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> list[WorkflowRun]:
        """Get recent runs for a specific workflow."""
        await self._ensure_initialized()

        runs = [r for r in self._visible(viewer) if r.workflow_name == workflow_name]
        runs.sort(key=lambda r: r.started_at, reverse=True)
        return runs[:limit]

    async def search_runs(
        self,
        since: datetime | None = None,
        until: datetime | None = None,
        text: str | None = None,
        workflow_name: str | None = None,
        success: bool | None = None,
        limit: int = SEARCH_RUNS_DEFAULT_LIMIT,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> list[WorkflowRun]:
        """Search runs with optional filters, newest first (F138)."""
        await self._ensure_initialized()

        keywords = search_keywords(text) if text else None
        runs = [
            r
            for r in self._visible(viewer)
            if (since is None or r.started_at >= since)
            and (until is None or r.started_at < until)
            and (keywords is None or any(k in (r.goal or "").lower() for k in keywords))
            and (workflow_name is None or r.workflow_name == workflow_name)
            and (success is None or r.success == success)
        ]
        runs.sort(key=lambda r: r.started_at, reverse=True)
        return runs[: max(0, min(limit, SEARCH_RUNS_MAX_LIMIT))]

    async def get_total_cost_since(
        self, since: datetime, *, viewer: int | None = None, system: bool = False
    ) -> float:
        """Return the total USD LLM spend since *since* (the spend ledger, #206)."""
        await self._ensure_initialized()
        return sum(e[1] for e in self._spend if e[0] >= since and owned_by(e[5], viewer))

    async def record_llm_spend(
        self,
        *,
        cost: float,
        input_tokens: int = 0,
        output_tokens: int = 0,
        model: str = "",
        process_id: str | None = None,
        at: datetime | None = None,
        user_id: int | None = None,
    ) -> None:
        await self._ensure_initialized()
        self._spend.append(
            (
                at or datetime.now(UTC),
                float(cost or 0.0),
                input_tokens,
                output_tokens,
                process_id,
                user_id,
            )
        )

    async def get_spend_for_processes(
        self, process_ids: list[str], *, viewer: int | None = None, system: bool = False
    ) -> tuple[float, int, int]:
        await self._ensure_initialized()
        wanted = set(process_ids)
        rows = [e for e in self._spend if e[4] in wanted and owned_by(e[5], viewer)]
        return (sum(e[1] for e in rows), sum(e[2] for e in rows), sum(e[3] for e in rows))

    async def update_run_totals(
        self, run_id: str, *, cost: float, input_tokens: int = 0, output_tokens: int = 0
    ) -> bool:
        await self._ensure_initialized()
        run = self._runs.get(run_id)
        if run is None:
            return False
        run.cost = float(cost or 0.0)
        run.input_tokens = input_tokens
        run.output_tokens = output_tokens
        run.tokens_used = input_tokens + output_tokens
        return True

    # =========================================================================
    # Task Execution Operations
    # =========================================================================

    async def record_task_execution(self, execution: TaskExecution) -> None:
        """Record a task execution."""
        await self._ensure_initialized()

        if execution.run_id not in self._tasks:
            self._tasks[execution.run_id] = []

        # Check if we're updating an existing execution
        existing_idx = None
        for i, e in enumerate(self._tasks[execution.run_id]):
            if e.id == execution.id:
                existing_idx = i
                break

        if existing_idx is not None:
            self._tasks[execution.run_id][existing_idx] = execution
        else:
            self._tasks[execution.run_id].append(execution)

    async def record_task_executions(self, executions: list[TaskExecution]) -> None:
        """Record multiple task executions in batch."""
        for execution in executions:
            await self.record_task_execution(execution)

    async def get_task_executions(
        self, run_id: str, *, viewer: int | None = None, system: bool = False
    ) -> list[TaskExecution]:
        """Get all task executions for a workflow run, ordered by execution_order."""
        await self._ensure_initialized()

        run = self._runs.get(run_id)
        if not owned_by(run.user_id if run is not None else None, viewer):
            return []
        tasks = self._tasks.get(run_id, [])
        return sorted(tasks, key=lambda t: t.execution_order)

    # =========================================================================
    # Golden gym scores (#171)
    # =========================================================================

    async def record_gym_scores(self, scores: list[GymScore]) -> None:
        """Record golden-task scores from one gym run."""
        await self._ensure_initialized()
        self._gym_scores.extend(scores)

    async def get_gym_scores(
        self,
        golden_id: str | None = None,
        workflow_name: str | None = None,
        variant: str | None = None,
        limit: int = 200,
    ) -> list[GymScore]:
        """Return gym scores, newest first, optionally filtered."""
        await self._ensure_initialized()
        scores = [
            s
            for s in self._gym_scores
            if (golden_id is None or s.golden_id == golden_id)
            and (workflow_name is None or s.workflow_name == workflow_name)
            and (variant is None or s.variant == variant)
        ]
        scores.sort(key=lambda s: s.created_at, reverse=True)
        return scores[:limit]

"""Django ORM implementation for agent metrics tracking.

This module provides a Django-based storage backend for tracking workflow
runs and task executions, implementing the MetricsStore interface from zebra-agent.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from django.db.models import Avg, Count, Max, Q, Sum
from zebra_agent.metrics import GymScore, TaskExecution, WorkflowRun, WorkflowStats
from zebra_agent.storage.interfaces import (
    SEARCH_RUNS_DEFAULT_LIMIT,
    SEARCH_RUNS_MAX_LIMIT,
    MetricsStore,
    search_keywords,
)

from zebra_agent_web.middleware import get_current_user_id
from zebra_agent_web.scoping import resolve_viewer, visible_filter, visible_to

from .api.models import (
    GymScoreModel,
    LLMSpendModel,
    ProcessInstanceModel,
    TaskExecutionModel,
    WorkflowRunModel,
)

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# Runs that some later run continues (its extends_run_id points here) — #137.
# Querysets are lazy, so this is evaluated as a subquery inside each aggregate.
_CONTINUED_COUNT = Count(
    "id",
    filter=Q(
        id__in=WorkflowRunModel.objects.filter(extends_run_id__isnull=False).values(
            "extends_run_id"
        )
    ),
)


class DjangoMetricsStore(MetricsStore):
    """Django ORM implementation for agent metrics tracking.

    Implements the MetricsStore interface using Django's ORM for
    database operations.
    """

    def __init__(self):
        """Initialize the Django metrics store."""
        self._initialized = False

    async def initialize(self) -> None:
        """Initialize the store. Django handles schema via migrations."""
        self._initialized = True
        logger.info("DjangoMetricsStore initialized")

    async def close(self) -> None:
        """Close the store. Django manages connections automatically."""
        pass

    # =========================================================================
    # Workflow Run Operations
    # =========================================================================

    async def record_run(self, run: WorkflowRun) -> None:
        """Record a workflow run."""

        @sync_to_async(thread_sensitive=False)
        def _record():
            output_str = None
            if run.output is not None:
                if isinstance(run.output, str):
                    output_str = run.output
                else:
                    output_str = json.dumps(run.output, ensure_ascii=False, default=str)

            # Resolve user_id: the run's own owner (F153), the current request context,
            # then scan recent processes.
            # Avoid properties__contains which triggers Oracle lazy cursor init in async.
            user_id = run.user_id if run.user_id is not None else get_current_user_id()
            if user_id is None:
                target = f'"run_id": "{run.id}"'
                for proc in (
                    ProcessInstanceModel.objects.exclude(user_id__isnull=True)
                    .values("user_id", "properties")
                    .order_by("-created_at")[:50]
                ):
                    if target in (proc["properties"] or ""):
                        user_id = proc["user_id"]
                        break

            WorkflowRunModel.objects.update_or_create(
                id=run.id,
                defaults={
                    "workflow_name": run.workflow_name,
                    "goal": run.goal,
                    "started_at": run.started_at,
                    "completed_at": run.completed_at,
                    "success": run.success,
                    "user_rating": run.user_rating,
                    "tokens_used": run.tokens_used,
                    "input_tokens": run.input_tokens,
                    "output_tokens": run.output_tokens,
                    "cost": run.cost,
                    "error": run.error,
                    "output": output_str,
                    "model": run.model or "",
                    "extends_run_id": run.extends_run_id,
                    "continuation_comment": run.continuation_comment,
                    "continuation_decision": run.continuation_decision,
                    "continuation_rationale": run.continuation_rationale,
                    "user_id": user_id,
                },
            )

        await _record()

    async def update_rating(
        self, run_id: str, rating: int, *, viewer: int | None = None, system: bool = False
    ) -> None:
        """Update the user rating for a run."""
        viewer = resolve_viewer(viewer, system, "metrics.update_rating")
        if not 1 <= rating <= 5:
            raise ValueError("Rating must be between 1 and 5")

        @sync_to_async(thread_sensitive=False)
        def _update():
            visible_to(WorkflowRunModel.objects.filter(id=run_id), viewer).update(
                user_rating=rating
            )

        await _update()

    async def get_run(
        self, run_id: str, *, viewer: int | None = None, system: bool = False
    ) -> WorkflowRun | None:
        """Get a specific run by ID, or None when it is missing or not the viewer's."""
        viewer = resolve_viewer(viewer, system, "metrics.get_run")

        @sync_to_async(thread_sensitive=False)
        def _get():
            qs = WorkflowRunModel.objects.all()
            qs = visible_to(qs, viewer)
            try:
                model = qs.get(id=run_id)
                return self._model_to_run(model)
            except WorkflowRunModel.DoesNotExist:
                return None

        return await _get()

    async def get_stats(
        self, workflow_name: str, *, viewer: int | None = None, system: bool = False
    ) -> WorkflowStats:
        """Get aggregated stats for a workflow, scoped to current user."""
        viewer = resolve_viewer(viewer, system, "metrics.get_stats")

        @sync_to_async(thread_sensitive=False)
        def _get():
            queryset = WorkflowRunModel.objects.filter(workflow_name=workflow_name)
            queryset = visible_to(queryset, viewer)
            total = queryset.count()

            if total > 0:
                successful = queryset.filter(success=True).count()
                aggs = queryset.aggregate(
                    avg_rating=Avg("user_rating"),
                    last_used=Max("started_at"),
                    continued_runs=_CONTINUED_COUNT,
                )
                return WorkflowStats(
                    workflow_name=workflow_name,
                    total_runs=total,
                    successful_runs=successful,
                    avg_rating=float(aggs["avg_rating"]) if aggs["avg_rating"] else None,
                    last_used=aggs["last_used"],
                    continued_runs=aggs["continued_runs"] or 0,
                )

            return WorkflowStats(workflow_name=workflow_name)

        return await _get()

    async def get_all_stats(
        self, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowStats]:
        """Get stats for all workflows, scoped to current user."""
        viewer = resolve_viewer(viewer, system, "metrics.get_all_stats")

        @sync_to_async(thread_sensitive=False)
        def _get():
            qs = WorkflowRunModel.objects.all()
            qs = visible_to(qs, viewer)
            results = (
                qs.values("workflow_name")
                .annotate(
                    total_runs=Count("id"),
                    # Count, not Sum: PostgreSQL has no sum(boolean) (#305).
                    successful_runs=Count("id", filter=Q(success=True)),
                    avg_rating=Avg("user_rating"),
                    last_used=Max("started_at"),
                    continued_runs=_CONTINUED_COUNT,
                )
                .order_by("-total_runs")
            )

            stats = []
            for row in results:
                stats.append(
                    WorkflowStats(
                        workflow_name=row["workflow_name"],
                        total_runs=row["total_runs"],
                        successful_runs=row["successful_runs"] or 0,
                        avg_rating=float(row["avg_rating"]) if row["avg_rating"] else None,
                        last_used=row["last_used"],
                        continued_runs=row["continued_runs"] or 0,
                    )
                )

            return stats

        return await _get()

    async def get_recent_runs(
        self, limit: int = 10, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowRun]:
        """Get the most recent workflow runs, scoped to current user."""
        viewer = resolve_viewer(viewer, system, "metrics.get_recent_runs")

        @sync_to_async(thread_sensitive=False)
        def _get():
            qs = WorkflowRunModel.objects.all()
            qs = visible_to(qs, viewer)
            return [self._model_to_run(m) for m in qs.order_by("-started_at")[:limit]]

        return await _get()

    async def get_in_progress_runs(
        self, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowRun]:
        """Get all runs currently in progress, scoped to current user."""
        viewer = resolve_viewer(viewer, system, "metrics.get_in_progress_runs")

        @sync_to_async(thread_sensitive=False)
        def _get():
            qs = WorkflowRunModel.objects.filter(completed_at__isnull=True)
            qs = visible_to(qs, viewer)
            return [self._model_to_run(m) for m in qs.order_by("-started_at")]

        return await _get()

    async def get_completed_runs(
        self, limit: int = 20, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowRun]:
        """Get completed workflow runs, scoped to current user."""
        viewer = resolve_viewer(viewer, system, "metrics.get_completed_runs")

        @sync_to_async(thread_sensitive=False)
        def _get():
            qs = WorkflowRunModel.objects.filter(completed_at__isnull=False)
            qs = visible_to(qs, viewer)
            return [self._model_to_run(m) for m in qs.order_by("-completed_at")[:limit]]

        return await _get()

    async def get_runs_since(
        self, cutoff: datetime, limit: int = 500, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowRun]:
        """Get all workflow runs since the cutoff datetime, newest first."""
        viewer = resolve_viewer(viewer, system, "metrics.get_runs_since")

        @sync_to_async(thread_sensitive=False)
        def _get():
            qs = WorkflowRunModel.objects.filter(started_at__gte=cutoff)
            qs = visible_to(qs, viewer)
            return [self._model_to_run(m) for m in qs.order_by("-started_at")[:limit]]

        return await _get()

    async def get_runs_for_workflow(
        self,
        workflow_name: str,
        limit: int = 10,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> list[WorkflowRun]:
        """Get recent runs for a specific workflow, scoped to current user."""
        viewer = resolve_viewer(viewer, system, "metrics.get_runs_for_workflow")

        @sync_to_async(thread_sensitive=False)
        def _get():
            qs = WorkflowRunModel.objects.filter(workflow_name=workflow_name)
            qs = visible_to(qs, viewer)
            return [self._model_to_run(m) for m in qs.order_by("-started_at")[:limit]]

        return await _get()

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
        """Search the viewer's runs with optional filters, newest first (F138)."""
        viewer = resolve_viewer(viewer, system, "metrics.search_runs")
        capped = max(0, min(limit, SEARCH_RUNS_MAX_LIMIT))

        @sync_to_async(thread_sensitive=False)
        def _get():
            qs = WorkflowRunModel.objects.all()
            if since is not None:
                qs = qs.filter(started_at__gte=since)
            if until is not None:
                qs = qs.filter(started_at__lt=until)
            if text:
                any_keyword = Q()
                for keyword in search_keywords(text):
                    any_keyword |= Q(goal__icontains=keyword)
                qs = qs.filter(any_keyword)
            if workflow_name is not None:
                qs = qs.filter(workflow_name=workflow_name)
            if success is not None:
                qs = qs.filter(success=success)
            qs = visible_to(qs, viewer)
            return [self._model_to_run(m) for m in qs.order_by("-started_at")[:capped]]

        return await _get()

    async def get_total_cost_since(
        self, since: datetime, *, viewer: int | None = None, system: bool = False
    ) -> float:
        """Return the total USD LLM spend since *since*: the spend ledger (#206)."""
        viewer = resolve_viewer(viewer, system, "metrics.get_total_cost_since")

        @sync_to_async(thread_sensitive=False)
        def _get():
            rows = visible_to(LLMSpendModel.objects.filter(occurred_at__gte=since), viewer)
            result = rows.aggregate(total=Sum("cost"))
            return float(result["total"] or 0)

        return await _get()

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
        """Append one LLM call's spend to the ledger (#206)."""

        @sync_to_async(thread_sensitive=False)
        def _save():
            LLMSpendModel.objects.create(
                occurred_at=at or datetime.now(UTC),
                cost=round(float(cost or 0.0), 8),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                model=(model or "")[:255],
                process_id=process_id,
                user_id=user_id,
            )

        await _save()

    async def get_spend_for_processes(
        self, process_ids: list[str], *, viewer: int | None = None, system: bool = False
    ) -> tuple[float, int, int]:
        """Ledger totals for these processes (#206)."""
        viewer = resolve_viewer(viewer, system, "metrics.get_spend_for_processes")

        @sync_to_async(thread_sensitive=False)
        def _sum():
            rows = LLMSpendModel.objects.filter(process_id__in=list(process_ids))
            result = visible_to(rows, viewer).aggregate(
                cost=Sum("cost"), input=Sum("input_tokens"), output=Sum("output_tokens")
            )
            return (
                float(result["cost"] or 0),
                int(result["input"] or 0),
                int(result["output"] or 0),
            )

        return await _sum()

    async def update_run_totals(
        self, run_id: str, *, cost: float, input_tokens: int = 0, output_tokens: int = 0
    ) -> bool:
        """Set a run's cost and tokens to its process tree's final totals (#206)."""

        @sync_to_async(thread_sensitive=False)
        def _update():
            return bool(
                WorkflowRunModel.objects.filter(id=run_id).update(
                    cost=round(float(cost or 0.0), 6),
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    tokens_used=input_tokens + output_tokens,
                )
            )

        return await _update()

    def _model_to_run(self, model: WorkflowRunModel) -> WorkflowRun:
        """Convert Django model to WorkflowRun dataclass."""
        # Parse output if it's JSON
        output = model.output
        if output:
            try:
                output = json.loads(output)
            except (json.JSONDecodeError, TypeError):
                pass  # Keep as string

        return WorkflowRun(
            id=model.id,
            workflow_name=model.workflow_name,
            goal=model.goal,
            started_at=model.started_at,
            completed_at=model.completed_at,
            success=model.success,
            user_rating=model.user_rating,
            tokens_used=model.tokens_used or 0,
            input_tokens=model.input_tokens or 0,
            output_tokens=model.output_tokens or 0,
            cost=float(model.cost or 0),
            error=model.error,
            output=output,
            model=model.model or None,
            extends_run_id=model.extends_run_id,
            continuation_comment=model.continuation_comment,
            continuation_decision=model.continuation_decision,
            continuation_rationale=model.continuation_rationale,
            user_id=model.user_id,
        )

    # =========================================================================
    # Task Execution Operations
    # =========================================================================

    async def record_task_execution(self, execution: TaskExecution) -> None:
        """Record a task execution."""

        @sync_to_async(thread_sensitive=False)
        def _record():
            output_str = None
            if execution.output is not None:
                if isinstance(execution.output, str):
                    output_str = execution.output
                else:
                    output_str = json.dumps(execution.output, ensure_ascii=False, default=str)

            # Inherit user_id from parent run
            try:
                run_model = WorkflowRunModel.objects.get(id=execution.run_id)
                user_id = run_model.user_id
            except WorkflowRunModel.DoesNotExist:
                user_id = get_current_user_id()

            TaskExecutionModel.objects.update_or_create(
                id=execution.id,
                defaults={
                    "run_id": execution.run_id,
                    "task_definition_id": execution.task_definition_id,
                    "task_name": execution.task_name,
                    "execution_order": execution.execution_order,
                    "state": execution.state,
                    "started_at": execution.started_at,
                    "completed_at": execution.completed_at,
                    "output": output_str,
                    "error": execution.error,
                    "user_id": user_id,
                },
            )

        await _record()

    async def record_task_executions(self, executions: list[TaskExecution]) -> None:
        """Record multiple task executions in batch."""
        for execution in executions:
            await self.record_task_execution(execution)

    async def get_task_executions(
        self, run_id: str, *, viewer: int | None = None, system: bool = False
    ) -> list[TaskExecution]:
        """Get all task executions for a workflow run."""
        viewer = resolve_viewer(viewer, system, "metrics.get_task_executions")

        @sync_to_async(thread_sensitive=False)
        def _get():
            # The run decides: executions recorded before their run carry no user.
            models = TaskExecutionModel.objects.filter(
                visible_filter(viewer, "run__user_id"), run_id=run_id
            ).order_by("execution_order")
            return [self._model_to_task_execution(m) for m in models]

        return await _get()

    def _model_to_task_execution(self, model: TaskExecutionModel) -> TaskExecution:
        """Convert Django model to TaskExecution dataclass."""
        # Parse output if it's JSON
        output = model.output
        if output:
            try:
                output = json.loads(output)
            except (json.JSONDecodeError, TypeError):
                pass  # Keep as string

        return TaskExecution(
            id=model.id,
            run_id=model.run_id,
            task_definition_id=model.task_definition_id,
            task_name=model.task_name,
            execution_order=model.execution_order,
            state=model.state,
            started_at=model.started_at,
            completed_at=model.completed_at,
            output=output,
            error=model.error,
        )

    # =========================================================================
    # Golden gym scores (#171)
    # =========================================================================

    async def record_gym_scores(self, scores: list[GymScore]) -> None:
        """Record golden-task scores from one gym run."""

        @sync_to_async(thread_sensitive=False)
        def _record():
            GymScoreModel.objects.bulk_create(
                [
                    GymScoreModel(
                        id=score.id,
                        gym_run_id=score.gym_run_id,
                        golden_id=score.golden_id,
                        workflow_name=score.workflow_name,
                        variant=score.variant,
                        score=score.score,
                        error=score.error,
                        details=score.details,
                        created_at=score.created_at,
                    )
                    for score in scores
                ]
            )

        if scores:
            await _record()

    async def get_gym_scores(
        self,
        golden_id: str | None = None,
        workflow_name: str | None = None,
        variant: str | None = None,
        limit: int = 200,
    ) -> list[GymScore]:
        """Return gym scores, newest first, optionally filtered."""

        @sync_to_async(thread_sensitive=False)
        def _get():
            qs = GymScoreModel.objects.all()
            if golden_id is not None:
                qs = qs.filter(golden_id=golden_id)
            if workflow_name is not None:
                qs = qs.filter(workflow_name=workflow_name)
            if variant is not None:
                qs = qs.filter(variant=variant)
            return [
                GymScore(
                    id=m.id,
                    gym_run_id=m.gym_run_id,
                    golden_id=m.golden_id,
                    workflow_name=m.workflow_name,
                    variant=m.variant,
                    score=m.score,
                    created_at=m.created_at,
                    error=m.error,
                    details=m.details,
                )
                for m in qs.order_by("-created_at")[:limit]
            ]

        return await _get()

"""How a goal really ended, and a project's goal history (#361).

A goal's process state alone is not its outcome: an ethics gate that rejects a goal ends
the Agent Main Loop COMPLETE (usually with no run record), and a later step of the loop can
fail a process whose goal had already succeeded. ``goal_outcome()`` reads the process and
the run record together.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from zebra.core.engine import MANUAL_REVIEW_FLAG
from zebra.core.models import ProcessState

from zebra_agent.human_tasks import find_pending_human_task

if TYPE_CHECKING:
    from zebra.core.engine import WorkflowEngine
    from zebra.core.models import ProcessInstance

    from zebra_agent.metrics import WorkflowRun
    from zebra_agent.projects import ProjectGoal
    from zebra_agent.storage.interfaces import MetricsStore, ProjectStore

logger = logging.getLogger(__name__)

GoalStatus = Literal["queued", "running", "waiting", "succeeded", "failed", "rejected"]

GOAL_FAILED = "The goal failed"
NO_RESULT = "The run ended without a result"
NO_RECORD = "No record of how this goal ended remains"
NEVER_LINKED = "No process was ever linked to this goal, so it probably never started"
UNREADABLE = "This goal's outcome could not be read"

#: A goal is recorded just before its process is created and linked. One still unlinked
#: after this long was not merely in between: its submission failed.
UNLINKED_GRACE = timedelta(minutes=5)


@dataclass(frozen=True)
class GoalOutcome:
    """A goal's status, with the reason when it failed or was rejected."""

    status: GoalStatus
    error: str | None = None


@dataclass(frozen=True)
class ProjectGoalRow:
    """One goal in a project's history."""

    run_id: str
    process_id: str | None
    goal: str
    created_at: datetime
    status: GoalStatus
    error: str | None
    workflow_name: str | None


def goal_outcome(
    process: ProcessInstance | None,
    run: WorkflowRun | None = None,
    waiting: bool = False,
) -> GoalOutcome:
    """The outcome of a goal from its root process and its run record.

    While the process is live its state decides, even if the run is already recorded
    (the loop still has steps to do). Once it has ended, in order: an ethics rejection
    wins; then a successful run record, even on a FAILED process (the goal's work was
    done and recorded, and a later step of the loop failed); then the process and run.

    Args:
        process: The goal's root process, or None if it no longer exists.
        run: The goal's run record, if one was written.
        waiting: Whether a RUNNING process is parked on a human task or a manual review.

    Returns:
        The outcome. With neither a process nor a run it is ``failed``.
    """
    if process is None:
        return _from_run(run) if run is not None else GoalOutcome("failed", NO_RECORD)
    if process.state == ProcessState.CREATED:
        return GoalOutcome("queued")
    if process.state == ProcessState.RUNNING:
        return GoalOutcome("waiting" if waiting else "running")
    if process.state == ProcessState.PAUSED:
        return GoalOutcome("waiting")  # nothing happens until someone resumes it

    props = process.properties or {}
    rejection = props.get("ethics_rejection")
    if rejection is not None:
        return GoalOutcome("rejected", _rejection_reason(rejection))
    if run is not None and run.success:
        return GoalOutcome("succeeded")

    result = props.get("execution_result")
    if not isinstance(result, dict):
        result = {}
    if process.state == ProcessState.FAILED:
        error = props.get("__error__") or (run and run.error) or result.get("error")
        return GoalOutcome("failed", str(error or GOAL_FAILED))
    if run is not None:
        return _from_run(run)
    # COMPLETE with no run record: the metrics write is allowed to fail.
    if result.get("success") is True:
        return GoalOutcome("succeeded")
    return GoalOutcome("failed", str(result.get("error") or NO_RESULT))


def _from_run(run: WorkflowRun) -> GoalOutcome:
    """The outcome from the run record alone."""
    if run.success:
        return GoalOutcome("succeeded")
    return GoalOutcome("failed", run.error or NO_RESULT)


def _rejection_reason(rejection: Any) -> str:
    from zebra_tasks.agent.record_ethics_rejection import format_ethics_rejection

    return format_ethics_rejection(rejection if isinstance(rejection, dict) else {})


async def project_goal_history(
    projects: ProjectStore,
    metrics: MetricsStore,
    engine: WorkflowEngine,
    user_id: int,
    project_id: str,
    limit: int = 50,
) -> list[ProjectGoalRow]:
    """A project's latest goals and how each one stands, newest first.

    Each goal costs one process load and one run lookup, plus a human-task search while
    it is running. A goal that cannot be read is shown as failed, saying so.

    Raises:
        ProjectNotFoundError: The project is missing or someone else's.
    """
    goals = await projects.list_goals(user_id, project_id)
    return [await _history_row(goal, metrics, engine, user_id) for goal in goals[: max(limit, 0)]]


async def _history_row(
    goal: ProjectGoal, metrics: MetricsStore, engine: WorkflowEngine, user_id: int
) -> ProjectGoalRow:
    workflow_name = None
    try:
        process = None
        if goal.process_id:
            # system: the goal is the user's and names both; another's are refused below
            process = await engine.store.load_process(goal.process_id, system=True)
            if process is not None and process.properties.get("__user_id__") not in (None, user_id):
                logger.warning("Process %s of a project goal has another owner", process.id)
                process = None
        run = await metrics.get_run(goal.run_id, system=True)
        if run is not None and run.user_id not in (None, user_id):
            logger.warning("Run %s of a project goal has another owner", goal.run_id)
            run = None

        if goal.process_id is None and run is None:
            outcome = _unlinked_outcome(goal.created_at)
        else:
            waiting = (
                process is not None
                and process.state == ProcessState.RUNNING
                and await _is_waiting(engine, process.id)
            )
            outcome = goal_outcome(process, run, waiting)

        name = run.workflow_name if run is not None else None
        if not name and process is not None:
            name = process.properties.get("workflow_name")
        if isinstance(name, str) and name:
            workflow_name = name
    except Exception:  # noqa: BLE001 - one bad goal must not hide the others
        logger.warning("Could not read project goal %s", goal.run_id, exc_info=True)
        outcome = GoalOutcome("failed", UNREADABLE)

    return ProjectGoalRow(
        run_id=goal.run_id,
        process_id=goal.process_id,
        goal=goal.goal,
        created_at=goal.created_at,
        status=outcome.status,
        error=outcome.error,
        workflow_name=workflow_name,
    )


def _unlinked_outcome(created_at: datetime) -> GoalOutcome:
    """A recorded goal with no process and no run: just submitted, or never started."""
    if datetime.now(UTC) - created_at < UNLINKED_GRACE:
        return GoalOutcome("queued")
    return GoalOutcome("failed", NEVER_LINKED)


async def _needs_review(engine: WorkflowEngine, process_id: str) -> bool:
    """Whether crash recovery left a step of this goal for a person to check (#130)."""
    # system: walks up from flagged tasks to one process the caller has already checked
    for task in await engine.store.get_running_tasks(system=True):
        if not task.properties.get(MANUAL_REVIEW_FLAG):
            continue
        current, seen = task.process_id, set()
        while current and current not in seen:
            if current == process_id:
                return True
            seen.add(current)
            process = await engine.store.load_process(current, system=True)
            current = process.parent_process_id if process is not None else None
    return False


async def _is_waiting(engine: WorkflowEngine, process_id: str) -> bool:
    try:
        if await find_pending_human_task(engine, process_id) is not None:
            return True
        return await _needs_review(engine, process_id)
    except Exception:  # noqa: BLE001 - the goal is still known to be running
        logger.warning("Could not look for a human task in %s", process_id, exc_info=True)
        return False

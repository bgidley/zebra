"""Permanently delete a project and everything its goals left behind (#361).

Used by ``DjangoProjectStore.delete_project``, inside its transaction and after it has
locked the project row. Removed: the process trees of the project's goals (with tasks,
flows, locks and journal events), their runs, task executions, workflow memories and
postmortems, then the project, its notes and goals. Kept: the append-only ethics audit and
the LLM spend ledger (no text).

A goal is never deleted while it runs. ``DjangoStore.save_process`` takes the project row
lock before saving any process carrying ``__project_id__``, so while the deletion holds
that lock no such process can change state: a daemon starting a queued goal at the same
moment either saved ``running`` first (the deletion reads it and refuses) or waits, finds
the project and its process gone, and its save fails instead of bringing them back.
Processes without the property are covered by the row locks taken here.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from zebra.core.models import ProcessState
from zebra_agent.loop import DEFAULT_GOAL_TIMEOUT
from zebra_agent.projects import ProjectBusyError
from zebra_tasks.agent.user_context import TOOL_RUN_ID_KEY

from zebra_agent_web.api.models import (
    FlowOfExecutionModel,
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

# Oracle allows 1,000 items in an IN list; SQLite limits bound parameters.
_BATCH = 500
# Anything else (running, paused) is executing or waiting on a person.
_IDLE_STATES = frozenset(
    s.value for s in (ProcessState.CREATED, ProcessState.COMPLETE, ProcessState.FAILED)
)
_BUSY = (
    "A goal in this project is still running or waiting for you. "
    "Finish or stop it, then delete the project."
)
_STOPPING = (
    "A step of a stopped goal in this project may still be finishing. "
    "Try again in a few minutes, then delete the project."
)


def _batches(items: Iterable[str], size: int = _BATCH) -> Iterator[list[str]]:
    ordered = sorted(items)
    for start in range(0, len(ordered), size):
        yield ordered[start : start + size]


def _ours(user_id: int) -> Q:
    """Rows of this user, or of nobody (child processes are not always stamped)."""
    return Q(user_id=user_id) | Q(user_id__isnull=True)


def _properties(raw: str | None) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _lock_processes(user_id: int, project_id: str) -> tuple[dict[str, str], set[str]]:
    """Find and row-lock the project's processes; return ``({id: state}, run_ids)``.

    A process belongs to the project when it carries its id (goals, their children, tool
    calls, postmortems and replays), is linked to one of its goals, or descends from one
    that does. A run belongs to it when it is one of its goals or an ``llm_agent`` tool run
    of such a process. A ``run_id`` a process merely carries proves nothing: a workflow can
    be handed any run's id as an input.
    """
    goals = list(
        ProjectGoalModel.objects.filter(project_id=project_id).values_list("run_id", "process_id")
    )
    run_ids = {run_id for run_id, _ in goals if run_id}
    owned = ProcessInstanceModel.objects.filter(_ours(user_id))

    frontier = set(owned.filter(project_id=project_id).values_list("id", flat=True))
    for batch in _batches({process_id for _, process_id in goals if process_id}):
        frontier.update(owned.filter(id__in=batch).values_list("id", flat=True))
    states: dict[str, str] = {}
    tool_runs: set[str] = set()
    while frontier:
        children: set[str] = set()
        for batch in _batches(frontier):
            rows = ProcessInstanceModel.objects.select_for_update().filter(id__in=batch)
            for pid, state, raw in rows.values_list("id", "state", "properties"):
                states[pid] = state
                tool_run = _properties(raw).get(TOOL_RUN_ID_KEY)
                if isinstance(tool_run, str) and tool_run:
                    tool_runs.add(tool_run)
            children.update(owned.filter(parent_process_id__in=batch).values_list("id", flat=True))
        frontier = children - states.keys()

    # Never take a run that another project recorded as its own.
    for batch in _batches(tool_runs):
        others = ProjectGoalModel.objects.filter(run_id__in=batch).exclude(project_id=project_id)
        run_ids.update(set(batch) - set(others.values_list("run_id", flat=True)))
    return states, run_ids


def _refuse_if_busy(states: dict[str, str]) -> None:
    if any(state not in _IDLE_STATES for state in states.values()):
        raise ProjectBusyError(_BUSY)
    # The engine removes its lock when it is done with a process, whatever the state says. It
    # takes the lock for 30 seconds and never renews it, so an expired one can still belong to
    # a step that will write a memory or postmortem. No goal outlives the goal timeout, so a
    # lock older than that was left by a crash.
    timeout = getattr(settings, "ZEBRA_AGENT_SETTINGS", {}).get("GOAL_TIMEOUT_SECONDS")
    abandoned = timezone.now() - timedelta(seconds=timeout or DEFAULT_GOAL_TIMEOUT)
    for batch in _batches(states):
        if ProcessLockModel.objects.filter(process_id__in=batch, expires_at__gt=abandoned).exists():
            raise ProjectBusyError(_STOPPING)


def delete_project_data(user_id: int, project_id: str) -> dict[str, int]:
    """Delete the locked, owned project's data. Call inside ``transaction.atomic()``.

    Returns:
        Rows removed per kind.

    Raises:
        ProjectBusyError: One of its goals is executing or waiting. Nothing is removed.
    """
    states, run_ids = _lock_processes(user_id, project_id)
    _refuse_if_busy(states)

    counts = dict.fromkeys(
        (
            "projects",
            "documents",
            "goals",
            "processes",
            "tasks",
            "flows_of_execution",
            "process_locks",
            "process_events",
            "runs",
            "task_executions",
            "workflow_memories",
            "postmortems",
        ),
        0,
    )

    def _delete(kind: str, rows) -> None:
        total, _ = rows.delete()
        counts[kind] += total

    for batch in _batches(states):
        _delete("process_events", ProcessEventModel.objects.filter(process_id__in=batch))
        _delete("tasks", TaskInstanceModel.objects.filter(process_id__in=batch))
        _delete("flows_of_execution", FlowOfExecutionModel.objects.filter(process_id__in=batch))
        _delete("process_locks", ProcessLockModel.objects.filter(process_id__in=batch))
        _delete("processes", ProcessInstanceModel.objects.filter(id__in=batch))

    for batch in _batches(run_ids):
        runs = WorkflowRunModel.objects.filter(_ours(user_id), id__in=batch)
        owned_run_ids = list(runs.values_list("id", flat=True))
        _delete("task_executions", TaskExecutionModel.objects.filter(run_id__in=owned_run_ids))
        _delete("runs", runs)
        _delete(
            "workflow_memories",
            WorkflowMemoryModel.objects.filter(_ours(user_id), run_id__in=batch),
        )
        _delete("postmortems", PostmortemModel.objects.filter(_ours(user_id), run_id__in=batch))

    _delete("documents", ProjectDocumentModel.objects.filter(project_id=project_id))
    _delete("goals", ProjectGoalModel.objects.filter(project_id=project_id))
    _delete("projects", ProjectModel.objects.filter(id=project_id, user_id=user_id))
    return counts

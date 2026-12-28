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
from functools import reduce
from operator import or_
from typing import Any

from django.db.models import Q
from django.utils import timezone
from zebra.core.models import ProcessState
from zebra.core.replay import REPLAY_KEY
from zebra_agent.projects import ProjectBusyError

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
# How many LIKE conditions one search of the process properties combines.
_NEEDLES = 50
# Anything else (running, paused) is executing or waiting on a person.
_IDLE_STATES = frozenset(
    s.value for s in (ProcessState.CREATED, ProcessState.COMPLETE, ProcessState.FAILED)
)
_BUSY = (
    "A goal in this project is still running or waiting for you. "
    "Finish or stop it, then delete the project."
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


def _links_to(
    props: dict[str, Any], project_id: str, process_ids: set[str], run_ids: set[str]
) -> bool:
    """Whether a process's properties tie it to the project (exact values, not mentions)."""

    def _in(value: Any, ids: set[str]) -> bool:
        return isinstance(value, str) and value in ids

    replay = props.get(REPLAY_KEY)
    return (
        props.get("__project_id__") == project_id
        or _in(props.get("run_id"), run_ids)  # e.g. its Postmortem process
        or _in(props.get("source_process_id"), process_ids)  # started by one of them
        or (isinstance(replay, dict) and _in(replay.get("of"), process_ids))
    )


def _linked_processes(
    user_id: int,
    project_id: str,
    goal_process_ids: set[str],
    known: set[str],
    run_ids: set[str],
) -> set[str]:
    """Ids of the user's processes that belong to the project, given what is known so far."""
    owned = ProcessInstanceModel.objects.filter(_ours(user_id))
    found: set[str] = set()
    for batch in _batches(goal_process_ids):
        found.update(owned.filter(id__in=batch).values_list("id", flat=True))
    for batch in _batches(known):
        found.update(owned.filter(parent_process_id__in=batch).values_list("id", flat=True))
    # ``properties`` is a CLOB: narrow with LIKE, then parse and compare exactly.
    needles = [project_id, f'"{REPLAY_KEY}"', '"source_process_id"', *sorted(run_ids)]
    for start in range(0, len(needles), _NEEDLES):
        condition = reduce(
            or_, (Q(properties__contains=n) for n in needles[start : start + _NEEDLES])
        )
        for pid, raw in owned.filter(condition).values_list("id", "properties").iterator():
            if _links_to(_properties(raw), project_id, known, run_ids):
                found.add(pid)
    return found


def _lock_processes(user_id: int, project_id: str) -> tuple[dict[str, str], set[str]]:
    """Find and row-lock the project's processes; return ``({id: state}, run_ids)``.

    Repeats until nothing new turns up, since each process found can lead to more
    (children, replays, its run's postmortem).
    """
    goals = list(
        ProjectGoalModel.objects.filter(project_id=project_id).values_list("run_id", "process_id")
    )
    run_ids = {run_id for run_id, _ in goals if run_id}
    goal_process_ids = {process_id for _, process_id in goals if process_id}
    states: dict[str, str] = {}
    while True:
        found = _linked_processes(user_id, project_id, goal_process_ids, set(states), run_ids)
        new = found - states.keys()
        if not new:
            return states, run_ids
        mentioned: set[str] = set()
        for batch in _batches(new):
            rows = ProcessInstanceModel.objects.select_for_update().filter(id__in=batch)
            for pid, state, raw in rows.values_list("id", "state", "properties"):
                states[pid] = state
                run_id = _properties(raw).get("run_id")
                if isinstance(run_id, str) and run_id:
                    mentioned.add(run_id)
        # Never take a run that another project recorded as its own.
        for batch in _batches(mentioned):
            others = ProjectGoalModel.objects.filter(run_id__in=batch)
            mentioned.difference_update(
                others.exclude(project_id=project_id).values_list("run_id", flat=True)
            )
        run_ids |= mentioned


def _refuse_if_busy(states: dict[str, str]) -> None:
    if any(state not in _IDLE_STATES for state in states.values()):
        raise ProjectBusyError(_BUSY)
    # A held process lock means the engine is still driving it, whatever its state says.
    for batch in _batches(states):
        if ProcessLockModel.objects.filter(
            process_id__in=batch, expires_at__gt=timezone.now()
        ).exists():
            raise ProjectBusyError(_BUSY)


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

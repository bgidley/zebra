"""Shared goal-queueing logic used by both the web view and the zebra CLI.

Extracted from ``web_views.run_goal_queue`` so that goals queued from the
terminal and goals queued from the web form go through one code path and are
indistinguishable in stored properties.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from zebra.core.exceptions import ZebraError
from zebra_agent.projects import ProjectArchivedError, ProjectNotFoundError

if TYPE_CHECKING:
    from zebra.core.models import ProcessInstance
    from zebra_agent.storage.interfaces import ProjectStore

logger = logging.getLogger(__name__)

#: Set only by queue_goal's own arguments and the main loop, after checking the project (#361).
_PROJECT_PROPERTIES = ("__project_id__", "project_context")


class ProjectMismatchError(ZebraError):
    """The goal names one project but follows up on a run in another."""


#: What a goal can be refused for because of its project.
PROJECT_REFUSALS = (ProjectNotFoundError, ProjectArchivedError, ProjectMismatchError)


def project_refusal_status(error: Exception) -> int:
    """HTTP status for one of ``PROJECT_REFUSALS``: 404 when not found, else 409."""
    return 404 if isinstance(error, ProjectNotFoundError) else 409


def project_refusal_message(error: Exception) -> str:
    """What to tell the user about one of ``PROJECT_REFUSALS``: fixed text, not the exception's."""
    if isinstance(error, ProjectNotFoundError):
        return "Project not found"
    if isinstance(error, ProjectArchivedError):
        return "The project is archived; restore it to run goals in it"
    return "The previous run belongs to a different project"


async def goal_project(
    projects: ProjectStore,
    user_id: int | None,
    project_id: str | None = None,
    previous_run_id: str | None = None,
) -> str | None:
    """The project a submitted goal runs in, checked before anything starts (#361).

    A goal that continues or follows up on a project run stays in that run's project.

    Args:
        projects: The project store.
        user_id: The submitting user, or None.
        project_id: The project the user chose, if any (blank counts as none).
        previous_run_id: The run this goal continues or follows up on, if any.

    Returns:
        The project id, or None for a goal in no project.

    Raises:
        ProjectNotFoundError: The project is missing or not the user's (or no user).
        ProjectArchivedError: The project is archived.
        ProjectMismatchError: The previous run belongs to a different project.
    """
    project_id = (project_id or "").strip() or None
    previous_run_id = (previous_run_id or "").strip() or None
    if project_id and user_id is None:
        raise ProjectNotFoundError()
    if previous_run_id and user_id is not None:
        previous = await projects.project_for_run(user_id, previous_run_id)
        if project_id and previous and previous != project_id:
            await projects.get_project(user_id, project_id)  # not found wins
            raise ProjectMismatchError("The previous run belongs to a different project")
        project_id = project_id or previous
    if project_id is None:
        return None
    if (await projects.get_project(user_id, project_id)).is_archived:
        raise ProjectArchivedError("The project is archived; restore it to run goals in it")
    return project_id


async def queue_goal(
    goal: str,
    *,
    model: str | None = None,
    priority: int = 3,
    deadline: str | None = None,
    user_id: int | None = None,
    identity: dict | None = None,
    previous_run_context: dict | None = None,
    continuation_comment: str | None = None,
    extra_properties: dict | None = None,
    project_id: str | None = None,
) -> ProcessInstance:
    """Queue a goal for budget-managed daemon execution.

    Creates an Agent Main Loop process in CREATED state with priority/deadline
    properties. The daemon will pick it up when budget allows.

    Args:
        goal: The goal text (must be non-empty).
        model: Model tier (low / medium / high / max) or OpenRouter slug.
        priority: 1 (highest) to 5; clamped to that range.
        deadline: ISO datetime string, or None.
        user_id: Authenticated user id, or None.
        identity: Dict with user_display_name / user_identity_id (web supplies
            this from the request; the CLI omits it).
        previous_run_context: Summary of a previous run this goal follows up on
            (F116), or None.
        continuation_comment: User comment on where the previous run got to
            and what to do next (F134); only stored with previous_run_context.
        extra_properties: Additional process properties, e.g. ``__routine__`` and
            ``requested_workflow`` for goals queued by a scheduled routine (F155).
            They never override the core goal properties, and cannot name a project.
        project_id: Project the goal runs in (#361); needs *user_id*.

    Returns:
        The created ProcessInstance (state CREATED).

    Raises:
        ValueError: If goal is empty, the Agent Main Loop workflow is missing,
            *extra_properties* names a project, or *project_id* comes without a user.
        ProjectNotFoundError: If the project is missing or someone else's.
        ProjectArchivedError: If the project is archived.
    """
    from zebra_agent.library import list_goal_workflows
    from zebra_agent.project_goals import create_goal_process
    from zebra_tasks.llm.models import normalize_model

    from zebra_agent_web.api import agent_engine, engine
    from zebra_agent_web.api.engine import get_engine

    goal = (goal or "").strip()
    if not goal:
        raise ValueError("Goal is required")
    if any(key in (extra_properties or {}) for key in _PROJECT_PROPERTIES):
        raise ValueError("extra_properties cannot name a project; pass project_id")

    resolved_model = normalize_model(model) if model else None
    priority = max(1, min(5, priority))

    await agent_engine.ensure_initialized()
    await engine.ensure_initialized()

    library = agent_engine.get_library()
    wf_engine = get_engine()

    definition = library.get_workflow("Agent Main Loop")

    available = await list_goal_workflows(library)

    identity = identity or {"user_display_name": "", "user_identity_id": ""}
    run_id = str(uuid.uuid4())
    properties = {
        "goal": goal,
        "run_id": run_id,
        "priority": priority,
        "available_workflows": available,
        "__llm_model__": resolved_model,
        "__started_at__": datetime.now(UTC).isoformat(),
        "__user_display_name__": identity.get("user_display_name", ""),
        "__user_identity_id__": identity.get("user_identity_id", ""),
        "__user_id__": user_id,
    }
    for key, value in (extra_properties or {}).items():
        properties.setdefault(key, value)
    if project_id is not None:
        properties["__project_id__"] = project_id
    if deadline:
        properties["deadline"] = deadline
    if previous_run_context:
        properties["previous_run_context"] = previous_run_context
        if continuation_comment:
            properties["continuation_comment"] = continuation_comment

    process = await create_goal_process(
        wf_engine,
        properties,
        lambda: wf_engine.create_process(definition, properties=properties),
    )
    logger.info(
        "Queued goal as process %s (priority=%d, deadline=%s)",
        process.id[:12],
        priority,
        deadline or "none",
    )
    return process

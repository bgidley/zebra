"""Create a goal's process inside its project (#361).

Every goal entry point (``AgentLoop.process_goal``, the web ``queue_goal`` helper and the
``queue_goal`` action) creates its process through :func:`create_goal_process`, so a goal
that names a project is recorded in it or not created at all.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from zebra_tasks.agent.user_context import PROJECT_ID_KEY

if TYPE_CHECKING:
    from zebra.core.engine import WorkflowEngine
    from zebra.core.models import ProcessInstance

logger = logging.getLogger(__name__)

PROJECT_STORE_KEY = "__project_store__"


async def create_goal_process(
    engine: WorkflowEngine,
    properties: dict[str, Any],
    create: Callable[[], Awaitable[ProcessInstance]],
) -> ProcessInstance:
    """Create a goal's process with *create*, recording it in its project if it has one.

    The goal is recorded before the process exists: that is where the project's owner and
    archived state are checked. *create* may itself refuse a project that is gone
    (``ProjectNotFoundError``); if the process cannot be linked afterwards, it is deleted
    before it starts.

    Args:
        engine: The workflow engine; its extras hold the project store.
        properties: The new process's properties. ``__project_id__`` puts the goal in a
            project; ``__user_id__``, ``goal`` and ``run_id`` are recorded with it.
        create: Creates the process, in CREATED state.

    Returns:
        The created process.

    Raises:
        ProjectNotFoundError: The project is missing, someone else's, or was just deleted.
        ProjectArchivedError: The project is archived.
        ValueError: The goal names a project but has no user, or there is no project store.
    """
    project_id = properties.get(PROJECT_ID_KEY)
    if project_id is None:
        return await create()

    projects = engine.extras.get(PROJECT_STORE_KEY)
    if projects is None:
        raise ValueError("A goal cannot run in a project here: there is no project store")
    user_id, run_id = properties.get("__user_id__"), properties["run_id"]
    await projects.record_goal(user_id, project_id, properties["goal"], run_id)
    process = await create()
    try:
        await projects.set_goal_process(user_id, run_id, process.id)
    except Exception:
        logger.warning("Goal %s could not be linked to its project; deleting it", run_id)
        try:
            await engine.store.delete_process(process.id)
        except Exception:  # keep the reason; load_project_context fails the goal if it starts
            logger.exception("Could not delete process %s", process.id)
        raise
    return process

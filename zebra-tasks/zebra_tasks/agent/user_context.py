"""Carry the goal submitter and project between processes (#151, #361).

The Agent Main Loop process holds who submitted the goal and which project it runs in.
Processes it creates (the executed goal workflow, tool calls, goals it queues) must carry
the same keys so user-scoped steps (knowledge, trust gate, values profile, run ownership)
still find the user, and so everything a project goal starts can be found by its project.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from zebra.storage.viewer import UNOWNED

if TYPE_CHECKING:
    from zebra.tasks.base import ExecutionContext

PROJECT_ID_KEY = "__project_id__"

#: The user's own goal, on a process whose ``goal`` has project text appended (#361).
PLAIN_GOAL_KEY = "__plain_goal__"

#: The run an ``llm_agent`` tool call created for its child process (#361).
TOOL_RUN_ID_KEY = "__tool_run_id__"

#: What project deletion follows; a workflow's own properties can never set these (#361).
RESERVED_CHILD_KEYS = frozenset({PROJECT_ID_KEY, TOOL_RUN_ID_KEY})

USER_PROPERTY_KEYS = (
    "__user_id__",
    "__user_display_name__",
    "__user_identity_id__",
    PROJECT_ID_KEY,
)


def plain_goal(goal: str, properties: dict) -> str:
    """*goal* without the project text ``execute_goal_workflow`` appended to it (#361).

    For records that outlive the project, such as the ethics audit. Text around the goal
    is kept, and a goal of the process's own is returned unchanged.
    """
    plain, annotated = properties.get(PLAIN_GOAL_KEY), properties.get("goal")
    if not plain or not annotated or not str(annotated).startswith(plain):
        return goal
    return goal.replace(annotated, plain)


def copy_user_properties(source: dict, target: dict) -> None:
    """Copy the submitter and project keys present in *source* into *target*."""
    for key in USER_PROPERTY_KEYS:
        if key in source:
            target[key] = source[key]


async def process_viewer(context: ExecutionContext) -> int:
    """The user this process works for: the viewer of its store reads (#242).

    That is its root process's user, as the store has it. A process nobody owns reads only
    what nobody owns (``UNOWNED``), never everybody's rows.
    """
    return await context.store.process_owner(context.process) or UNOWNED


async def owner_id(context: ExecutionContext) -> int | None:
    """``process_viewer`` as the ``user_id`` to store on a new row; None when nobody's."""
    return await process_viewer(context) or None


async def maintenance_scope(context: ExecutionContext) -> dict[str, int | bool]:
    """Read arguments for upkeep over every user's rows (the dream cycle, compaction).

    Only the Zebra's own processes, which carry no user, get ``system=True``. The same
    action in a user's workflow sees that user's rows, so it cannot be used to read others'.
    """
    viewer = await process_viewer(context)
    return {"system": True} if viewer == UNOWNED else {"viewer": viewer}

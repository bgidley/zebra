"""Carry the goal submitter and project between processes (#151, #361).

The Agent Main Loop process holds who submitted the goal and which project it runs in.
Processes it creates (the executed goal workflow, tool calls, goals it queues) must carry
the same keys so user-scoped steps (knowledge, trust gate, values profile, run ownership)
still find the user, and so everything a project goal starts can be found by its project.
"""

from __future__ import annotations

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

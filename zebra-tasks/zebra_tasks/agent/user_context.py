"""Carry the goal submitter and project between processes (#151, #361).

The Agent Main Loop process holds who submitted the goal and which project it runs in.
Processes it creates (the executed goal workflow, tool calls, goals it queues) must carry
the same keys so user-scoped steps (knowledge, trust gate, values profile, run ownership)
still find the user, and so everything a project goal starts can be found by its project.
"""

from __future__ import annotations

PROJECT_ID_KEY = "__project_id__"

USER_PROPERTY_KEYS = (
    "__user_id__",
    "__user_display_name__",
    "__user_identity_id__",
    PROJECT_ID_KEY,
)


def copy_user_properties(source: dict, target: dict) -> None:
    """Copy the submitter and project keys present in *source* into *target*."""
    for key in USER_PROPERTY_KEYS:
        if key in source:
            target[key] = source[key]

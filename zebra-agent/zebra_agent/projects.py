"""Projects: a user's workspace with a topic, instructions, notes and goals (#361).

Dataclasses, errors and limits, plus the input checks every ``ProjectStore`` shares so all
backends accept and refuse exactly the same things. The store interface is
``zebra_agent.storage.interfaces.ProjectStore``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from zebra.core.exceptions import ZebraError

MAX_NAME_CHARS = 200
MAX_TOPIC_CHARS = 2_000
MAX_INSTRUCTIONS_CHARS = 8_000
MAX_NOTE_TITLE_CHARS = 200
#: All of a project's notes together, titles included: every note goes into the prompts.
MAX_NOTES_CHARS = 20_000

SOURCE_USER = "user"
SOURCE_GOAL = "goal"
DOCUMENT_SOURCES = (SOURCE_USER, SOURCE_GOAL)


class ProjectNotFoundError(ZebraError):
    """The project does not exist or belongs to someone else.

    Both cases raise the same error with the same message, so existence does not leak.
    Also raised for a missing note (``update_document``) or goal (``set_goal_process``).
    """

    def __init__(self, message: str = "Project not found") -> None:
        super().__init__(message)


class ProjectArchivedError(ZebraError):
    """The project is archived, so no goal can start in it."""


class ProjectLimitError(ValueError):
    """A project text is over its size limit. The message names the limit."""


class ProjectBusyError(ZebraError):
    """The project cannot be deleted while one of its goals is executing or waiting."""


def _to_dict(item: Any) -> dict[str, Any]:
    """The dataclass as a JSON-serialisable dict (datetimes in ISO format)."""
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in asdict(item).items()}


@dataclass(frozen=True)
class Project:
    """A user's project. ``archived_at`` is None while it is active."""

    id: str
    user_id: int
    name: str
    topic: str
    instructions: str
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @property
    def is_archived(self) -> bool:
        """True when the project is archived (hidden from lists, refuses new goals)."""
        return self.archived_at is not None

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serialisable dictionary."""
        return _to_dict(self)


@dataclass(frozen=True)
class ProjectDocument:
    """A note in a project. ``source`` is ``user`` or ``goal``."""

    id: str
    project_id: str
    user_id: int
    title: str
    text: str
    source: str
    created_at: datetime
    updated_at: datetime

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serialisable dictionary."""
        return _to_dict(self)


@dataclass(frozen=True)
class ProjectGoal:
    """A goal run in a project. ``process_id`` is None until ``set_goal_process()``."""

    id: str
    project_id: str
    user_id: int
    goal: str
    run_id: str
    process_id: str | None
    created_at: datetime

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serialisable dictionary."""
        return _to_dict(self)


# Input checks shared by every ProjectStore implementation.


def require_user(user_id: int | None) -> int:
    """Return ``user_id``; a None user raises ``ValueError`` (fail closed)."""
    if user_id is None:
        raise ValueError("user_id is required for projects")
    return user_id


def plain_text(value: str | None) -> str:
    """``value`` without NUL characters, which PostgreSQL refuses; None becomes ``""``."""
    return (value or "").replace("\x00", "")


def _limited(value: str | None, limit: int, label: str) -> str:
    text = plain_text(value)
    if len(text) > limit:
        raise ProjectLimitError(
            f"{label} is limited to {limit:,} characters; this has {len(text):,}"
        )
    return text


def clean_name(value: str | None) -> str:
    """The trimmed project name; blank raises ``ValueError``."""
    name = _limited(plain_text(value).strip(), MAX_NAME_CHARS, "The project name")
    if not name:
        raise ValueError("A project needs a name")
    return name


def clean_topic(value: str | None) -> str:
    """The topic, checked against its limit."""
    return _limited(value, MAX_TOPIC_CHARS, "The project topic")


def clean_instructions(value: str | None) -> str:
    """The instructions, checked against their limit."""
    return _limited(value, MAX_INSTRUCTIONS_CHARS, "The project instructions")


def clean_title(value: str | None) -> str:
    """The trimmed note title, checked against its limit. May be empty."""
    return _limited(plain_text(value).strip(), MAX_NOTE_TITLE_CHARS, "A note title")


def check_source(source: str) -> str:
    """Return ``source``; anything but ``user`` or ``goal`` raises ``ValueError``."""
    if source not in DOCUMENT_SOURCES:
        raise ValueError(f"source must be one of {DOCUMENT_SOURCES}, got {source!r}")
    return source


def require_run_id(run_id: str | None) -> str:
    """Return ``run_id``; empty raises ``ValueError`` (Oracle would store it as NULL)."""
    if not run_id:
        raise ValueError("run_id is required to record a project goal")
    return run_id


def duplicate_run_error() -> ValueError:
    """The error for a ``run_id`` that is already recorded in some project."""
    return ValueError("This run is already recorded in a project")


def notes_chars(notes: Iterable[tuple[str, str]]) -> int:
    """Characters the ``(title, text)`` notes count for against ``MAX_NOTES_CHARS``."""
    return sum(len(title) + len(text) for title, text in notes)


def check_notes_total(notes: Iterable[tuple[str, str]]) -> None:
    """Raise ``ProjectLimitError`` when the notes together are over ``MAX_NOTES_CHARS``."""
    total = notes_chars(notes)
    if total > MAX_NOTES_CHARS:
        raise ProjectLimitError(
            f"A project's notes are limited to {MAX_NOTES_CHARS:,} characters in total, "
            f"titles included; this would make {total:,}"
        )


__all__ = [
    "DOCUMENT_SOURCES",
    "MAX_INSTRUCTIONS_CHARS",
    "MAX_NAME_CHARS",
    "MAX_NOTES_CHARS",
    "MAX_NOTE_TITLE_CHARS",
    "MAX_TOPIC_CHARS",
    "SOURCE_GOAL",
    "SOURCE_USER",
    "Project",
    "ProjectArchivedError",
    "ProjectBusyError",
    "ProjectDocument",
    "ProjectGoal",
    "ProjectLimitError",
    "ProjectNotFoundError",
    "notes_chars",
]

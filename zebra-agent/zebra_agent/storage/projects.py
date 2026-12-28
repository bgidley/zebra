"""In-memory implementation of ProjectStore (#361)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime

from zebra_agent.projects import (
    Project,
    ProjectArchivedError,
    ProjectDocument,
    ProjectGoal,
    ProjectNotFoundError,
    check_notes_total,
    check_source,
    clean_instructions,
    clean_name,
    clean_title,
    clean_topic,
    duplicate_run_error,
    plain_text,
    require_run_id,
    require_user,
)
from zebra_agent.storage.interfaces import ProjectStore

logger = logging.getLogger(__name__)


class InMemoryProjectStore(ProjectStore):
    """ProjectStore kept in dicts, lost on exit: for tests and the standalone CLI.

    No method awaits between reading and writing, so each one is atomic on its event loop.
    """

    def __init__(self) -> None:
        # Insertion order is creation order.
        self._projects: dict[str, Project] = {}
        self._documents: dict[str, ProjectDocument] = {}
        self._goals: dict[str, ProjectGoal] = {}  # keyed by run_id

    async def initialize(self) -> None:
        logger.info("InMemoryProjectStore initialized")

    async def close(self) -> None:
        """No resources to release."""

    def _owned(self, user_id: int | None, project_id: str) -> Project:
        project = self._projects.get(project_id)
        if project is None or project.user_id != require_user(user_id):
            raise ProjectNotFoundError()
        return project

    def _notes(self, project_id: str) -> list[ProjectDocument]:
        return [d for d in self._documents.values() if d.project_id == project_id]

    async def create_project(
        self, user_id: int, name: str, topic: str = "", instructions: str = ""
    ) -> Project:
        require_user(user_id)
        now = datetime.now(UTC)
        project = Project(
            id=str(uuid.uuid4()),
            user_id=user_id,
            name=clean_name(name),
            topic=clean_topic(topic),
            instructions=clean_instructions(instructions),
            archived_at=None,
            created_at=now,
            updated_at=now,
        )
        self._projects[project.id] = project
        return project

    async def get_project(self, user_id: int, project_id: str) -> Project:
        require_user(user_id)
        return self._owned(user_id, project_id)

    async def list_projects(self, user_id: int, include_archived: bool = False) -> list[Project]:
        require_user(user_id)
        return [
            p
            for p in reversed(self._projects.values())
            if p.user_id == user_id and (include_archived or not p.is_archived)
        ]

    async def update_project(
        self,
        user_id: int,
        project_id: str,
        *,
        name: str | None = None,
        topic: str | None = None,
        instructions: str | None = None,
    ) -> Project:
        require_user(user_id)
        project = self._owned(user_id, project_id)
        changes: dict[str, str] = {}
        if name is not None:
            changes["name"] = clean_name(name)
        if topic is not None:
            changes["topic"] = clean_topic(topic)
        if instructions is not None:
            changes["instructions"] = clean_instructions(instructions)
        if changes:
            project = replace(project, **changes, updated_at=datetime.now(UTC))
            self._projects[project_id] = project
        return project

    async def set_archived(self, user_id: int, project_id: str, archived: bool) -> Project:
        require_user(user_id)
        project = self._owned(user_id, project_id)
        if project.is_archived != archived:
            now = datetime.now(UTC)
            project = replace(project, archived_at=now if archived else None, updated_at=now)
            self._projects[project_id] = project
        return project

    async def add_document(
        self, user_id: int, project_id: str, title: str, text: str, source: str = "user"
    ) -> ProjectDocument:
        require_user(user_id)
        self._owned(user_id, project_id)
        now = datetime.now(UTC)
        document = ProjectDocument(
            id=str(uuid.uuid4()),
            project_id=project_id,
            user_id=user_id,
            title=clean_title(title),
            text=plain_text(text),
            source=check_source(source),
            created_at=now,
            updated_at=now,
        )
        check_notes_total((d.title, d.text) for d in [*self._notes(project_id), document])
        self._documents[document.id] = document
        return document

    async def update_document(
        self,
        user_id: int,
        project_id: str,
        document_id: str,
        *,
        title: str | None = None,
        text: str | None = None,
    ) -> ProjectDocument:
        require_user(user_id)
        self._owned(user_id, project_id)
        document = self._documents.get(document_id)
        if document is None or document.project_id != project_id:
            raise ProjectNotFoundError("Note not found")
        if title is None and text is None:
            return document
        document = replace(
            document,
            title=document.title if title is None else clean_title(title),
            text=document.text if text is None else plain_text(text),
            updated_at=datetime.now(UTC),
        )
        others = [d for d in self._notes(project_id) if d.id != document_id]
        check_notes_total((d.title, d.text) for d in [*others, document])
        self._documents[document_id] = document
        return document

    async def delete_document(self, user_id: int, project_id: str, document_id: str) -> bool:
        require_user(user_id)
        self._owned(user_id, project_id)
        document = self._documents.get(document_id)
        if document is None or document.project_id != project_id:
            return False
        del self._documents[document_id]
        return True

    async def list_documents(self, user_id: int, project_id: str) -> list[ProjectDocument]:
        require_user(user_id)
        self._owned(user_id, project_id)
        return self._notes(project_id)

    async def record_goal(
        self, user_id: int, project_id: str, goal: str, run_id: str
    ) -> ProjectGoal:
        require_user(user_id)
        project = self._owned(user_id, project_id)
        if project.is_archived:
            raise ProjectArchivedError("The project is archived; restore it to run goals in it")
        if require_run_id(run_id) in self._goals:
            raise duplicate_run_error()
        record = ProjectGoal(
            id=str(uuid.uuid4()),
            project_id=project_id,
            user_id=user_id,
            goal=plain_text(goal),
            run_id=run_id,
            process_id=None,
            created_at=datetime.now(UTC),
        )
        self._goals[run_id] = record
        return record

    async def set_goal_process(self, user_id: int, run_id: str, process_id: str) -> None:
        require_user(user_id)
        record = self._goals.get(run_id)
        if record is None or record.user_id != user_id:
            raise ProjectNotFoundError("Project goal not found")
        self._goals[run_id] = replace(record, process_id=process_id)

    async def list_goals(self, user_id: int, project_id: str) -> list[ProjectGoal]:
        require_user(user_id)
        self._owned(user_id, project_id)
        return [g for g in reversed(self._goals.values()) if g.project_id == project_id]

    async def project_for_run(self, user_id: int, run_id: str) -> str | None:
        require_user(user_id)
        record = self._goals.get(run_id)
        return record.project_id if record and record.user_id == user_id else None

    async def delete_project(self, user_id: int, project_id: str) -> dict[str, int]:
        """Remove the project's own rows only: this store knows no runs or processes."""
        require_user(user_id)
        self._owned(user_id, project_id)
        documents = [d.id for d in self._notes(project_id)]
        goals = [g.run_id for g in self._goals.values() if g.project_id == project_id]
        for document_id in documents:
            del self._documents[document_id]
        for run_id in goals:
            del self._goals[run_id]
        del self._projects[project_id]
        return {"projects": 1, "documents": len(documents), "goals": len(goals)}

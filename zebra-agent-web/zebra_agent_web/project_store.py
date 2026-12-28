"""``DjangoProjectStore``: projects, their notes and their goals over the Django ORM (#361).

Behaves exactly like ``InMemoryProjectStore``; ``tests/unit/test_project_store.py`` runs the
same tests against both. Every write inside a project first locks its row, so two concurrent
note additions cannot both pass the total cap. SQLite has no row locks: there the second
writer fails instead of going over.

ORM calls are ``sync_to_async(thread_sensitive=False)``: goals outlive the request that
started them (#123).
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from asgiref.sync import sync_to_async
from django.db import IntegrityError, transaction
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

from zebra_agent_web.api.models import ProjectDocumentModel, ProjectGoalModel, ProjectModel
from zebra_agent_web.locking import first_for_update
from zebra_agent_web.project_deletion import delete_project_data

logger = logging.getLogger(__name__)


# Oracle stores "" as NULL, hence the ``or ""`` on every text that may be empty.


def _project(row: ProjectModel) -> Project:
    return Project(
        id=row.id,
        user_id=row.user_id,
        name=row.name,
        topic=row.topic or "",
        instructions=row.instructions or "",
        archived_at=row.archived_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _document(row: ProjectDocumentModel) -> ProjectDocument:
    return ProjectDocument(
        id=row.id,
        project_id=row.project_id,
        user_id=row.user_id,
        title=row.title or "",
        text=row.text or "",
        source=row.source,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _goal(row: ProjectGoalModel) -> ProjectGoal:
    return ProjectGoal(
        id=row.id,
        project_id=row.project_id,
        user_id=row.user_id,
        goal=row.goal or "",
        run_id=row.run_id,
        process_id=row.process_id or None,
        created_at=row.created_at,
    )


def _owned(user_id: int, project_id: str) -> ProjectModel:
    """The user's project row, or ``ProjectNotFoundError`` (missing and not theirs alike)."""
    row = ProjectModel.objects.filter(id=project_id, user_id=user_id).first()
    if row is None:
        raise ProjectNotFoundError()
    return row


def _lock_owned(user_id: int, project_id: str) -> ProjectModel:
    """Like ``_owned``, holding the row lock until the surrounding transaction ends."""
    row = first_for_update(ProjectModel.objects.filter(id=project_id, user_id=user_id))
    if row is None:
        raise ProjectNotFoundError()
    return row


def _other_notes(project_id: str, document_id: str | None = None) -> list[tuple[str, str]]:
    """``(title, text)`` of the project's notes, except ``document_id``."""
    rows = ProjectDocumentModel.objects.filter(project_id=project_id)
    return [
        (title or "", text or "")
        for pk, title, text in rows.values_list("id", "title", "text")
        if pk != document_id
    ]


class DjangoProjectStore(ProjectStore):
    """``ProjectStore`` over ``ProjectModel``, ``ProjectDocumentModel``, ``ProjectGoalModel``."""

    async def initialize(self) -> None:
        logger.info("DjangoProjectStore initialized")

    async def close(self) -> None:
        """Django manages its own connections."""

    @sync_to_async(thread_sensitive=False)
    def create_project(
        self, user_id: int, name: str, topic: str = "", instructions: str = ""
    ) -> Project:
        require_user(user_id)
        now = datetime.now(UTC)
        row = ProjectModel.objects.create(
            id=str(uuid.uuid4()),
            user_id=user_id,
            name=clean_name(name),
            topic=clean_topic(topic),
            instructions=clean_instructions(instructions),
            created_at=now,
            updated_at=now,
        )
        return _project(row)

    @sync_to_async(thread_sensitive=False)
    def get_project(self, user_id: int, project_id: str) -> Project:
        require_user(user_id)
        return _project(_owned(user_id, project_id))

    @sync_to_async(thread_sensitive=False)
    def list_projects(self, user_id: int, include_archived: bool = False) -> list[Project]:
        require_user(user_id)
        rows = ProjectModel.objects.filter(user_id=user_id)
        if not include_archived:
            rows = rows.filter(archived_at__isnull=True)
        return [_project(r) for r in rows.order_by("-created_at", "-id")]

    @sync_to_async(thread_sensitive=False)
    def update_project(
        self,
        user_id: int,
        project_id: str,
        *,
        name: str | None = None,
        topic: str | None = None,
        instructions: str | None = None,
    ) -> Project:
        require_user(user_id)
        with transaction.atomic():
            row = _lock_owned(user_id, project_id)
            fields = []
            if name is not None:
                row.name = clean_name(name)
                fields.append("name")
            if topic is not None:
                row.topic = clean_topic(topic)
                fields.append("topic")
            if instructions is not None:
                row.instructions = clean_instructions(instructions)
                fields.append("instructions")
            if fields:
                row.updated_at = datetime.now(UTC)
                row.save(update_fields=[*fields, "updated_at"])
        return _project(row)

    @sync_to_async(thread_sensitive=False)
    def set_archived(self, user_id: int, project_id: str, archived: bool) -> Project:
        require_user(user_id)
        with transaction.atomic():
            row = _lock_owned(user_id, project_id)
            if (row.archived_at is not None) != archived:
                row.updated_at = datetime.now(UTC)
                row.archived_at = row.updated_at if archived else None
                row.save(update_fields=["archived_at", "updated_at"])
        return _project(row)

    @sync_to_async(thread_sensitive=False)
    def add_document(
        self, user_id: int, project_id: str, title: str, text: str, source: str = "user"
    ) -> ProjectDocument:
        require_user(user_id)
        with transaction.atomic():
            _lock_owned(user_id, project_id)
            now = datetime.now(UTC)
            row = ProjectDocumentModel(
                id=str(uuid.uuid4()),
                project_id=project_id,
                user_id=user_id,
                title=clean_title(title),
                text=plain_text(text),
                source=check_source(source),
                created_at=now,
                updated_at=now,
            )
            check_notes_total([*_other_notes(project_id), (row.title, row.text)])
            row.save(force_insert=True)
        return _document(row)

    @sync_to_async(thread_sensitive=False)
    def update_document(
        self,
        user_id: int,
        project_id: str,
        document_id: str,
        *,
        title: str | None = None,
        text: str | None = None,
    ) -> ProjectDocument:
        require_user(user_id)
        with transaction.atomic():
            _lock_owned(user_id, project_id)
            row = ProjectDocumentModel.objects.filter(id=document_id, project_id=project_id).first()
            if row is None:
                raise ProjectNotFoundError("Note not found")
            if title is None and text is None:
                return _document(row)
            row.title = (row.title or "") if title is None else clean_title(title)
            row.text = (row.text or "") if text is None else plain_text(text)
            check_notes_total([*_other_notes(project_id, document_id), (row.title, row.text)])
            row.updated_at = datetime.now(UTC)
            row.save(update_fields=["title", "text", "updated_at"])
        return _document(row)

    @sync_to_async(thread_sensitive=False)
    def delete_document(self, user_id: int, project_id: str, document_id: str) -> bool:
        require_user(user_id)
        with transaction.atomic():
            _lock_owned(user_id, project_id)
            deleted, _ = ProjectDocumentModel.objects.filter(
                id=document_id, project_id=project_id
            ).delete()
        return deleted > 0

    @sync_to_async(thread_sensitive=False)
    def list_documents(self, user_id: int, project_id: str) -> list[ProjectDocument]:
        require_user(user_id)
        _owned(user_id, project_id)
        rows = ProjectDocumentModel.objects.filter(project_id=project_id)
        return [_document(r) for r in rows.order_by("created_at", "id")]

    @sync_to_async(thread_sensitive=False)
    def record_goal(self, user_id: int, project_id: str, goal: str, run_id: str) -> ProjectGoal:
        require_user(user_id)
        with transaction.atomic():
            project = _lock_owned(user_id, project_id)
            if project.archived_at is not None:
                raise ProjectArchivedError("The project is archived; restore it to run goals in it")
            require_run_id(run_id)
            if ProjectGoalModel.objects.filter(run_id=run_id).exists():
                raise duplicate_run_error()
            try:
                with transaction.atomic():
                    row = ProjectGoalModel.objects.create(
                        id=str(uuid.uuid4()),
                        project_id=project_id,
                        user_id=user_id,
                        goal=plain_text(goal),
                        run_id=run_id,
                        created_at=datetime.now(UTC),
                    )
            except IntegrityError as e:  # recorded in another project meanwhile
                raise duplicate_run_error() from e
        return _goal(row)

    @sync_to_async(thread_sensitive=False)
    def set_goal_process(self, user_id: int, run_id: str, process_id: str) -> None:
        require_user(user_id)
        updated = ProjectGoalModel.objects.filter(run_id=run_id, user_id=user_id).update(
            process_id=process_id
        )
        if not updated:
            raise ProjectNotFoundError("Project goal not found")

    @sync_to_async(thread_sensitive=False)
    def list_goals(self, user_id: int, project_id: str) -> list[ProjectGoal]:
        require_user(user_id)
        _owned(user_id, project_id)
        rows = ProjectGoalModel.objects.filter(project_id=project_id)
        return [_goal(r) for r in rows.order_by("-created_at", "-id")]

    @sync_to_async(thread_sensitive=False)
    def project_for_run(self, user_id: int, run_id: str) -> str | None:
        require_user(user_id)
        rows = ProjectGoalModel.objects.filter(run_id=run_id, user_id=user_id)
        return rows.values_list("project_id", flat=True).first()

    @sync_to_async(thread_sensitive=False)
    def delete_project(self, user_id: int, project_id: str) -> dict[str, int]:
        require_user(user_id)
        with transaction.atomic():
            _lock_owned(user_id, project_id)
            counts = delete_project_data(user_id, project_id)
        logger.info("Deleted project %s of user %s: %s", project_id, user_id, counts)
        return counts

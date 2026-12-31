"""Django ORM implementation of the Zebra StateStore interface.

This module provides a Django-based storage backend for the Zebra workflow engine,
handling all persistence through Django's ORM which transparently manages Oracle
CLOB fields and other database-specific concerns.
"""

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from asgiref.sync import sync_to_async
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone as django_timezone
from zebra.core.exceptions import SerializationError
from zebra.core.models import (
    FlowOfExecution,
    ProcessDefinition,
    ProcessEvent,
    ProcessEventKind,
    ProcessInstance,
    ProcessState,
    TaskInstance,
    TaskState,
)
from zebra.storage.base import MAX_ANCESTORS, StateStore
from zebra.storage.viewer import as_viewer
from zebra_agent.projects import ProjectNotFoundError

from zebra_agent_web.locking import first_for_update
from zebra_agent_web.middleware import _current_user_id_var, get_current_user_id
from zebra_agent_web.scoping import may_see, resolve_viewer, visible_to

from .api.models import (
    FlowOfExecutionModel,
    ProcessDefinitionModel,
    ProcessEventModel,
    ProcessInstanceModel,
    ProcessLockModel,
    ProjectModel,
    TaskInstanceModel,
)


def _serialize_json(data: Any, context: str) -> str:
    """Serialize data to JSON, raising SerializationError on failure.

    Args:
        data: The data to serialize.
        context: Description for error messages (e.g., "process 'abc123' properties").

    Raises:
        SerializationError: If the data is not JSON-serializable.
    """
    try:
        return json.dumps(data)
    except (TypeError, ValueError) as e:
        raise SerializationError(
            f"Failed to serialize {context}: {e}. "
            f"All property values must be JSON-serializable "
            f"(strings, numbers, booleans, lists, dicts, and None)."
        ) from e


logger = logging.getLogger(__name__)


def root_user_id(process_id: str) -> int | None:
    """The user of a process's root process, who owns the whole tree (#370; sync ORM).

    None when the root has no user or the process does not exist.
    """
    user_id: int | None = None
    current: str | None = process_id
    for _ in range(MAX_ANCESTORS):
        row = (
            ProcessInstanceModel.objects.filter(id=current)
            .values_list("parent_process_id", "user_id")
            .first()
        )
        if row is None:
            break
        current, user_id = row
        if not current:
            break
    return user_id


def _may_see_process(process_id: str, viewer: int | None) -> bool:
    return viewer is None or may_see(root_user_id(process_id), viewer)


def _visible_tasks(state: TaskState, viewer: int | None) -> QuerySet[TaskInstanceModel]:
    """Tasks in *state* of the processes *viewer* may see."""
    tasks = TaskInstanceModel.objects.filter(state=state.value)
    if viewer is None:
        return tasks
    processes = visible_to(ProcessInstanceModel.objects.all(), viewer)
    return tasks.filter(process_id__in=processes.values("id"))


class DjangoStore(StateStore):
    """Django ORM implementation of the Zebra StateStore interface.

    Uses Django's ORM to handle database operations, which transparently
    manages Oracle CLOB fields via TextField.
    """

    def __init__(self):
        """Initialize the Django store."""
        self._initialized = False

    async def initialize(self) -> None:
        """Initialize the store. Django handles schema via migrations."""
        self._initialized = True
        logger.info("DjangoStore initialized")

    async def close(self) -> None:
        """Close the store. Django manages connections automatically."""
        pass

    # =========================================================================
    # Process Definition Operations
    # =========================================================================

    async def save_definition(self, definition: ProcessDefinition) -> None:
        """Save or update a process definition."""

        @sync_to_async(thread_sensitive=False)
        def _save():
            ProcessDefinitionModel.objects.update_or_create(
                id=definition.id,
                defaults={
                    "name": definition.name,
                    "version": definition.version,
                    "data": definition.model_dump_json(),
                },
            )

        await _save()

    async def load_definition(self, definition_id: str) -> ProcessDefinition | None:
        """Load a process definition by ID."""

        @sync_to_async(thread_sensitive=False)
        def _load():
            try:
                model = ProcessDefinitionModel.objects.get(id=definition_id)
                return ProcessDefinition.model_validate_json(model.data)
            except ProcessDefinitionModel.DoesNotExist:
                return None

        return await _load()

    async def list_definitions(self) -> list[ProcessDefinition]:
        """List all available process definitions."""

        @sync_to_async(thread_sensitive=False)
        def _list():
            models = ProcessDefinitionModel.objects.all().order_by("-updated_at")
            return [ProcessDefinition.model_validate_json(m.data) for m in models]

        return await _list()

    async def delete_definition(self, definition_id: str) -> bool:
        """Delete a process definition."""

        @sync_to_async(thread_sensitive=False)
        def _delete():
            deleted, _ = ProcessDefinitionModel.objects.filter(id=definition_id).delete()
            return deleted > 0

        return await _delete()

    # =========================================================================
    # Process Instance Operations
    # =========================================================================

    async def save_process(self, process: ProcessInstance) -> None:
        """Save or update a process instance.

        A project's process (``__project_id__``) is saved under the project's row lock,
        which ``delete_project`` holds, and is never created once the project is gone
        (#361).

        Raises:
            ProjectNotFoundError: A new or deleted process of a project that does not exist.
        """

        @sync_to_async(thread_sensitive=False)
        def _save():
            props = process.properties or {}
            project_id = props.get("__project_id__") or None
            defaults = {
                "definition_id": process.definition_id,
                "state": process.state.value,
                "properties": _serialize_json(
                    process.properties, f"process '{process.id}' properties"
                ),
                "parent_process_id": process.parent_process_id,
                "parent_task_id": process.parent_task_id,
                "created_at": process.created_at,
                "updated_at": process.updated_at,
                "completed_at": process.completed_at,
                "project_id": project_id,
            }
            # Whose it is, is decided once, when it is created: a later save by the daemon or
            # in another user's request must not change it (#370, #242).
            if process.parent_process_id:
                owner = root_user_id(process.parent_process_id)
            else:
                owner = as_viewer(props.get("__user_id__")) or get_current_user_id()
            on_create = {**defaults, "user_id": owner}
            if not project_id:
                ProcessInstanceModel.objects.update_or_create(
                    id=process.id, defaults=defaults, create_defaults=on_create
                )
                return
            with transaction.atomic():
                # Without this, a daemon holding a deleted goal in memory would write it back.
                project = first_for_update(ProjectModel.objects.filter(id=project_id))
                if (
                    project is None
                    and not ProcessInstanceModel.objects.filter(id=process.id).exists()
                ):
                    raise ProjectNotFoundError()
                ProcessInstanceModel.objects.update_or_create(
                    id=process.id, defaults=defaults, create_defaults=on_create
                )

        await _save()

    async def load_process(
        self, process_id: str, *, viewer: int | None = None, system: bool = False
    ) -> ProcessInstance | None:
        """Load a process instance by ID."""
        viewer = resolve_viewer(viewer, system, "store.load_process")

        @sync_to_async(thread_sensitive=False)
        def _load():
            try:
                model = ProcessInstanceModel.objects.get(id=process_id)
                if not _may_see_process(model.id, viewer):
                    return None
                return self._model_to_process(model)
            except ProcessInstanceModel.DoesNotExist:
                return None

        return await _load()

    async def list_processes(
        self,
        definition_id: str | None = None,
        include_completed: bool = False,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> list[ProcessInstance]:
        """List the viewer's process instances."""
        viewer = resolve_viewer(viewer, system, "store.list_processes")

        @sync_to_async(thread_sensitive=False)
        def _list():
            queryset = ProcessInstanceModel.objects.all()

            queryset = visible_to(queryset, viewer)

            if definition_id:
                queryset = queryset.filter(definition_id=definition_id)

            if not include_completed:
                queryset = queryset.exclude(
                    state__in=[ProcessState.COMPLETE.value, ProcessState.FAILED.value]
                )

            queryset = queryset.order_by("-created_at")
            return [self._model_to_process(m) for m in queryset]

        return await _list()

    async def delete_process(self, process_id: str) -> bool:
        """Delete a process instance and all related data."""

        @sync_to_async(thread_sensitive=False)
        def _delete():
            with transaction.atomic():
                # Delete related tasks and FOEs first
                TaskInstanceModel.objects.filter(process_id=process_id).delete()
                FlowOfExecutionModel.objects.filter(process_id=process_id).delete()
                ProcessLockModel.objects.filter(process_id=process_id).delete()
                ProcessEventModel.objects.filter(process_id=process_id).delete()
                deleted, _ = ProcessInstanceModel.objects.filter(id=process_id).delete()
                return deleted > 0

        return await _delete()

    async def count_processes_by_state(
        self, state: ProcessState, *, viewer: int | None = None, system: bool = False
    ) -> int:
        """Return the number of processes in a given state."""
        viewer = resolve_viewer(viewer, system, "store.count_processes_by_state")

        @sync_to_async(thread_sensitive=False)
        def _count():
            qs = ProcessInstanceModel.objects.filter(state=state.value)
            qs = visible_to(qs, viewer)
            return qs.count()

        return await _count()

    async def get_running_processes(
        self, *, viewer: int | None = None, system: bool = False
    ) -> list[ProcessInstance]:
        """Get all processes in RUNNING state."""
        viewer = resolve_viewer(viewer, system, "store.get_running_processes")

        @sync_to_async(thread_sensitive=False)
        def _get():
            qs = ProcessInstanceModel.objects.filter(state=ProcessState.RUNNING.value)
            qs = visible_to(qs, viewer)
            qs = qs.order_by("-created_at")
            return [self._model_to_process(m) for m in qs]

        return await _get()

    async def get_processes_by_state(
        self,
        state: ProcessState,
        exclude_children: bool = False,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> list[ProcessInstance]:
        """Get processes in a specific state."""
        viewer = resolve_viewer(viewer, system, "store.get_processes_by_state")

        @sync_to_async(thread_sensitive=False)
        def _get():
            qs = ProcessInstanceModel.objects.filter(state=state.value)
            qs = visible_to(qs, viewer)
            if exclude_children:
                qs = qs.filter(parent_process_id__isnull=True)
            qs = qs.order_by("created_at")
            return [self._model_to_process(m) for m in qs]

        return await _get()

    async def list_child_processes(
        self, parent_process_id: str, *, viewer: int | None = None, system: bool = False
    ) -> list[ProcessInstance]:
        """Get the direct subflows of a process.

        Children belong to whoever owns the parent, whatever user they carry.
        """
        viewer = resolve_viewer(viewer, system, "store.list_child_processes")

        @sync_to_async(thread_sensitive=False)
        def _get():
            if not _may_see_process(parent_process_id, viewer):
                return []
            qs = ProcessInstanceModel.objects.filter(parent_process_id=parent_process_id)
            return [self._model_to_process(m) for m in qs.order_by("created_at")]

        return await _get()

    async def process_owner(self, process: ProcessInstance) -> int | None:
        """The user of the process's root process (the stored column, not the property)."""
        return await sync_to_async(root_user_id, thread_sensitive=False)(process.id)

    @asynccontextmanager
    async def acting_for(self, process: ProcessInstance) -> AsyncIterator[None]:
        """Make the process's owner the current user, whoever's request this is (#381)."""
        token = _current_user_id_var.set(await self.process_owner(process))
        try:
            yield
        finally:
            _current_user_id_var.reset(token)

    def _model_to_process(self, model: ProcessInstanceModel) -> ProcessInstance:
        """Convert Django model to ProcessInstance."""
        properties = json.loads(model.properties) if model.properties else {}
        return ProcessInstance(
            id=model.id,
            definition_id=model.definition_id,
            state=ProcessState(model.state),
            properties=properties,
            parent_process_id=model.parent_process_id,
            parent_task_id=model.parent_task_id,
            created_at=model.created_at,
            updated_at=model.updated_at,
            completed_at=model.completed_at,
        )

    # =========================================================================
    # Task Instance Operations
    # =========================================================================

    async def save_task(self, task: TaskInstance) -> None:
        """Save or update a task instance."""

        @sync_to_async(thread_sensitive=False)
        def _save():
            result_json = (
                _serialize_json(task.result, f"task '{task.id}' result")
                if task.result is not None
                else None
            )

            # Inherit user_id from parent process
            try:
                parent = ProcessInstanceModel.objects.get(id=task.process_id)
                user_id = parent.user_id
            except ProcessInstanceModel.DoesNotExist:
                user_id = get_current_user_id()

            TaskInstanceModel.objects.update_or_create(
                id=task.id,
                defaults={
                    "process_id": task.process_id,
                    "task_definition_id": task.task_definition_id,
                    "state": task.state.value,
                    "foe_id": task.foe_id,
                    "properties": _serialize_json(task.properties, f"task '{task.id}' properties"),
                    "result": result_json,
                    "error": task.error,
                    "execution_attempt": task.execution_attempt,
                    "created_at": task.created_at,
                    "updated_at": task.updated_at,
                    "completed_at": task.completed_at,
                    "user_id": user_id,
                },
            )

        await _save()

    async def load_task(
        self, task_id: str, *, viewer: int | None = None, system: bool = False
    ) -> TaskInstance | None:
        """Load a task instance by ID."""
        viewer = resolve_viewer(viewer, system, "store.load_task")

        @sync_to_async(thread_sensitive=False)
        def _load():
            try:
                model = TaskInstanceModel.objects.get(id=task_id)
                if not _may_see_process(model.process_id, viewer):
                    return None
                return self._model_to_task(model)
            except TaskInstanceModel.DoesNotExist:
                return None

        return await _load()

    async def load_tasks_for_process(
        self, process_id: str, *, viewer: int | None = None, system: bool = False
    ) -> list[TaskInstance]:
        """Load all task instances for a process."""
        viewer = resolve_viewer(viewer, system, "store.load_tasks_for_process")

        @sync_to_async(thread_sensitive=False)
        def _load():
            if not _may_see_process(process_id, viewer):
                return []
            models = TaskInstanceModel.objects.filter(process_id=process_id).order_by("created_at")
            return [self._model_to_task(m) for m in models]

        return await _load()

    async def delete_task(self, task_id: str) -> bool:
        """Delete a task instance."""

        @sync_to_async(thread_sensitive=False)
        def _delete():
            deleted, _ = TaskInstanceModel.objects.filter(id=task_id).delete()
            return deleted > 0

        return await _delete()

    async def get_ready_tasks(
        self, *, viewer: int | None = None, system: bool = False
    ) -> list[TaskInstance]:
        """Get all tasks in READY state across all processes."""
        viewer = resolve_viewer(viewer, system, "store.get_ready_tasks")

        @sync_to_async(thread_sensitive=False)
        def _get():
            queryset = _visible_tasks(TaskState.READY, viewer).order_by("created_at")
            return [self._model_to_task(m) for m in queryset]

        return await _get()

    async def get_running_tasks(
        self, process_id: str | None = None, *, viewer: int | None = None, system: bool = False
    ) -> list[TaskInstance]:
        """Get all tasks in RUNNING state."""
        viewer = resolve_viewer(viewer, system, "store.get_running_tasks")

        @sync_to_async(thread_sensitive=False)
        def _get():
            queryset = _visible_tasks(TaskState.RUNNING, viewer)
            if process_id:
                queryset = queryset.filter(process_id=process_id)
            queryset = queryset.order_by("created_at")
            return [self._model_to_task(m) for m in queryset]

        return await _get()

    def _model_to_task(self, model: TaskInstanceModel) -> TaskInstance:
        """Convert Django model to TaskInstance."""
        properties = json.loads(model.properties) if model.properties else {}
        result = json.loads(model.result) if model.result else None

        return TaskInstance(
            id=model.id,
            process_id=model.process_id,
            task_definition_id=model.task_definition_id,
            state=TaskState(model.state),
            foe_id=model.foe_id,
            properties=properties,
            result=result,
            error=model.error,
            execution_attempt=model.execution_attempt,
            created_at=model.created_at,
            updated_at=model.updated_at,
            completed_at=model.completed_at,
        )

    # =========================================================================
    # Flow of Execution Operations
    # =========================================================================

    async def save_foe(self, foe: FlowOfExecution) -> None:
        """Save or update a flow of execution."""

        @sync_to_async(thread_sensitive=False)
        def _save():
            FlowOfExecutionModel.objects.update_or_create(
                id=foe.id,
                defaults={
                    "process_id": foe.process_id,
                    "parent_foe_id": foe.parent_foe_id,
                    "created_at": foe.created_at,
                },
            )

        await _save()

    async def load_foe(
        self, foe_id: str, *, viewer: int | None = None, system: bool = False
    ) -> FlowOfExecution | None:
        """Load a flow of execution by ID."""
        viewer = resolve_viewer(viewer, system, "store.load_foe")

        @sync_to_async(thread_sensitive=False)
        def _load():
            try:
                model = FlowOfExecutionModel.objects.get(id=foe_id)
                if not _may_see_process(model.process_id, viewer):
                    return None
                return self._model_to_foe(model)
            except FlowOfExecutionModel.DoesNotExist:
                return None

        return await _load()

    async def load_foes_for_process(
        self, process_id: str, *, viewer: int | None = None, system: bool = False
    ) -> list[FlowOfExecution]:
        """Load all FOEs for a process."""
        viewer = resolve_viewer(viewer, system, "store.load_foes_for_process")

        @sync_to_async(thread_sensitive=False)
        def _load():
            if not _may_see_process(process_id, viewer):
                return []
            models = FlowOfExecutionModel.objects.filter(process_id=process_id).order_by(
                "created_at"
            )
            return [self._model_to_foe(m) for m in models]

        return await _load()

    async def delete_foe(self, foe_id: str) -> bool:
        """Delete a flow of execution."""

        @sync_to_async(thread_sensitive=False)
        def _delete():
            deleted, _ = FlowOfExecutionModel.objects.filter(id=foe_id).delete()
            return deleted > 0

        return await _delete()

    def _model_to_foe(self, model: FlowOfExecutionModel) -> FlowOfExecution:
        """Convert Django model to FlowOfExecution."""
        return FlowOfExecution(
            id=model.id,
            process_id=model.process_id,
            parent_foe_id=model.parent_foe_id,
            created_at=model.created_at,
        )

    # =========================================================================
    # Process Journal (#184)
    # =========================================================================

    async def save_process_event(self, event: ProcessEvent) -> None:
        """Append a step-journal event."""

        @sync_to_async(thread_sensitive=False)
        def _save():
            ProcessEventModel.objects.create(
                id=event.id,
                process_id=event.process_id,
                kind=event.kind.value,
                task_instance_id=event.task_instance_id,
                task_definition_id=event.task_definition_id,
                attempt=event.attempt,
                occurred_at=event.timestamp,
                changed=_serialize_json(event.changed, f"event '{event.id}' changed"),
                removed=json.dumps(event.removed),
                error=event.error,
                next_route=event.next_route,
            )

        await _save()

    async def load_process_events(
        self, process_ids: list[str], *, viewer: int | None = None, system: bool = False
    ) -> list[ProcessEvent]:
        """Load the journal events of *process_ids*, oldest first."""
        viewer = resolve_viewer(viewer, system, "store.load_process_events")
        if not process_ids:
            return []

        @sync_to_async(thread_sensitive=False)
        def _load():
            qs = ProcessEventModel.objects.filter(
                process_id__in=[p for p in process_ids if _may_see_process(p, viewer)]
            )
            return [
                ProcessEvent(
                    id=m.id,
                    process_id=m.process_id,
                    kind=ProcessEventKind(m.kind),
                    task_instance_id=m.task_instance_id,
                    task_definition_id=m.task_definition_id,
                    attempt=m.attempt,
                    timestamp=m.occurred_at,
                    changed=json.loads(m.changed) if m.changed else {},
                    removed=json.loads(m.removed) if m.removed else [],
                    error=m.error,
                    # Oracle reads a NULL varchar back as "" (#170)
                    next_route=m.next_route or None,
                )
                for m in qs.order_by("occurred_at")
            ]

        return await _load()

    # =========================================================================
    # Locking Operations
    # =========================================================================

    async def acquire_lock(
        self, process_id: str, owner: str, timeout_seconds: float = 30.0
    ) -> bool:
        """Acquire an exclusive lock on a process instance."""

        @sync_to_async(thread_sensitive=False)
        def _acquire():
            now = django_timezone.now()
            expires_at = now + timedelta(seconds=timeout_seconds)

            with transaction.atomic():
                # Try to delete any expired locks
                ProcessLockModel.objects.filter(process_id=process_id, expires_at__lt=now).delete()

                # Try to get existing lock
                try:
                    existing = ProcessLockModel.objects.select_for_update(nowait=True).get(
                        process_id=process_id
                    )

                    # Lock exists and not expired - check if we own it
                    if existing.owner == owner:
                        # Extend our own lock
                        existing.expires_at = expires_at
                        existing.save()
                        return True
                    else:
                        # Someone else has the lock
                        return False

                except ProcessLockModel.DoesNotExist:
                    # No lock exists, create one
                    ProcessLockModel.objects.create(
                        process_id=process_id,
                        owner=owner,
                        expires_at=expires_at,
                    )
                    return True

        try:
            return await _acquire()
        except Exception as e:
            logger.warning(f"Failed to acquire lock for {process_id}: {e}")
            return False

    async def release_lock(self, process_id: str, owner: str) -> bool:
        """Release a lock on a process instance."""

        @sync_to_async(thread_sensitive=False)
        def _release():
            deleted, _ = ProcessLockModel.objects.filter(
                process_id=process_id, owner=owner
            ).delete()
            return deleted > 0

        return await _release()

    @asynccontextmanager
    async def lock(
        self, process_id: str, owner: str, timeout_seconds: float = 30.0
    ) -> AsyncIterator[bool]:
        """Context manager for acquiring and releasing a process lock."""
        acquired = await self.acquire_lock(process_id, owner, timeout_seconds)
        try:
            yield acquired
        finally:
            if acquired:
                await self.release_lock(process_id, owner)

    # =========================================================================
    # Transaction Support
    # =========================================================================

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """Context manager for transactional operations."""

        # Django's transaction.atomic() is synchronous, wrap it
        @sync_to_async(thread_sensitive=False)
        def _begin():
            return transaction.atomic().__enter__()

        @sync_to_async(thread_sensitive=False)
        def _commit(atomic):
            atomic.__exit__(None, None, None)

        @sync_to_async(thread_sensitive=False)
        def _rollback(atomic, exc_type, exc_val, exc_tb):
            atomic.__exit__(exc_type, exc_val, exc_tb)

        atomic = await _begin()
        try:
            yield
            await _commit(atomic)
        except Exception as e:
            await _rollback(atomic, type(e), e, e.__traceback__)
            raise

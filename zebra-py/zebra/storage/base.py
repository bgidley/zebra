"""Abstract base class for workflow state storage.

This module defines the StateStore interface that all storage implementations
must follow. Corresponds to Java IStateFactory.
"""

import functools
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from zebra.core.models import (
    FlowOfExecution,
    ProcessDefinition,
    ProcessEvent,
    ProcessInstance,
    ProcessState,
    TaskInstance,
)
from zebra.storage.viewer import UNOWNED, as_viewer, check_viewer

#: Parents followed to find a process's owner; workflows never nest this deep.
MAX_ANCESTORS = 50


def scoped_read(read: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Give a single-user store's read the ``viewer`` / ``system`` arguments (#242).

    These stores have no accounts, so a read that names nobody returns everything; a read
    for a viewer keeps only the rows of processes that viewer owns.
    """

    @functools.wraps(read)
    async def wrapper(
        self: "StateStore", *args: Any, viewer: int | None = None, system: bool = False, **kw: Any
    ) -> Any:
        if viewer is not None:
            check_viewer(viewer, system, what=read.__name__)
        result = await read(self, *args, **kw)
        if viewer is None or result is None:
            return result
        if not isinstance(result, list):
            return result if await self._owned_by(result, viewer) else None
        return [row for row in result if await self._owned_by(row, viewer)]

    return wrapper


class StateStore(ABC):
    """Abstract base class for workflow state persistence.

    Implementations must provide atomic operations for saving and loading
    workflow state, as well as locking mechanisms for concurrent access.

    Corresponds to Java IStateFactory interface.

    Reads of processes, tasks, flows and events take the user they are for (``viewer``) or
    ``system=True`` (#242). A store holding several users' rows raises
    ``ViewerRequiredError`` when neither is given. Definitions are shared by every user.
    """

    # =========================================================================
    # Process Definition Operations
    # =========================================================================

    @abstractmethod
    async def save_definition(self, definition: ProcessDefinition) -> None:
        """Save or update a process definition."""
        pass

    @abstractmethod
    async def load_definition(self, definition_id: str) -> ProcessDefinition | None:
        """Load a process definition by ID. Returns None if not found."""
        pass

    @abstractmethod
    async def list_definitions(self) -> list[ProcessDefinition]:
        """List all available process definitions."""
        pass

    @abstractmethod
    async def delete_definition(self, definition_id: str) -> bool:
        """Delete a process definition. Returns True if deleted, False if not found."""
        pass

    # =========================================================================
    # Process Instance Operations
    # =========================================================================

    @abstractmethod
    async def save_process(self, process: ProcessInstance) -> None:
        """Save or update a process instance."""
        pass

    @abstractmethod
    async def load_process(
        self, process_id: str, *, viewer: int | None = None, system: bool = False
    ) -> ProcessInstance | None:
        """Load a process instance by ID. Returns None if not found."""
        pass

    @abstractmethod
    async def list_processes(
        self,
        definition_id: str | None = None,
        include_completed: bool = False,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> list[ProcessInstance]:
        """List process instances, optionally filtered by definition and completion status."""
        pass

    @abstractmethod
    async def delete_process(self, process_id: str) -> bool:
        """Delete a process instance and all related data. Returns True if deleted."""
        pass

    @abstractmethod
    async def get_running_processes(
        self, *, viewer: int | None = None, system: bool = False
    ) -> list[ProcessInstance]:
        """Get all processes that are in RUNNING state (excluding PAUSED)."""
        pass

    async def get_processes_by_state(
        self,
        state: ProcessState,
        exclude_children: bool = False,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> list[ProcessInstance]:
        """Get processes in a specific state, ordered by created_at ascending.

        Args:
            state: The ``ProcessState`` to filter on.
            exclude_children: If True, only return top-level processes
                (``parent_process_id IS NULL``).

        Returns:
            List of matching ``ProcessInstance`` objects.

        The default implementation calls ``list_processes`` and filters
        in memory. Backends should override for efficiency.
        """
        from zebra.core.models import ProcessState as PS

        processes = await self.list_processes(
            include_completed=(state in (PS.COMPLETE, PS.FAILED)), viewer=viewer, system=system
        )
        results = [p for p in processes if p.state == state]
        if exclude_children:
            results = [p for p in results if p.parent_process_id is None]
        results.sort(key=lambda p: p.created_at)
        return results

    async def list_child_processes(
        self, parent_process_id: str, *, viewer: int | None = None, system: bool = False
    ) -> list[ProcessInstance]:
        """Get the direct subflows of a process (any state), oldest first.

        The default implementation scans ``list_processes``. Backends should
        override for efficiency.
        """
        processes = await self.list_processes(include_completed=True, viewer=viewer, system=system)
        children = [p for p in processes if p.parent_process_id == parent_process_id]
        children.sort(key=lambda p: p.created_at)
        return children

    async def process_owner(self, process: ProcessInstance) -> int | None:
        """The user *process* belongs to: its root process's, so subflows follow their goal.

        None when the root has no user. A system read that returns only an id (#242, #370).
        """
        root = process
        for _ in range(MAX_ANCESTORS):
            parent_id = root.parent_process_id
            parent = await self.load_process(parent_id, system=True) if parent_id else None
            if parent is None:
                break
            root = parent
        return as_viewer((root.properties or {}).get("__user_id__")) or None

    @asynccontextmanager
    async def acting_for(self, process: ProcessInstance) -> AsyncIterator[None]:
        """The engine runs *process*'s actions inside this (#381).

        A store with a "current user" makes it the process's owner meanwhile: a goal may be
        running inside the request of someone else, who approved one of its steps.
        """
        yield

    async def _owned_by(self, row: Any, viewer: int) -> bool:
        """Whether *viewer* owns the process a row belongs to (``scoped_read``)."""
        process = (
            row
            if isinstance(row, ProcessInstance)
            else await self.load_process(row.process_id, system=True)
        )
        owner = await self.process_owner(process) if process is not None else None
        return (owner or UNOWNED) == viewer

    # =========================================================================
    # Task Instance Operations
    # =========================================================================

    @abstractmethod
    async def save_task(self, task: TaskInstance) -> None:
        """Save or update a task instance."""
        pass

    @abstractmethod
    async def load_task(
        self, task_id: str, *, viewer: int | None = None, system: bool = False
    ) -> TaskInstance | None:
        """Load a task instance by ID. Returns None if not found."""
        pass

    @abstractmethod
    async def load_tasks_for_process(
        self, process_id: str, *, viewer: int | None = None, system: bool = False
    ) -> list[TaskInstance]:
        """Load all task instances for a process."""
        pass

    @abstractmethod
    async def delete_task(self, task_id: str) -> bool:
        """Delete a task instance. Returns True if deleted."""
        pass

    @abstractmethod
    async def get_running_tasks(
        self, process_id: str | None = None, *, viewer: int | None = None, system: bool = False
    ) -> list[TaskInstance]:
        """Get all tasks in RUNNING state, optionally filtered by process_id."""
        pass

    async def get_ready_tasks(
        self, *, viewer: int | None = None, system: bool = False
    ) -> list[TaskInstance]:
        """Get all tasks in READY state across all processes.

        The default implementation iterates all non-terminal processes and
        collects READY tasks. Backends should override for efficiency.
        """
        from zebra.core.models import TaskState as TS

        results: list[TaskInstance] = []
        processes = await self.list_processes(include_completed=False, viewer=viewer, system=system)
        for proc in processes:
            tasks = await self.load_tasks_for_process(proc.id, viewer=viewer, system=system)
            results.extend(t for t in tasks if t.state == TS.READY)
        results.sort(key=lambda t: t.created_at)
        return results

    # =========================================================================
    # Flow of Execution Operations
    # =========================================================================

    @abstractmethod
    async def save_foe(self, foe: FlowOfExecution) -> None:
        """Save or update a flow of execution."""
        pass

    @abstractmethod
    async def load_foe(
        self, foe_id: str, *, viewer: int | None = None, system: bool = False
    ) -> FlowOfExecution | None:
        """Load a flow of execution by ID. Returns None if not found."""
        pass

    @abstractmethod
    async def load_foes_for_process(
        self, process_id: str, *, viewer: int | None = None, system: bool = False
    ) -> list[FlowOfExecution]:
        """Load all FOEs for a process."""
        pass

    @abstractmethod
    async def delete_foe(self, foe_id: str) -> bool:
        """Delete a flow of execution. Returns True if deleted, False if not found."""
        pass

    # =========================================================================
    # Process Journal (#184)
    # =========================================================================

    async def save_process_event(self, event: ProcessEvent) -> None:
        """Append an event to a process's step journal.

        The default implementation discards it: a store without a journal still
        runs workflows, it just has no step history to show.
        """

    async def load_process_events(
        self, process_ids: list[str], *, viewer: int | None = None, system: bool = False
    ) -> list[ProcessEvent]:
        """Load the journal events of *process_ids*, ordered by timestamp.

        The default implementation returns no events.
        """
        return []

    # =========================================================================
    # Locking Operations
    # =========================================================================

    @abstractmethod
    async def acquire_lock(
        self, process_id: str, owner: str, timeout_seconds: float = 30.0
    ) -> bool:
        """Acquire an exclusive lock on a process instance.

        Args:
            process_id: The process to lock
            owner: Identifier for the lock owner (e.g., engine instance ID)
            timeout_seconds: How long to wait for lock acquisition

        Returns:
            True if lock acquired, False if timeout
        """
        pass

    @abstractmethod
    async def release_lock(self, process_id: str, owner: str) -> bool:
        """Release a lock on a process instance.

        Args:
            process_id: The process to unlock
            owner: Must match the owner that acquired the lock

        Returns:
            True if released, False if not locked or wrong owner
        """
        pass

    @asynccontextmanager
    async def lock(
        self, process_id: str, owner: str, timeout_seconds: float = 30.0
    ) -> AsyncIterator[bool]:
        """Context manager for acquiring and releasing a process lock.

        Usage:
            async with store.lock(process_id, owner) as acquired:
                if acquired:
                    # Do work with process
        """
        acquired = await self.acquire_lock(process_id, owner, timeout_seconds)
        try:
            yield acquired
        finally:
            if acquired:
                await self.release_lock(process_id, owner)

    # =========================================================================
    # Transaction Support (Optional)
    # =========================================================================

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """Context manager for transactional operations.

        Default implementation is a no-op. Override in implementations
        that support transactions.
        """
        yield

    # =========================================================================
    # Lifecycle
    # =========================================================================

    async def initialize(self) -> None:
        """Initialize the store (create tables, etc.). Called once at startup."""
        pass

    async def close(self) -> None:
        """Close the store and release resources."""
        pass

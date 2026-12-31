"""Who may see and act on a task, process or run (#370).

The one ownership rule for the web layer:

- a process belongs to the user of its root (top-level) process, so subflows follow
  their goal even when they carry no user;
- a process whose root has no user (system work) belongs to the Zebra's owner
  (``commons_identity.is_owner``, the owner that ``owner_only`` tasks answer to);
- a task marked ``owner_only`` can also be opened by the Zebra's owner, whoever started
  the process; only the owner may answer it (``commons_import.owner_only_refusal``).

The lookups return None both for an unknown id and for one the viewer may not see, so a
view has one branch and one 404. The engine and daemon do not use this: they call the
store directly and see everything. The stores apply the same rule to every read
(``scoping``, #242); this adds ``owner_only`` and 404s.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.db.models import Q
from zebra.core.models import ProcessDefinition, ProcessInstance, TaskDefinition, TaskInstance
from zebra.storage.base import StateStore

from zebra_agent_web.api.commons_identity import is_owner
from zebra_agent_web.api.commons_import import owner_only

# Users of goals whose background task is still running in this server. Until such a goal
# has a process or run record, this is the only place that says whose it is.
active_run_users: dict[str, int | None] = {}


@dataclass(frozen=True)
class VisibleTask:
    """A task the viewer may open, with what it belongs to."""

    task: TaskInstance
    process: ProcessInstance
    definition: ProcessDefinition | None
    task_def: TaskDefinition | None


class Viewer:
    """What one user may see in *store*. Make one per request: it caches lookups."""

    def __init__(self, store: StateStore, user_id: int | None, is_owner: bool) -> None:
        self._store = store
        self.user_id = user_id
        self.is_owner = is_owner
        self._processes: dict[str, ProcessInstance | None] = {}
        self._definitions: dict[str, ProcessDefinition | None] = {}
        self._owners: dict[str, int | None] = {}

    # --- the rule ---------------------------------------------------------------------

    def owns_user_id(self, user_id: int | None) -> bool:
        """Whether something carrying *user_id* (None: no user) belongs to the viewer."""
        return self.is_owner if user_id is None else user_id == self.user_id

    async def owns(self, process: ProcessInstance) -> bool:
        """Whether *process* belongs to the viewer, decided by its root process."""
        if process.id not in self._owners:
            self._owners[process.id] = await self._store.process_owner(process)
        return self.owns_user_id(self._owners[process.id])

    async def may_open_task(
        self, process: ProcessInstance, task_def: TaskDefinition | None
    ) -> bool:
        """Whether the viewer may open a task of *process*."""
        return (self.is_owner and owner_only(task_def)) or await self.owns(process)

    async def may_answer_task(
        self, process: ProcessInstance, task_def: TaskDefinition | None
    ) -> bool:
        """Whether a task of *process* waits on the viewer."""
        return self.is_owner if owner_only(task_def) else await self.owns(process)

    # --- lookups: None when missing or not the viewer's ---------------------------------

    async def process(self, process_id: str) -> ProcessInstance | None:
        """The process, if it is the viewer's."""
        process = await self.load_process(process_id)
        return process if process is not None and await self.owns(process) else None

    async def task(self, task_id: str) -> VisibleTask | None:
        """The task, if the viewer may open it."""
        # system: checked below, where an ``owner_only`` task may also open for the owner
        task = await self._store.load_task(task_id, system=True)
        process = await self.load_process(task.process_id) if task is not None else None
        if process is None:
            return None
        definition = await self.load_definition(process.definition_id)
        task_def = definition.tasks.get(task.task_definition_id) if definition else None
        if not await self.may_open_task(process, task_def):
            return None
        return VisibleTask(task, process, definition, task_def)

    async def run(self, metrics: Any, run_id: str) -> Any | None:
        """The run record, if it is the viewer's (the store's own rule, #242)."""
        if self.user_id is None:
            return None
        return await metrics.get_run(run_id, viewer=self.user_id)

    async def run_root(self, run_id: str) -> ProcessInstance | None:
        """The top-level process of a run, if it is the viewer's."""
        from zebra_agent_web.api.run_trace import find_run_root

        if self.user_id is None:
            return None
        root = await find_run_root(self._store, run_id)
        return root if root is not None and await self.owns(root) else None

    def owns_active_run(self, run_id: str) -> bool:
        """Whether *run_id* is a goal of the viewer's still running in this server."""
        return run_id in active_run_users and self.owns_user_id(active_run_users[run_id])

    async def own(self, processes: list[ProcessInstance]) -> list[ProcessInstance]:
        """Those of *processes* that are the viewer's."""
        return [p for p in processes if await self.owns(p)]

    # --- cached, unchecked store reads ----------------------------------------------------

    async def load_process(self, process_id: str) -> ProcessInstance | None:
        """The process, whoever it belongs to: ``owns`` decides (so a system read)."""
        if process_id not in self._processes:
            self._processes[process_id] = await self._store.load_process(process_id, system=True)
        return self._processes[process_id]

    async def load_definition(self, definition_id: str) -> ProcessDefinition | None:
        """The definition of a process."""
        if definition_id not in self._definitions:
            self._definitions[definition_id] = await self._store.load_definition(definition_id)
        return self._definitions[definition_id]


async def viewer_for(user: Any, store: StateStore) -> Viewer:
    """The viewer for a request's user; an anonymous user sees nothing."""
    user_id = user.id if getattr(user, "is_authenticated", False) else None
    return Viewer(store, user_id, await is_owner(user))


def system_process_filter(viewer: Viewer) -> Q:
    """ORM filter for pages about system work: the owner sees all, others their own."""
    return Q() if viewer.is_owner else Q(user_id=viewer.user_id, user_id__isnull=False)

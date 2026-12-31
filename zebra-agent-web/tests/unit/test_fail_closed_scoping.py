"""Store reads name their viewer, or fail (#242, REQ-USR-002)."""

import ast
import importlib
import inspect
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from zebra.core.exceptions import ViewerRequiredError
from zebra.core.models import ProcessInstance, ProcessState, TaskInstance, TaskState
from zebra.storage.viewer import UNOWNED
from zebra_agent.knowledge import KnowledgeEntry
from zebra_agent.memory import ConceptualMemoryEntry, PostmortemEntry, WorkflowMemoryEntry
from zebra_agent.metrics import WorkflowRun
from zebra_agent_web.api.models import (
    ConceptualMemoryModel,
    LLMSpendModel,
    ProcessInstanceModel,
)
from zebra_agent_web.ethics_audit_store import DjangoEthicsAuditStore
from zebra_agent_web.knowledge_store import DjangoPersonalKnowledgeStore
from zebra_agent_web.memory_store import DjangoMemoryStore
from zebra_agent_web.metrics_store import DjangoMetricsStore
from zebra_agent_web.middleware import _current_user_id_var
from zebra_agent_web.profile_store import DjangoProfileStore
from zebra_agent_web.storage import DjangoStore
from zebra_agent_web.trust_store import DjangoTrustStore

pytestmark = pytest.mark.django_db(transaction=True)

STORES = [
    DjangoStore,
    DjangoMemoryStore,
    DjangoMetricsStore,
    DjangoEthicsAuditStore,
    DjangoPersonalKnowledgeStore,
    DjangoProfileStore,
    DjangoTrustStore,
]

# Reads that take neither a viewer nor a user, and why that is right.
SHARED = {
    "load_definition": "workflow definitions are shared by every user",
    "list_definitions": "workflow definitions are shared by every user",
    "process_owner": "returns only the id of the user a process belongs to",
    "get_approved_tags": "the values taxonomy is shared by every user",
    "get_gym_scores": "golden gym runs use sample goals, not users' data",
}

READ_PREFIXES = ("get", "load", "list", "search", "find", "count", "clear")


def _scoped_reads():
    for cls in STORES:
        for name, fn in inspect.getmembers(cls, inspect.iscoroutinefunction):
            if not name.startswith("_") and "system" in inspect.signature(fn).parameters:
                yield pytest.param(cls, name, id=f"{cls.__name__}.{name}")


def _arguments(fn):
    """A value for every required argument."""
    values = {"limit": 5, "rating": 3, "approve": True, "process_ids": ["x"]}
    out = {}
    for name, p in list(inspect.signature(fn).parameters.items())[1:]:
        if p.default is inspect.Parameter.empty:
            if name in ("cutoff", "since", "now"):
                out[name] = datetime.now(UTC)
            elif name == "state":
                out[name] = ProcessState.RUNNING
            else:
                out[name] = values.get(name, "x")
    return out


@pytest.mark.parametrize(("cls", "name"), _scoped_reads())
async def test_a_read_that_names_nobody_raises(cls, name):
    method = getattr(cls(), name)
    with pytest.raises(ViewerRequiredError):
        await method(**_arguments(getattr(cls, name)))


@pytest.mark.parametrize(("cls", "name"), _scoped_reads())
async def test_viewer_and_system_together_are_refused(cls, name):
    method = getattr(cls(), name)
    with pytest.raises(ValueError):
        await method(**_arguments(getattr(cls, name)), viewer=1, system=True)


@pytest.mark.parametrize("cls", STORES, ids=lambda c: c.__name__)
def test_every_read_is_scoped_or_says_why_not(cls):
    unscoped = [
        name
        for name, fn in inspect.getmembers(cls, inspect.iscoroutinefunction)
        if name.startswith(READ_PREFIXES)
        and not {"system", "user_id"} & set(inspect.signature(fn).parameters)
        and name not in SHARED
    ]
    assert unscoped == []


# --- what a viewer sees ------------------------------------------------------------------


@pytest.fixture
def people(db):
    """The Zebra's owner (its first user) and two members."""
    User = get_user_model()
    return [User.objects.create_user(username=f"scoping_{n}") for n in ("owner", "a", "b")]


def _now():
    return datetime.now(UTC)


def _process(user_id=None, parent=None, state=ProcessState.RUNNING):
    return ProcessInstance(
        id=str(uuid.uuid4()),
        definition_id="d",
        state=state,
        properties={"__user_id__": user_id} if user_id else {},
        parent_process_id=parent,
        created_at=_now(),
        updated_at=_now(),
    )


def _run(user_id):
    return WorkflowRun(
        id=str(uuid.uuid4()),
        workflow_name="W",
        goal=f"goal of {user_id}",
        started_at=_now(),
        completed_at=_now(),
        success=True,
        user_id=user_id,
    )


async def test_members_see_their_own_and_the_owner_also_sees_nobodys(people):
    owner, a, b = (u.id for u in people)
    memory = DjangoMemoryStore()
    for uid in (a, b, None):
        await memory.save_conceptual_memory(
            ConceptualMemoryEntry.create(f"concept of {uid}", [], "", user_id=uid)
        )

    async def seen(**who):
        return {e.user_id for e in await memory.get_conceptual_memories(**who)}

    assert await seen(viewer=a) == {a}
    assert await seen(viewer=b) == {b}
    assert await seen(viewer=owner) == {None}
    assert await seen(viewer=UNOWNED) == {None}
    assert await seen(system=True) == {a, b, None}
    context = await memory.get_conceptual_context_for_llm(viewer=a)
    assert f"concept of {a}" in context and f"concept of {b}" not in context


async def test_clearing_conceptual_memories_clears_only_the_viewers(people):
    _, a, b = (u.id for u in people)
    memory = DjangoMemoryStore()
    for uid in (a, b, None):
        await memory.save_conceptual_memory(ConceptualMemoryEntry.create("c", [], "", user_id=uid))
    await memory.clear_conceptual_memories(viewer=a)
    left = {r async for r in ConceptualMemoryModel.objects.values_list("user_id", flat=True)}
    assert left == {b, None}


async def test_updating_a_conceptual_memory_keeps_its_user(people):
    _, a, b = (u.id for u in people)
    memory = DjangoMemoryStore()
    entry = ConceptualMemoryEntry.create("c", [], "", user_id=a)
    await memory.save_conceptual_memory(entry)
    token = _current_user_id_var.set(b)
    try:
        entry.user_id = None
        await memory.save_conceptual_memory(entry)
    finally:
        _current_user_id_var.reset(token)
    assert (await ConceptualMemoryModel.objects.aget(id=entry.id)).user_id == a


async def test_reads_and_writes_by_id_of_another_users_rows_do_nothing(people):
    _, a, b = (u.id for u in people)
    metrics, memory = DjangoMetricsStore(), DjangoMemoryStore()
    knowledge = DjangoPersonalKnowledgeStore()
    run = _run(b)
    await metrics.record_run(run)
    await memory.add_workflow_memory(
        WorkflowMemoryEntry.create("W", "g", True, "o", "i", "e", run_id=run.id, user_id=b)
    )
    await memory.add_postmortem(
        PostmortemEntry.create(
            run_id=run.id, goal="g", workflow_name="W", trigger="failure",
            what_happened="w", root_cause="r", lesson="l", user_id=b,
        )
    )  # fmt: skip
    fact = KnowledgeEntry.create(user_id=b, category="facts", key="k", value="v")
    await knowledge.add_entry(fact)

    assert await metrics.get_run(run.id, viewer=a) is None
    assert await metrics.get_task_executions(run.id, viewer=a) == []
    assert await memory.get_workflow_memory_by_run_id(run.id, viewer=a) is None
    assert await memory.get_postmortem_by_run_id(run.id, viewer=a) is None
    assert await knowledge.get_entry(fact.id, viewer=a) is None

    await metrics.update_rating(run.id, 1, viewer=a)
    assert (await metrics.get_run(run.id, viewer=b)).user_rating is None
    assert not await memory.update_user_feedback(run.id, "mine now", viewer=a)
    assert not await knowledge.soft_delete_entry(fact.id, viewer=a)
    assert not (await knowledge.get_entry(fact.id, viewer=b)).is_deleted


async def test_a_request_user_is_the_default_viewer(people):
    _, a, b = (u.id for u in people)
    metrics = DjangoMetricsStore()
    for uid in (a, b):
        await metrics.record_run(_run(uid))
    token = _current_user_id_var.set(a)
    try:
        assert {r.user_id for r in await metrics.get_recent_runs()} == {a}
    finally:
        _current_user_id_var.reset(token)


async def test_a_subflow_belongs_to_its_goals_user(people):
    _, a, b = (u.id for u in people)
    store = DjangoStore()
    root = _process(a)
    child = _process(parent=root.id)
    await store.save_process(root)
    await store.save_process(child)
    task = TaskInstance(
        id=str(uuid.uuid4()), process_id=child.id, task_definition_id="t",
        state=TaskState.READY, foe_id="f", created_at=_now(), updated_at=_now(),
    )  # fmt: skip
    await store.save_task(task)

    assert await store.process_owner(child) == a
    assert await store.load_process(child.id, viewer=a) is not None
    assert [t.id for t in await store.get_ready_tasks(viewer=a)] == [task.id]
    assert await store.load_process(child.id, viewer=b) is None
    assert await store.load_task(task.id, viewer=b) is None
    assert await store.get_ready_tasks(viewer=b) == []
    assert await store.list_child_processes(root.id, viewer=b) == []


async def test_a_later_save_does_not_change_whose_process_it_is(people):
    _, a, b = (u.id for u in people)
    store = DjangoStore()
    process = _process(a)
    await store.save_process(process)
    process.properties["__user_id__"] = b
    token = _current_user_id_var.set(b)
    try:
        await store.save_process(process)
    finally:
        _current_user_id_var.reset(token)
    assert await store.process_owner(process) == a


# --- migration ---------------------------------------------------------------------------


def test_the_backfill_only_uses_what_the_root_process_proves(people):
    _, a, b = (u.id for u in people)

    def process(pid, user_id=None, parent=None):
        ProcessInstanceModel.objects.create(
            id=pid, definition_id="d", state="complete", user_id=user_id,
            parent_process_id=parent, created_at=_now(), updated_at=_now(),
        )  # fmt: skip

    process("root-a", a)
    process("child", parent="root-a")
    process("grandchild", parent="child")
    process("system")
    process("system-child", parent="system")
    process("orphan", parent="deleted")
    process("loop-1", parent="loop-2")
    process("loop-2", parent="loop-1")
    process("other-b", b)
    for pid in ("root-a", "grandchild", "system", "orphan", "deleted", None):
        LLMSpendModel.objects.create(occurred_at=_now(), cost=1, process_id=pid)
    LLMSpendModel.objects.create(occurred_at=_now(), cost=1, process_id="root-a", user_id=b)

    migration = importlib.import_module("zebra_agent_web.api.migrations.0042_backfill_owners")
    migration.backfill(apps, None)
    migration.backfill(apps, None)  # harmless to repeat

    owners = dict(ProcessInstanceModel.objects.values_list("id", "user_id"))
    assert owners == {
        "root-a": a, "child": a, "grandchild": a, "other-b": b,
        "system": None, "system-child": None, "orphan": None, "loop-1": None, "loop-2": None,
    }  # fmt: skip
    spend = sorted(
        (str(pid), user_id or 0)
        for pid, user_id in LLMSpendModel.objects.values_list("process_id", "user_id")
    )
    assert spend == sorted(
        [
            ("None", 0), ("deleted", 0), ("orphan", 0), ("system", 0),
            ("grandchild", a), ("root-a", a), ("root-a", b),
        ]
    )  # fmt: skip


# --- callers -----------------------------------------------------------------------------

REPO = Path(__file__).resolve().parents[3]
SCOPED_NAMES = {p.values[1] for p in _scoped_reads()} - {"get"}  # too common a name

# Web request code: CurrentUserMiddleware names the signed-in user.
REQUEST_CODE = {
    "zebra-agent-web/zebra_agent_web/api/" + name
    for name in (
        "bug_reports.py",
        "bulk_task_views.py",
        "consumers.py",
        "inbox.py",
        "manual_review.py",
        "ownership.py",
        "run_trace.py",
        "views.py",
        "web_views.py",
    )
}
# Same method name, another store.
NOT_A_USER_STORE = {("zebra-agent/zebra_agent/scheduler/loop.py", "get_run")}


def test_code_outside_requests_says_who_it_reads_for():
    silent = []
    for package in ("zebra-tasks/zebra_tasks", "zebra-agent/zebra_agent",
                    "zebra-agent-web/zebra_agent_web", "zebra-py/zebra"):  # fmt: skip
        for path in sorted((REPO / package).rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            if rel in REQUEST_CODE or "/storage/" in rel or rel.endswith("store.py"):
                continue
            if rel.endswith("zebra_agent_web/storage.py"):
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                    continue
                name = node.func.attr
                if name not in SCOPED_NAMES or (rel, name) in NOT_A_USER_STORE:
                    continue
                # ``**scope`` / ``**await maintenance_scope(context)`` carry one of the two
                if not {k.arg for k in node.keywords} & {"viewer", "system", None}:
                    silent.append(f"{rel}:{node.lineno} {name}")
    assert silent == []

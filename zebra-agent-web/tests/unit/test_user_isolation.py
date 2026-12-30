"""Two users on one Zebra: nothing of one ever reaches the other (#242, REQ-USR-002).

Walks every GET route of the URL config, so a new page or endpoint is covered as soon as it
exists. ``tests/e2e/test_user_isolation_e2e.py`` runs the same tests on CI's Oracle schema.
"""

import io
import json
import uuid
import zipfile
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.urls import URLPattern, get_resolver
from zebra.core.engine import WorkflowEngine
from zebra.core.models import ProcessDefinition, RoutingDefinition, TaskDefinition
from zebra.tasks.registry import ActionRegistry
from zebra_agent.knowledge import KnowledgeEntry
from zebra_agent.memory import ConceptualMemoryEntry, PostmortemEntry, WorkflowMemoryEntry
from zebra_agent.metrics import TaskExecution, WorkflowRun
from zebra_agent.storage.interfaces import EthicsAuditEntry
from zebra_agent_web.api import agent_engine
from zebra_agent_web.api import engine as engine_module
from zebra_agent_web.api.identity import set_identity_sync
from zebra_agent_web.knowledge_store import DjangoPersonalKnowledgeStore
from zebra_agent_web.memory_store import DjangoMemoryStore
from zebra_agent_web.metrics_store import DjangoMetricsStore
from zebra_agent_web.storage import DjangoStore

pytestmark = pytest.mark.django_db(transaction=True)

# Routes that would do something else than show stored rows.
SKIPPED_ROUTES = {
    "auth_logout": "would sign the walker out",
    "onboarding_resume": "opened by its secret token, for visitors without an account",
    # Shared library, no user data; async DRF views that have never worked (#WFAPI)
    "api_workflows_list": "",
    "api_workflow_detail": "",
    "api_workflow_stats": "",
}

# Lists again with filters the plain walk leaves off.
FILTERED_LISTS = (
    "/activity/?show_completed=true",
    "/api/runs/?workflow=Shared",
    "/api/processes/?include_completed=true",
    "/ethics-audit/?approved=true",
)


def _now():
    return datetime.now(UTC)


def _marker(user) -> str:
    """Text that appears in every row of *user*'s and nowhere else."""
    return f"zqx{user.username.split('_')[-2]}marker{user.id}"


@pytest.fixture
def people(db):
    """The Zebra's owner and two members; the owner is configured, not merely first."""
    tag = uuid.uuid4().hex[:8]
    User = get_user_model()
    owner, a, b = (
        User.objects.create_user(username=f"iso_{n}_{tag}", is_staff=True)
        for n in ("owner", "alice", "bob")
    )
    set_identity_sync("Isolation test")  # else every page redirects to first-run set-up
    configured = {
        **django_settings.ZEBRA_AGENT_SETTINGS,
        "COMMONS_OWNER_USERNAME": owner.username,
    }
    with patch.object(django_settings, "ZEBRA_AGENT_SETTINGS", configured):
        yield SimpleNamespace(owner=owner, a=a, b=b)


@pytest.fixture
def app(people, tmp_path, monkeypatch):
    """The web app's own engine and agent loop over the test database."""
    monkeypatch.setitem(django_settings.ZEBRA_AGENT_SETTINGS, "LIBRARY_PATH", str(tmp_path / "lib"))
    for module in (agent_engine, engine_module):
        for name in vars(module).copy():
            if name in ("_initialized", "_initializing"):
                monkeypatch.setattr(module, name, False)
            elif (
                name
                in (
                    "_library _metrics _memory _profile _knowledge _ethics_audit _trust _projects "
                    "_agent_loop _budget_manager _store _engine"
                ).split()
            ):
                monkeypatch.setattr(module, name, None)

    async def start():
        await agent_engine.ensure_initialized()
        await engine_module.ensure_initialized()

    async_to_sync(start)()
    return agent_engine


async def _seed(user) -> dict[str, str]:
    """Give *user* one of everything, each carrying their marker; return the ids."""
    m, uid, run_id = _marker(user), user.id, str(uuid.uuid4())
    metrics, memory = agent_engine.get_metrics(), agent_engine.get_memory()
    engine = engine_module.get_engine()
    await metrics.record_run(
        WorkflowRun(
            id=run_id, workflow_name="Shared", goal=f"{m} run goal", started_at=_now(),
            completed_at=_now(), success=False, output=f"{m} output", error=f"{m} error",
            user_id=uid,
        )
    )  # fmt: skip
    execution = TaskExecution.create(run_id, "ask", f"{m} step", 1)
    execution.output = f"{m} step output"
    await metrics.record_task_execution(execution)
    await memory.add_workflow_memory(
        WorkflowMemoryEntry.create(
            "Shared", f"{m} remembered", False, f"{m} in", f"{m} out", f"{m} notes",
            run_id=run_id, user_id=uid,
        )
    )  # fmt: skip
    await memory.save_conceptual_memory(
        ConceptualMemoryEntry.create(f"{m} concept", [{"name": "Shared"}], m, user_id=uid)
    )
    await memory.add_postmortem(
        PostmortemEntry.create(
            run_id=run_id, goal=f"{m} failed", workflow_name="Shared", trigger="failure",
            what_happened=m, root_cause=m, lesson=f"{m} lesson", user_id=uid,
        )
    )  # fmt: skip
    fact = KnowledgeEntry.create(user_id=uid, category="facts", key=f"{m}_key", value=f"{m} value")
    await agent_engine.get_knowledge().add_entry(fact)
    audit = EthicsAuditEntry(
        process_id="p", goal=f"{m} judged", approved=True, overall_reasoning=m,
        check_type="kantian", user_id=uid,
    )  # fmt: skip
    await agent_engine.get_ethics_audit().append(audit)
    projects = agent_engine.get_projects()
    project = await projects.create_project(uid, f"{m} project", m, m)
    note = await projects.add_document(uid, project.id, f"{m} note", m)

    # A running goal with a subflow that waits on its user, a queued goal and a dream-like run.
    waiting = ProcessDefinition(
        id=f"iso-{uuid.uuid4()}", name="Shared", first_task_id="ask",
        tasks={"ask": TaskDefinition(id="ask", name=f"{m} question", auto=False)}, routings=[],
    )  # fmt: skip
    goal = {"goal": f"{m} live goal", "__user_id__": uid}
    root = await engine.create_process(waiting, properties={**goal, "run_id": str(uuid.uuid4())})
    child = await engine.create_process(
        waiting, properties={"goal": f"{m} subflow"}, parent_process_id=root.id
    )
    for process in (root, child):
        await engine.start_process(process.id)
    await engine.create_process(waiting, properties={**goal, "run_id": str(uuid.uuid4())})
    [task] = await engine.get_pending_tasks(child.id)
    return {
        "run_id": run_id,
        "process_id": child.id,
        "task_id": task.id,
        "entry_id": fact.id,
        "audit_id": audit.id,
        "project_id": project.id,
        "note_id": note.id,
        "live_run_id": root.properties["run_id"],
        "root_id": root.id,
    }


def _routes(patterns=None, prefix=""):
    """(name, path template, kwarg names) of every route, whatever its method."""
    for p in patterns if patterns is not None else get_resolver().url_patterns:
        if isinstance(p, URLPattern):
            if hasattr(p.pattern, "_route"):
                yield p.name, prefix + p.pattern._route, list(p.pattern.converters)
        elif hasattr(p.pattern, "_route"):
            yield from _routes(p.url_patterns, prefix + p.pattern._route)


def _url(route: str, ids: dict[str, str]) -> str:
    values = {
        "workflow_name": "Agent%20Main%20Loop",
        "name": "Shared",
        "domain": "code",
        "action": "start",
        **ids,
    }
    if route.startswith("api/ethics-audit/"):
        values["entry_id"] = ids["audit_id"]
    out = "/" + route
    for part in [x for x in out.split("<")[1:]]:
        spec = part.split(">")[0]
        out = out.replace(f"<{spec}>", str(values.get(spec.split(":")[-1], "x")))
    return out


def _body(response) -> bytes:
    body = b"".join(response.streaming_content) if response.streaming else response.content
    if body[:2] == b"PK":  # the data export
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            body = b"\n".join(z.read(n) for n in z.namelist())
    return body


@pytest.mark.parametrize("who", ["a", "owner"])
def test_no_page_or_endpoint_shows_another_users_data(client, people, app, who, caplog):
    """Every GET route, by the other user's ids, as a member and as the Zebra's owner."""
    viewer = getattr(people, who)
    mine = async_to_sync(_seed)(viewer)
    theirs = async_to_sync(_seed)(people.b)
    client.force_login(viewer)
    client.raise_request_exception = False

    own, other = _marker(viewer).encode(), _marker(people.b).encode()

    def shows(ids, marker, url, body):
        """The user's text, or an id of theirs that the URL did not name itself."""
        return marker in body or any(i not in url and i.encode() in body for i in ids.values())

    for url in FILTERED_LISTS:
        body = _body(client.get(url))
        assert shows(mine, own, url, body), url
        assert not shows(theirs, other, url, body), url
    leaks, opened, broken, shows_own, walked = [], [], set(), set(), 0
    for name, route, kwargs in _routes():
        if name in SKIPPED_ROUTES or route.startswith(("static", "admin")):
            continue
        targets = [theirs]
        if "run_id" in kwargs:  # a goal still running has no run record yet
            targets.append({**theirs, "run_id": theirs["live_run_id"]})
        if "process_id" in kwargs:
            targets.append({**theirs, "process_id": theirs["root_id"]})
        for ids in targets:
            url = _url(route, ids)
            response = client.get(url)
            walked += 1
            if shows(theirs, other, url, _body(response)):
                leaks.append(url)
            sent_away = response.headers.get("Location", "").startswith(("/setup", "/auth"))
            if response.status_code >= 500 or sent_away:
                broken.add(name)
            by_id = set(kwargs) & {"run_id", "process_id", "task_id", "entry_id", "project_id"}
            if by_id and response.status_code not in (404, 405):
                opened.append((url, response.status_code))
        if shows(mine, own, own_url := _url(route, mine), _body(client.get(own_url))):
            shows_own.add(name)
    assert leaks == []
    assert opened == []
    assert broken == set()
    # Views often catch a store's error and show less, so look for the refusal itself.
    assert [r.getMessage() for r in caplog.records if "viewer" in r.getMessage().lower()] == []
    assert walked > 90  # the walk really covers the site
    # The same routes do show the viewer their own rows, so silence above means something.
    assert {
        "dashboard", "run_detail", "pending_tasks", "human_task_form",
        "activity", "knowledge_list", "knowledge_edit", "postmortem_journal", "ethics_audit",
        "project_list", "project_detail", "process_trace", "api_runs_list", "api_run_detail",
        "api_processes_list", "api_process_detail", "api_task_detail", "api_ethics_audit_list",
        "api_export_data",
    } <= shows_own  # fmt: skip


def test_health_and_metrics_answer_without_a_user(client, people, app, caplog):
    async_to_sync(_seed)(people.b)
    for url in ("/api/health/", "/api/metrics/"):
        response = client.get(url)
        assert response.status_code == 200
        assert _marker(people.b).encode() not in _body(response)
    assert [r.getMessage() for r in caplog.records if "viewer" in r.getMessage().lower()] == []


def test_the_export_holds_everything_of_ones_own_and_nothing_else(client, people, app):
    async_to_sync(_seed)(people.a)
    async_to_sync(_seed)(people.b)
    client.force_login(people.a)
    with zipfile.ZipFile(io.BytesIO(_body_raw(client.get("/api/export/")))) as z:
        files = {n: z.read(n).decode() for n in z.namelist()}
    for name in ("processes", "memory", "metrics", "knowledge", "projects"):
        assert _marker(people.a) in files[f"{name}.json"], name
        assert _marker(people.b) not in files[f"{name}.json"], name


def _body_raw(response) -> bytes:
    return b"".join(response.streaming_content) if response.streaming else response.content


def test_another_users_rows_cannot_be_changed(client, people, app):
    """The write endpoints, by the other user's ids: refused, and nothing changes."""
    theirs = async_to_sync(_seed)(people.b)
    client.force_login(people.a)
    before = async_to_sync(_state)(people.b, theirs)
    refused = []
    for url, data in (
        (f"/api/runs/{theirs['run_id']}/rate/", {"rating": 1}),
        (f"/runs/{theirs['run_id']}/rate/", {"rating": 1}),
        (f"/runs/{theirs['run_id']}/feedback/", {"feedback": "x"}),
        (f"/knowledge/{theirs['entry_id']}/edit/", {"value": "x"}),
        (f"/knowledge/{theirs['entry_id']}/confirm/", {}),
        (f"/knowledge/{theirs['entry_id']}/delete/", {}),
        (f"/tasks/{theirs['task_id']}/submit/", {}),
        (f"/api/tasks/{theirs['task_id']}/complete/", {"result": {}}),
        (f"/api/processes/{theirs['root_id']}/cancel/", {}),
        (f"/api/processes/{theirs['root_id']}/delete/", {}),
    ):
        response = client.post(url, data, HTTP_ACCEPT="application/json")
        if response.status_code not in (403, 404, 405):
            refused.append((url, response.status_code))
    assert async_to_sync(_state)(people.b, theirs) == before
    assert refused == []


async def _state(user, ids) -> str:
    who = {"viewer": user.id}
    store = engine_module.get_store()
    run = await agent_engine.get_metrics().get_run(ids["run_id"], **who)
    memory = await agent_engine.get_memory().get_workflow_memory_by_run_id(ids["run_id"], **who)
    fact = await agent_engine.get_knowledge().get_entry(ids["entry_id"], **who)
    task = await store.load_task(ids["task_id"], **who)
    root = await store.load_process(ids["root_id"], **who)
    parts = [run.user_rating, memory.user_feedback, fact.to_dict(), task.state, root.state]
    return json.dumps(parts, default=str)


# --- the daemon --------------------------------------------------------------------------


async def test_a_goal_the_daemon_runs_recalls_and_learns_only_for_its_user(people):
    from zebra_agent.scheduler import GoalScheduler
    from zebra_agent.scheduler.goal_tracker import GoalTracker
    from zebra_agent_web.api.daemon import _tick
    from zebra_agent_web.api.models import ConceptualMemoryModel, LLMSpendModel
    from zebra_tasks.agent.consult_memory import ConsultMemoryAction
    from zebra_tasks.agent.history import GetWorkflowHistoryAction
    from zebra_tasks.agent.update_conceptual_memory import UpdateConceptualMemoryAction
    from zebra_tasks.llm.base import LLMResponse, TokenUsage
    from zebra_tasks.llm.usage import record_spend

    memory, metrics = DjangoMemoryStore(), DjangoMetricsStore()
    for user in (people.a, people.b):
        m, run_id = _marker(user), str(uuid.uuid4())
        await metrics.record_run(
            WorkflowRun(
                id=run_id, workflow_name="Shared", goal=f"garden {m}", started_at=_now(),
                completed_at=_now(), success=True, user_id=user.id,
            )
        )  # fmt: skip
        await memory.add_workflow_memory(
            WorkflowMemoryEntry.create(
                "Shared", f"garden {m}", True, "i", "o", "n", run_id=run_id, user_id=user.id
            )
        )
        await memory.save_conceptual_memory(
            ConceptualMemoryEntry.create(f"garden {m}", [{"name": "Shared"}], "", user_id=user.id)
        )
        await memory.add_postmortem(
            PostmortemEntry.create(
                run_id=run_id, goal=f"garden {m}", workflow_name="Shared", trigger="failure",
                what_happened=m, root_cause=m, lesson=f"garden lesson {m}", user_id=user.id,
            )
        )  # fmt: skip

    prompts: list[str] = []

    class Model:
        def __init__(self, context):
            self.context = context

        async def complete(self, messages, **_):
            prompts.extend(str(m.content) for m in messages)
            response = LLMResponse(
                content=json.dumps({"concept": "new garden concept", "recommended_workflows": []}),
                tool_calls=None,
                finish_reason="stop",
                usage=TokenUsage(input_tokens=1, output_tokens=1, cost_usd=0.25),
                model="m",
            )
            await record_spend(self.context, response)
            return response

    registry = ActionRegistry()
    registry.register_action("consult_memory", ConsultMemoryAction)
    registry.register_action("get_workflow_history", GetWorkflowHistoryAction)
    registry.register_action("update_conceptual_memory", UpdateConceptualMemoryAction)
    store = DjangoStore()
    engine = WorkflowEngine(
        store,
        registry,
        extras={
            "__memory_store__": memory,
            "__metrics_store__": metrics,
            "__knowledge_store__": DjangoPersonalKnowledgeStore(),
        },
    )
    steps = {
        "consult": ("consult_memory", {"goal": "garden"}),
        "history": ("get_workflow_history", {"text": "garden"}),
        "learn": (
            "update_conceptual_memory",
            {"goal": "garden", "workflow_name": "Shared", "success": True},
        ),
    }
    definition = ProcessDefinition(
        id=f"daemon-{uuid.uuid4()}", name="Recall", first_task_id="consult",
        tasks={
            k: TaskDefinition(id=k, name=k, action=action, properties=props)
            for k, (action, props) in steps.items()
        },
        routings=[
            RoutingDefinition(id="1", source_task_id="consult", dest_task_id="history"),
            RoutingDefinition(id="2", source_task_id="history", dest_task_id="learn"),
        ],
    )  # fmt: skip
    goal = await engine.create_process(
        definition, properties={"goal": "garden", "run_id": "r", "__user_id__": people.a.id}
    )
    budget = AsyncMock()
    budget.get_status.return_value = {"available": 9, "spent_today": 0, "paced_allowance": 9}

    # Only this goal is queued on a fresh database; a shared one may hold others.
    scheduler = GoalScheduler(store)
    scheduler.pick_next = AsyncMock(return_value=goal)
    with (
        patch("zebra_agent_web.api.kill_switch.is_halted", new=AsyncMock(return_value=False)),
        patch(
            "zebra_tasks.agent.update_conceptual_memory.get_llm",
            side_effect=lambda model, context: Model(context),
        ),
    ):
        await _tick(
            scheduler=scheduler,
            budget_manager=budget,
            engine=engine,
            dry_run=False,
            tracker=GoalTracker(engine),
            poll_interval=30,  # returns as soon as the goal ends; polling would lock SQLite
        )

    done = await store.load_process(goal.id, viewer=people.a.id)
    assert done.state.value == "complete", done.properties.get("__error__")
    recalled = json.dumps(done.properties, default=str) + "\n".join(prompts)
    assert recalled.count(_marker(people.a)) >= 3  # memory, lesson and history all came back
    assert _marker(people.b) not in recalled
    assert prompts

    learnt = ConceptualMemoryModel.objects.filter(concept="new garden concept")
    assert await sync_to_async(lambda: [e.user_id for e in learnt])() == [people.a.id]
    spend = LLMSpendModel.objects.filter(process_id=goal.id)
    assert await sync_to_async(lambda: [s.user_id for s in spend])() == [people.a.id]

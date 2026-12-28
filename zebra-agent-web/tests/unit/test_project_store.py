"""ProjectStore contract (#361): the same tests against the in-memory and the Django store."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from zebra_agent.projects import (
    MAX_INSTRUCTIONS_CHARS,
    MAX_NAME_CHARS,
    MAX_NOTE_TITLE_CHARS,
    MAX_NOTES_CHARS,
    MAX_TOPIC_CHARS,
    ProjectArchivedError,
    ProjectLimitError,
    ProjectNotFoundError,
    notes_chars,
)
from zebra_agent.storage import InMemoryProjectStore, ProjectStore
from zebra_agent_web.middleware import _current_user_id_var
from zebra_agent_web.project_store import DjangoProjectStore

pytestmark = pytest.mark.django_db(transaction=True)

ALICE, BOB = 1, 2
MISSING = "00000000-0000-0000-0000-000000000000"


@pytest.fixture(params=[InMemoryProjectStore, DjangoProjectStore], ids=["memory", "django"])
def store(request) -> ProjectStore:
    return request.param()


#: Every method, called for user ``u`` on Alice's project ``p``, note ``d`` and run ``run-1``.
#: delete_project is covered on its own: the Django version is a separate task (4.1).
PROJECT_CALLS = {
    "get_project": lambda s, u, p, d: s.get_project(u, p),
    "update_project": lambda s, u, p, d: s.update_project(u, p, name="Taken"),
    "set_archived": lambda s, u, p, d: s.set_archived(u, p, True),
    "add_document": lambda s, u, p, d: s.add_document(u, p, "t", "x"),
    "update_document": lambda s, u, p, d: s.update_document(u, p, d, text="x"),
    "delete_document": lambda s, u, p, d: s.delete_document(u, p, d),
    "list_documents": lambda s, u, p, d: s.list_documents(u, p),
    "record_goal": lambda s, u, p, d: s.record_goal(u, p, "g", "run-2"),
    "list_goals": lambda s, u, p, d: s.list_goals(u, p),
}
OTHER_CALLS = {
    "create_project": lambda s, u, p, d: s.create_project(u, "New"),
    "list_projects": lambda s, u, p, d: s.list_projects(u),
    "set_goal_process": lambda s, u, p, d: s.set_goal_process(u, "run-1", "proc-x"),
    "project_for_run": lambda s, u, p, d: s.project_for_run(u, "run-1"),
    "delete_project": lambda s, u, p, d: s.delete_project(u, p),
}


async def _alices(store: ProjectStore) -> SimpleNamespace:
    project = await store.create_project(ALICE, "Garden", "Growing veg", "Metric units only")
    note = await store.add_document(ALICE, project.id, "Soil", "Clay")
    await store.record_goal(ALICE, project.id, "Plan the beds", "run-1")
    return SimpleNamespace(project=project, note=note)


async def _snapshot(store: ProjectStore, user_id: int) -> list:
    return [
        (p, await store.list_documents(user_id, p.id), await store.list_goals(user_id, p.id))
        for p in await store.list_projects(user_id, include_archived=True)
    ]


# --- isolation and the None user ---------------------------------------------------------


def test_the_call_tables_cover_every_method():
    methods = ProjectStore.__abstractmethods__ - {"initialize", "close"}
    assert methods == PROJECT_CALLS.keys() | OTHER_CALLS.keys()


@pytest.mark.parametrize("name", PROJECT_CALLS)
async def test_another_users_project_looks_missing_and_is_untouched(store, name):
    a = await _alices(store)
    before = await _snapshot(store, ALICE)

    with pytest.raises(ProjectNotFoundError) as theirs:
        await PROJECT_CALLS[name](store, BOB, a.project.id, a.note.id)
    with pytest.raises(ProjectNotFoundError) as missing:
        await PROJECT_CALLS[name](store, BOB, MISSING, a.note.id)

    assert str(theirs.value) == str(missing.value)
    assert await _snapshot(store, ALICE) == before


async def test_lists_and_run_lookups_only_see_the_users_own(store):
    a = await _alices(store)
    bobs = await store.create_project(BOB, "Boat")
    before = await _snapshot(store, ALICE)

    assert await store.list_projects(BOB, include_archived=True) == [bobs]
    assert await store.list_projects(ALICE) == [a.project]
    assert await store.project_for_run(BOB, "run-1") is None
    with pytest.raises(ProjectNotFoundError):
        await store.set_goal_process(BOB, "run-1", "proc-x")
    assert await _snapshot(store, ALICE) == before


async def test_a_note_is_only_reachable_through_its_own_project(store):
    a = await _alices(store)
    other = await store.create_project(ALICE, "Other")

    with pytest.raises(ProjectNotFoundError):
        await store.update_document(ALICE, other.id, a.note.id, text="moved")
    assert await store.delete_document(ALICE, other.id, a.note.id) is False
    assert await store.list_documents(ALICE, a.project.id) == [a.note]


@pytest.mark.parametrize("name", [*PROJECT_CALLS, *OTHER_CALLS])
async def test_a_none_user_is_refused_even_with_a_current_user(store, name):
    a = await _alices(store)
    before = await _snapshot(store, ALICE)
    if name == "delete_project" and isinstance(store, DjangoProjectStore):
        pytest.skip("DjangoProjectStore.delete_project comes with task 4.1")

    token = _current_user_id_var.set(ALICE)
    try:
        with pytest.raises(ValueError, match="user_id"):
            await (PROJECT_CALLS | OTHER_CALLS)[name](store, None, a.project.id, a.note.id)
    finally:
        _current_user_id_var.reset(token)
    assert await _snapshot(store, ALICE) == before


# --- projects ----------------------------------------------------------------------------


async def test_create_and_read_back(store):
    project = await store.create_project(ALICE, "  Garden ", "Veg", "Be brief")

    assert (project.name, project.topic, project.instructions) == ("Garden", "Veg", "Be brief")
    assert project.user_id == ALICE
    assert not project.is_archived
    assert project.created_at == project.updated_at
    assert await store.get_project(ALICE, project.id) == project


async def test_empty_texts_read_back_as_empty_strings(store):
    project = await store.create_project(ALICE, "Bare")
    note = await store.add_document(ALICE, project.id, "", "")

    read = await store.get_project(ALICE, project.id)
    assert (read.topic, read.instructions) == ("", "")
    assert await store.list_documents(ALICE, project.id) == [note]
    assert (note.title, note.text) == ("", "")


async def test_update_changes_only_the_given_fields(store):
    project = await store.create_project(ALICE, "Garden", "Veg", "Be brief")

    updated = await store.update_project(ALICE, project.id, topic="", instructions="Be long")

    assert (updated.name, updated.topic, updated.instructions) == ("Garden", "", "Be long")
    assert updated.updated_at > project.updated_at
    assert await store.get_project(ALICE, project.id) == updated
    assert await store.update_project(ALICE, project.id) == updated


@pytest.mark.parametrize("name", ["", "   ", None])
async def test_a_project_needs_a_name(store, name):
    with pytest.raises(ValueError, match="name"):
        await store.create_project(ALICE, name)
    project = await store.create_project(ALICE, "Garden")
    if name is not None:
        with pytest.raises(ValueError, match="name"):
            await store.update_project(ALICE, project.id, name=name)
    assert await store.list_projects(ALICE) == [project]


async def test_archive_hides_and_restore_brings_back(store):
    first = await store.create_project(ALICE, "First")
    second = await store.create_project(ALICE, "Second")

    archived = await store.set_archived(ALICE, first.id, True)

    assert archived.is_archived
    assert await store.list_projects(ALICE) == [second]
    assert await store.list_projects(ALICE, include_archived=True) == [second, archived]
    assert await store.get_project(ALICE, first.id) == archived
    assert await store.set_archived(ALICE, first.id, True) == archived  # keeps its date
    restored = await store.set_archived(ALICE, first.id, False)
    assert restored.archived_at is None
    assert await store.list_projects(ALICE) == [second, restored]


# --- limits ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "limit"),
    [
        ("name", MAX_NAME_CHARS),
        ("topic", MAX_TOPIC_CHARS),
        ("instructions", MAX_INSTRUCTIONS_CHARS),
    ],
)
async def test_project_text_limits(store, field, limit):
    fits = "\N{ZEBRA FACE}" * limit  # characters, not bytes or UTF-16 units
    project = await store.create_project(ALICE, **{"name": "P", field: fits})
    assert getattr(await store.get_project(ALICE, project.id), field) == fits

    with pytest.raises(ProjectLimitError, match=f"{limit:,}"):
        await store.create_project(ALICE, **{"name": "P", field: fits + "x"})
    with pytest.raises(ProjectLimitError, match=f"{limit:,}"):
        await store.update_project(ALICE, project.id, **{field: fits + "x"})
    assert await store.list_projects(ALICE) == [project]


async def test_notes_share_one_limit(store):
    project = await store.create_project(ALICE, "Garden")
    other = await store.create_project(ALICE, "Other")
    first = await store.add_document(ALICE, project.id, "ab", "x" * (MAX_NOTES_CHARS - 12))

    with pytest.raises(ProjectLimitError, match="20,000"):
        await store.add_document(ALICE, project.id, "", "y" * 11)
    second = await store.add_document(ALICE, project.id, "", "y" * 10)
    with pytest.raises(ProjectLimitError, match="20,000"):
        await store.update_document(ALICE, project.id, second.id, title="z")

    assert await store.list_documents(ALICE, project.id) == [first, second]
    # Another project has its own limit, and shrinking a note makes room.
    await store.add_document(ALICE, other.id, "", "x" * MAX_NOTES_CHARS)
    await store.update_document(ALICE, project.id, first.id, text="short")
    await store.add_document(ALICE, project.id, "", "y" * 11)


async def test_note_title_limit(store):
    project = await store.create_project(ALICE, "Garden")
    note = await store.add_document(ALICE, project.id, "t" * MAX_NOTE_TITLE_CHARS, "x")
    with pytest.raises(ProjectLimitError, match=str(MAX_NOTE_TITLE_CHARS)):
        await store.add_document(ALICE, project.id, "t" * (MAX_NOTE_TITLE_CHARS + 1), "x")
    assert await store.list_documents(ALICE, project.id) == [note]


async def test_concurrent_notes_cannot_pass_the_limit(store):
    from django.db import connection

    if isinstance(store, DjangoProjectStore) and not connection.features.has_select_for_update:
        pytest.skip("needs row locks (runs on PostgreSQL in the unit-postgres CI job)")
    project = await store.create_project(ALICE, "Garden")
    size = MAX_NOTES_CHARS // 4 + 1  # three fit, not four

    results = await asyncio.gather(
        *(store.add_document(ALICE, project.id, "", "x" * size) for _ in range(8)),
        return_exceptions=True,
    )

    assert sum(isinstance(r, ProjectLimitError) for r in results) == 5
    notes = await store.list_documents(ALICE, project.id)
    assert notes_chars((n.title, n.text) for n in notes) == 3 * size


# --- notes -------------------------------------------------------------------------------


async def test_notes_are_listed_oldest_first_and_edited(store):
    project = await store.create_project(ALICE, "Garden")
    soil = await store.add_document(ALICE, project.id, " Soil ", "Clay")
    plan = await store.add_document(ALICE, project.id, "Plan", "Beds", source="goal")

    assert (soil.title, soil.source, plan.source) == ("Soil", "user", "goal")
    edited = await store.update_document(ALICE, project.id, soil.id, text="Loam")
    assert (edited.title, edited.text, edited.source) == ("Soil", "Loam", "user")
    assert edited.updated_at > soil.updated_at
    assert await store.list_documents(ALICE, project.id) == [edited, plan]
    assert await store.update_document(ALICE, project.id, soil.id) == edited

    assert await store.delete_document(ALICE, project.id, soil.id) is True
    assert await store.delete_document(ALICE, project.id, soil.id) is False
    assert await store.list_documents(ALICE, project.id) == [plan]
    with pytest.raises(ProjectNotFoundError):
        await store.update_document(ALICE, project.id, soil.id, text="gone")


async def test_a_note_source_is_user_or_goal(store):
    project = await store.create_project(ALICE, "Garden")
    with pytest.raises(ValueError, match="source"):
        await store.add_document(ALICE, project.id, "t", "x", source="web")


async def test_nul_characters_are_dropped(store):
    project = await store.create_project(ALICE, "Gar\x00den", "a\x00b")
    note = await store.add_document(ALICE, project.id, "t\x00", "x\x00y")
    assert (project.name, project.topic, note.title, note.text) == ("Garden", "ab", "t", "xy")


# --- goals -------------------------------------------------------------------------------


async def test_goals_are_listed_newest_first_with_their_process(store):
    project = await store.create_project(ALICE, "Garden")
    first = await store.record_goal(ALICE, project.id, "One", "run-1")
    second = await store.record_goal(ALICE, project.id, "Two", "run-2")
    assert first.process_id is None

    await store.set_goal_process(ALICE, "run-1", "proc-1")

    goals = await store.list_goals(ALICE, project.id)
    assert [(g.id, g.goal, g.run_id, g.process_id) for g in goals] == [
        (second.id, "Two", "run-2", None),
        (first.id, "One", "run-1", "proc-1"),
    ]


async def test_an_archived_project_refuses_goals_only(store):
    a = await _alices(store)
    await store.set_archived(ALICE, a.project.id, True)

    with pytest.raises(ProjectArchivedError):
        await store.record_goal(ALICE, a.project.id, "g", "run-2")

    assert [g.run_id for g in await store.list_goals(ALICE, a.project.id)] == ["run-1"]
    # A goal recorded before archiving can still be linked and looked up.
    await store.set_goal_process(ALICE, "run-1", "proc-1")
    assert await store.project_for_run(ALICE, "run-1") == a.project.id
    await store.set_archived(ALICE, a.project.id, False)
    await store.record_goal(ALICE, a.project.id, "g", "run-2")


async def test_a_run_is_recorded_once(store):
    a = await _alices(store)
    other = await store.create_project(ALICE, "Other")
    bobs = await store.create_project(BOB, "Boat")

    for user, project_id in [(ALICE, a.project.id), (ALICE, other.id), (BOB, bobs.id)]:
        with pytest.raises(ValueError, match="already recorded"):
            await store.record_goal(user, project_id, "again", "run-1")
        with pytest.raises(ValueError, match="run_id"):
            await store.record_goal(user, project_id, "no run", "")

    assert await store.project_for_run(ALICE, "run-1") == a.project.id
    assert await store.list_goals(ALICE, other.id) == []


async def test_project_for_run(store):
    a = await _alices(store)
    assert await store.project_for_run(ALICE, "run-1") == a.project.id
    assert await store.project_for_run(ALICE, "run-unknown") is None
    with pytest.raises(ProjectNotFoundError):
        await store.set_goal_process(ALICE, "run-unknown", "proc-1")


# --- the rest ----------------------------------------------------------------------------


async def test_to_dict_is_json_serialisable(store):
    a = await _alices(store)
    archived = await store.set_archived(ALICE, a.project.id, True)
    [goal] = await store.list_goals(ALICE, a.project.id)

    data = json.loads(json.dumps([archived.to_dict(), a.note.to_dict(), goal.to_dict()]))

    assert data[0]["archived_at"] == archived.archived_at.isoformat()
    assert (data[1]["title"], data[1]["source"]) == ("Soil", "user")
    assert (data[2]["run_id"], data[2]["process_id"]) == ("run-1", None)


async def test_in_memory_delete_removes_the_projects_own_rows():
    store = InMemoryProjectStore()
    a = await _alices(store)
    kept = await store.create_project(ALICE, "Kept")

    with pytest.raises(ProjectNotFoundError):
        await store.delete_project(BOB, a.project.id)
    counts = await store.delete_project(ALICE, a.project.id)

    assert counts == {"projects": 1, "documents": 1, "goals": 1}
    assert await store.list_projects(ALICE, include_archived=True) == [kept]
    assert await store.project_for_run(ALICE, "run-1") is None


async def test_the_agent_puts_the_store_in_the_engine_extras(monkeypatch, tmp_path, settings):
    from zebra_agent_web.api import agent_engine, engine

    fake_engine = SimpleNamespace(extras={})

    async def _ready():
        return None

    for name in (
        "_library _metrics _memory _profile _knowledge _ethics_audit _trust _projects "
        "_agent_loop _budget_manager"
    ).split():
        monkeypatch.setattr(agent_engine, name, None)
    monkeypatch.setattr(engine, "ensure_initialized", _ready)
    monkeypatch.setattr(engine, "get_engine", lambda: fake_engine)
    settings.ZEBRA_AGENT_SETTINGS = {
        **settings.ZEBRA_AGENT_SETTINGS,
        "LIBRARY_PATH": str(tmp_path / "library"),
    }
    with pytest.raises(RuntimeError, match="not initialized"):
        agent_engine.get_projects()

    await agent_engine._do_init()

    assert isinstance(agent_engine.get_projects(), DjangoProjectStore)
    assert fake_engine.extras["__project_store__"] is agent_engine.get_projects()

"""E2E: projects on the real database (#361): empty text, large notes, deletion.

CI runs this on a per-pipeline Oracle schema, where "" is NULL and long text is an NCLOB.
"""

from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.e2e


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_project_round_trip_and_deletion():
    from asgiref.sync import sync_to_async
    from zebra.core.engine import WorkflowEngine
    from zebra.core.models import ProcessDefinition, TaskDefinition
    from zebra.tasks.registry import ActionRegistry
    from zebra_agent.projects import MAX_NOTES_CHARS, ProjectBusyError, ProjectNotFoundError
    from zebra_agent_web.api.models import ProcessInstanceModel
    from zebra_agent_web.project_store import DjangoProjectStore
    from zebra_agent_web.storage import DjangoStore

    user_id = 980_000 + uuid.uuid4().int % 10_000
    store, engine = DjangoProjectStore(), WorkflowEngine(DjangoStore(), ActionRegistry())
    project = await store.create_project(user_id, "Garden")
    assert (project.topic, project.instructions) == ("", "")
    assert await store.get_project(user_id, project.id) == await store.update_project(
        user_id, project.id
    )
    big = "x" * MAX_NOTES_CHARS
    note = await store.add_document(user_id, project.id, "", big)
    assert [d.text for d in await store.list_documents(user_id, project.id)] == [big]
    note = await store.update_document(user_id, project.id, note.id, title="Soil", text="Clay")
    assert (note.title, note.text) == ("Soil", "Clay")

    definition = ProcessDefinition(
        id=f"e2e-ask-{uuid.uuid4()}",
        name="Ask",
        first_task_id="ask",
        tasks={"ask": TaskDefinition(id="ask", name="Ask", auto=False)},
        routings=[],
    )
    run_id = str(uuid.uuid4())
    await store.record_goal(user_id, project.id, big, run_id)
    # The goal comes first, so __project_id__ sits far into the stored properties.
    process = await engine.create_process(
        definition,
        properties={
            "goal": big,
            "run_id": run_id,
            "__user_id__": user_id,
            "__project_id__": project.id,
        },
    )
    await engine.start_process(process.id)
    with pytest.raises(ProjectBusyError):
        await store.delete_project(user_id, project.id)

    [task] = await engine.get_pending_tasks(process.id)
    await engine.complete_task(task.id)
    counts = await store.delete_project(user_id, project.id)  # never linked: found by its column

    assert (counts["projects"], counts["documents"], counts["goals"]) == (1, 1, 1)
    assert counts["processes"] == 1
    left = await sync_to_async(ProcessInstanceModel.objects.filter(id=process.id).count)()
    assert left == 0
    with pytest.raises(ProjectNotFoundError):
        await store.get_project(user_id, project.id)

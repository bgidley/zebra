# F10: Data Deletion (REQ-DATA-005)

**GitLab issues**: #10, #361 (projects)
**Status**: Implemented

## Goal & scope

Provide a "delete my data" flow that removes all user-scoped records, locally and immediately. Two modes:

- **Soft delete** (default): marks knowledge entries with `deleted_at`; retained for potential audit. No rows physically removed.
- **Hard delete**: permanently removes every row scoped to `user_id` from all tables. Irreversible.

Ethics audit entries are intentionally excluded from hard delete — they are append-only and serve as an audit trail even under user request (the spec notes user-requested deletion is explicitly allowed but audit log retention is a separate policy decision for later).

Out of scope: cloud sync purge, encryption key wipe, blob filesystem cleanup.

## Data model changes

No new migrations required. The deletion service operates on existing columns:

- `KnowledgeEntryModel.deleted_at` (already exists) — set to now() on soft delete
- All other models are hard-deleted by `user_id` FK filter

## API / interface changes

### REST endpoint

`DELETE /api/user-data/` — deletes the current authenticated user's data.

Query params:
- `hard=true` — physical deletion (default: soft)

Request body (required for hard delete only):
```json
{"confirm": "delete my data"}
```

Response (200):
```json
{
  "user_id": 1,
  "hard": true,
  "totals": {
    "processes": 3,
    "tasks": 7,
    "flows_of_execution": 3,
    "process_locks": 0,
    "workflow_runs": 2,
    "task_executions": 0,
    "workflow_memories": 2,
    "conceptual_memories": 1,
    "knowledge_entries": 5,
    "profile_versions": 1,
    "profiles": 1,
    "projects": 1,
    "project_documents": 2,
    "project_goals": 3,
    "grand_total": 31
  },
  "errors": []
}
```

### Management command

```bash
python manage.py delete_data --user <id_or_username> [--hard] [--yes]
```

- `--user` — integer user ID or username (required)
- `--hard` — physical delete (default: soft)
- `--yes` — skip confirmation prompt

### Service class

`zebra_agent.deletion.DataDeletor` — async service, works via `asgiref.sync_to_async` for ORM access.

```python
from zebra_agent.deletion import DataDeletor

report = await DataDeletor().delete_user_data(user_id=1, hard=True)
print(report.total())  # grand total of affected rows
```

## Control flow

Hard delete order (single atomic transaction):

0. Lock the user's `ProjectModel` rows, then delete `ProjectDocumentModel`, `ProjectGoalModel`
   and `ProjectModel` (#361; first, so lock order matches project-process saves)
1. Collect `process_ids` for user
2. Delete `TaskInstanceModel` where `process_id__in`
3. Delete `FlowOfExecutionModel` where `process_id__in`
4. Delete `ProcessLockModel` where `process_id__in`
5. Delete `ProcessInstanceModel` where `user_id`
6. Delete `WorkflowRunModel` where `user_id` (cascades `TaskExecutionModel`)
7. Delete `WorkflowMemoryModel` where `user_id`
8. Delete `ConceptualMemoryModel` where `user_id`
9. Delete `KnowledgeEntryModel` where `user_id`
10. Collect `profile_ids`, delete `ValuesProfileVersionModel`, then `ValuesProfileModel`

Soft delete: single UPDATE on `KnowledgeEntryModel` setting `deleted_at = now()` where `deleted_at IS NULL`.

## Deleting one project (#361)

`ProjectStore.delete_project(user_id, project_id)` (Django: `project_deletion.py`) is separate
from the user-data modes above and permanent. In one transaction under the project's row lock:

- Finds its processes: goals' `process_id`, `__project_id__`, then children, replays,
  processes naming one in `source_process_id`, and processes sharing a `run_id` (postmortems).
- Refuses (`ProjectBusyError`) if any is not created / complete / failed, or holds a live
  process lock.
- Deletes events, tasks, flows, locks and processes; task executions, runs, workflow memories
  and postmortems by `run_id`; notes, goals and the project.
- Keeps the ethics audit and the LLM spend ledger.
- `DjangoStore.save_process` saves a project's process under the same row lock and will not
  create one for a missing project, so a daemon holding a deleted queued goal cannot restore it.

Not covered (copies that are not linked to the project; see #366): other goals' recalled
history and memory, dream-cycle reports, conceptual memory or knowledge the dream cycle derives,
bug reports about a project run, workflows written for a project goal, and logs.

## Configuration

None — no new settings or env vars.

## Open questions / risks

- Ethics audit entries are excluded from hard delete. If the policy changes, `EthicsAuditEntryModel` has a `user_id` column and deletion support can be added to `_hard_delete_sync`.
- `TaskExecutionModel` CASCADE-deletes when `WorkflowRunModel` is removed. The count in `DeletionReport` does not separately track task executions removed via CASCADE.
- Blob filesystem cleanup (`~/.zebra/blobs/<user_id>/`) is out of scope for this implementation.

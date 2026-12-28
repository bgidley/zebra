## Context

Goals start through `queue_goal()` (daemon) or `AgentLoop.process_goal()` (run now). Follow-up context is
added to prompts by `with_previous_run()`, a pure function over process properties.

## Decisions

### Data (`zebra_agent/projects.py`, `ProjectStore` in `zebra_agent/storage/interfaces.py`)
Dataclasses `Project(id, user_id, name, topic, instructions, archived_at, created_at, updated_at)`,
`ProjectDocument(id, project_id, user_id, title, text, source, created_at, updated_at)` (`source` is
`user` or `goal`), `ProjectGoal(id, project_id, user_id, goal, run_id, process_id, created_at)`.
IDs are UUID strings. `run_id` is unique. Tables `zebra_projects`, `zebra_project_documents`,
`zebra_project_goals`; migration `0040`. Django implementation `DjangoProjectStore`
(`zebra_agent_web/project_store.py`), in `engine.extras["__project_store__"]`.

Every method takes `user_id` first and filters by it; a `None` user raises `ValueError` (fail closed, no
context-variable fallback). A project that is missing or someone else's raises `ProjectNotFoundError`
(same error, so existence does not leak).

```
create_project(user_id, name, topic="", instructions="") -> Project
get_project(user_id, project_id) -> Project
list_projects(user_id, include_archived=False) -> list[Project]
update_project(user_id, project_id, *, name=None, topic=None, instructions=None) -> Project
set_archived(user_id, project_id, archived: bool) -> Project
add_document(user_id, project_id, title, text, source="user") -> ProjectDocument
update_document(user_id, project_id, document_id, *, title=None, text=None) -> ProjectDocument
delete_document(user_id, project_id, document_id) -> bool
list_documents(user_id, project_id) -> list[ProjectDocument]      # oldest first
record_goal(user_id, project_id, goal, run_id) -> ProjectGoal     # refuses an archived project
set_goal_process(user_id, run_id, process_id) -> None
list_goals(user_id, project_id) -> list[ProjectGoal]              # newest first
project_for_run(user_id, run_id) -> str | None
delete_project(user_id, project_id) -> dict[str, int]             # counts; owned by the deletion work
```
Caps, enforced in the store with `ProjectLimitError(ValueError)`: name 200, topic 2,000, instructions
8,000, note title 200, all notes together 20,000 characters, titles included.

### Process properties
- `__project_id__`: set on the root process; copied by `copy_user_properties()`.
- `project_context`: `{name, topic, instructions, notes: [{title, text}]}`, written only by the new
  main-loop step. No `__` prefix, so sub-workflows do not copy it.

### Control flow
1. `queue_goal(..., project_id=None)` and `process_goal(..., project_id=None)`: `record_goal()` first
   (checks ownership), then create the process with `__project_id__`, then `set_goal_process()`; if the project was deleted in between, delete the new process and fail.
   `QueueGoalAction` does the same when its process has a project.
2. New action `load_project_context`, first task of the main loop (v20), so it runs before the ethics input
   gate. It re-checks ownership with `__user_id__`. No project: no-op. Project gone or store missing while
   `__project_id__` is set: the goal fails rather than running without its instructions.
3. `with_project_context(goal, properties)` (`zebra_tasks/agent/project_context.py`) is applied after
   `with_previous_run()` everywhere that is used. Instructions are the user's own; notes are delimited and
   described as reference material, with the delimiters stripped from the text. Text after the goal already
   counts as run text in `goal_exposure()`, so the leak guard covers it.
4. Continue and follow-up (web and API) look up `project_for_run()` of the previous run.

### Goal outcome (`zebra_agent/goal_outcome.py`)
`goal_outcome(process, run=None, waiting=False) -> GoalOutcome(status, error)`, status one of `queued`,
`running`, `waiting`, `succeeded`, `failed`, `rejected`. `ethics_rejection` wins over `COMPLETE`. A missing
process falls back to the run record.
`async project_goal_history(projects, metrics, engine, user_id, project_id, limit=50) -> list[ProjectGoalRow]`
builds the page's rows, newest first: frozen dataclass `ProjectGoalRow(run_id, process_id, goal, created_at,
status, error, workflow_name)`. It lives in the same module.

### Deletion
`delete_project()` refuses (`ProjectBusyError`) while a goal is executing or waiting. Queued goals are deleted. In one
transaction it removes the process trees (found by `ProjectGoal.process_id` and by the indexed `project_id`
column that `save_process` fills from `__project_id__`, so a crash before linking leaves nothing), their tasks,
tokens, locks and events, the runs, workflow memories and postmortems by `run_id`, then the project rows. The
runs are the project's goals plus `llm_agent` tool runs (`__tool_run_id__`). A plain `run_id` property proves
nothing, since a workflow can be given any run's id as an input. The ethics audit is kept, as
for user deletion; the confirmation says so. LLM spend rows hold no text and are kept.
Also kept, and named on the confirmation page: workflow definitions and library files written for a project
goal (shared, #366 makes leaky ones private and deletable with the project), bug reports, dream cycle reports,
and other goals that recalled the project's runs (#366 stops that).

### Pages
`zebra_agent_web/api/project_views.py`, templates `pages/project_*.html`. No nav link. The project's goal
form posts to the existing `run_goal_execute` / `run_goal_queue` views with a `project_id` field, so there is
one submission path. Those answer 404 for a missing or foreign project and 409 for an archived one, before
starting anything.

URL names: `project_list` (`/projects/`), `project_create`, `project_detail` (`/projects/<project_id>/`),
`project_edit`, `project_archive` (POST `archived=1|0`), `project_delete`, `project_note_add`,
`project_note_edit`, `project_note_delete`.

## Risks / Trade-offs
- Until #366, project runs are still recalled by other goals through workflow memory and history. Hence no
  nav entry.
- All notes go into several prompts per goal; the 20,000 character cap bounds the cost.

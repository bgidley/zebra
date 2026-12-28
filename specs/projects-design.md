# Projects (#360)

Status: slice 1 (#361) built, reachable at `/projects/` with no nav entry until #366.

## 1. Goal & scope
A project is one user's workspace for a topic: name, topic, standing instructions, notes, and the goals run in
it. Slice 1 covers the workspace, running and queueing goals, history and deletion. Not included: isolation of
memory and run history (#366), file upload and search (#362), goal series (#363), suggested goals (#364).

## 2. Data model
Migration `0040`: `zebra_projects`, `zebra_project_documents` (`source` `user` / `goal`), `zebra_project_goals`
(unique `run_id`, nullable `process_id`). `ProjectStore` (`DjangoProjectStore`, `InMemoryProjectStore`) is
`engine.extras["__project_store__"]`. Every method needs a `user_id` and fails without one; someone else's
project raises the same `ProjectNotFoundError` as a missing one. Limits (`zebra_agent/projects.py`): name 200,
topic 2,000, instructions 8,000, note title 200, all notes together 20,000 characters.

`zebra_process_instances.project_id` (indexed) is filled from `__project_id__` by `save_process`; deletion uses it
rather than searching the JSON, which Oracle only searches part of.

Process properties: `__project_id__` (root and children, via `copy_user_properties()`), `project_context` (root
only, written when the goal starts), `__plain_goal__` (child: the goal without project text, for the audit),
`__tool_run_id__` (the run an `llm_agent` tool call created).

## 3. Interfaces
- `queue_goal(project_id=)`, `AgentLoop.process_goal(project_id=)`, the `queue_goal` action: all create the
  process through `zebra_agent.project_goals.create_goal_process()`, which records the goal in the project first.
- `run_goal_execute` / `run_goal_queue` take a `project_id` field: 404 missing or foreign, 409 archived.
  Continue and follow-up runs stay in the previous run's project. `POST /api/goals/` has no project field.
- `load_project_context` action; `with_project_context()`; `goal_outcome()` and `project_goal_history()`.
- Pages: `api/project_views.py`, routes `project_*`. Export: `projects.json`.

## 4. Control flow
1. The goal is recorded, its process created with `__project_id__`, then linked. If the project goes in
   between, the process is deleted.
2. The main loop's first step reads the project, so a queued goal uses the instructions and notes as they are
   when it starts. A project that is gone fails the goal.
3. The text follows the goal in the ethics gate, selector, creators and executed workflow. Instructions are the
   user's; notes are delimited as reference material. To the leak guard it is run text.
4. Project goals skip conceptual memory and learned knowledge, which could not be removed with the project.
5. **Outcome**: `queued`, `running`, `waiting`, `succeeded`, `failed`, `rejected`. A process state is not enough:
   an ethics rejection ends `COMPLETE`, and a goal that succeeded can end `FAILED` on a later bookkeeping step.
6. **Deletion** (`project_deletion.py`) is one transaction under the project's row lock. It removes the goals'
   process trees, postmortem processes, replays, runs, workflow memories and postmortems, and refuses while any
   of them is running or waiting. `DjangoStore.save_process` takes the same lock for project processes, so the
   daemon cannot write a deleted goal back, and the engine discards a step's result once its process is gone.
   A stopped goal's step may still write a memory, so a process lock blocks deletion until the engine removes
   it or, after a crash, until it is older than the goal timeout. Workflow YAML cannot set `__project_id__` or
   `__tool_run_id__` on a child; they are only inherited. A `run_id` that a process merely carries is never followed: a workflow can be given any run's id.

Deletion keeps, and the confirmation page names: workflows written for the project's goals, the ethics audit,
bug reports, dream cycle reports, and other goals that recalled the project's runs.

## 5. Configuration
None.

## 6. Open questions / risks
- Until #366 other goals can recall project runs through workflow memory and history.
- The ethics audit's reasoning can quote project text and is never deleted.
- An explicit `add_knowledge` step in a workflow still stores knowledge during a project goal.
- Feedback on a run with no metrics record is no longer added to conceptual memory: it cannot be shown to be
  outside a project.
- All notes go into several prompts per goal; the 20,000 character limit bounds the cost until #362.

## 1. Data (A)
- [x] 1.1 Dataclasses, errors, `ProjectStore` interface
- [x] 1.2 Models, migration 0040, `DjangoProjectStore`, `__project_store__` in extras, tests

## 2. Goal path (B)
- [x] 2.1 `project_id` in `queue_goal()`, `process_goal()` and `QueueGoalAction`; child processes
- [x] 2.2 `load_project_context` action and main loop v20
- [x] 2.3 `with_project_context()` in the ethics gate, selector, creators and executed workflow
- [x] 2.4 Continue and follow-up runs stay in the project (web and API)
- [x] 2.5 Project goals skip conceptual memory and learned knowledge

## 3. Outcome and history (C)
- [x] 3.1 `goal_outcome()` and `project_goal_history()`

## 4. Export and deletion (D)
- [x] 4.1 `delete_project()`
- [x] 4.2 Export and user-data deletion

## 5. Pages (E)
- [x] 5.1 List, create, edit, archive, delete, notes, project page with goal form and history

## 6. Delivery
- [x] 6.1 Independent review of the combined diff
- [x] 6.2 `specs/projects-design.md`, `specs/AGENTS.md`, `specs/zebra-as-is.md`
- [x] 6.3 Full tests, browser check, CI (deploy and outcome review are recorded on #361)

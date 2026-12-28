## Why

Every goal starts from nothing but its own text and shared memory. People work on topics: they want to
set the topic and standing instructions once, keep notes with it, and run goals inside it. (#361, PJ1 of
the Projects track #360.)

## What Changes

- **Projects**: a user-scoped workspace with a topic, instructions and notes, at `/projects/`. The nav
  entry stays hidden until projects are isolated (#366).
- **Goals in a project**: run now or queue. The project's text reaches the ethics gate, selector, creators
  and the executed workflow. It is read when the goal starts.
- Continue and follow-up runs, and goals queued by a project goal, stay in the project.
- **Goal outcome**: one shared check (queued, running, waiting, succeeded, failed, rejected).
- **Delete a project** with its goals, runs, memories and processes; archive only hides it.
- Project goals skip `update_conceptual_memory` and `store_learned_knowledge`: neither record can be
  attributed to a project, so deletion could not remove them (#366 revisits conceptual memory).
- Export and "delete my data" cover the project tables.

## Non-goals

File upload and search (#362), goal series (#363), isolation of runs and memories between projects (#366).

## Capabilities

### New Capabilities
- `projects`: project workspaces, goals run in them, their history and deletion.

## Outcomes

| # | Outcome | How we'll know |
|---|---|---|
| O1 | A goal run in a project follows its instructions and uses its notes; goals with no project behave as before | Prompt-capture tests for "run now" and queued goals; prompts of a goal with no project are unchanged; one real goal in prod |
| O2 | A goal stays in its project when continued or when it queues another goal | Tests on the web and API continue paths and `queue_goal` action |
| O3 | Project history shows each goal's real outcome | One test per status: queued, running, waiting on a person, succeeded, failed, rejected by the ethics gate (which ends COMPLETE) |
| O4 | Another user cannot open, change, delete or run goals in a project | A test that lists every project route from the URL config and gets 404 as a second user, so a new route cannot be missed; both goal paths refuse too |
| O5 | Deleting a project removes its own data, and never cuts off a goal in progress | A marker string is gone from every project, run, memory, postmortem, process, task and event row; queued goals are removed; with a running or waiting goal, deletion is refused with a clear message and nothing changes; the page says what is kept (shared workflows, the ethics audit, and reports or other goals that looked back at the project's runs) |

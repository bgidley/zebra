## Why

Any signed-in user can see, answer, cancel and replay another user's goals through the task and process
pages and their API. Project goals (#361) put a project's instructions and notes in those process
properties, so this leaks project text too. (#370)

## What Changes

- One ownership check (`api/ownership.py`), used by every page, API route and stream that shows or acts
  on a task, a process or a run:
  - a process belongs to the user of its root (top-level) process, so subflows follow their goal;
  - a process whose root has no user belongs to the Zebra's owner;
  - a task marked `owner_only` can also be opened and answered by the Zebra's owner, whoever started it.
- Everyone else gets the same 404 as for an id that does not exist. `/processes/<id>/cancel/` now answers
  404 for a missing process instead of redirecting.
- Lists (`/`, `/tasks/`, nav badge, `/activity/`, `/bugs/`, `/dreams/`, `/api/processes/`,
  `/api/review-tasks/`) show only what the viewer may open.
- The goal progress WebSocket needs a signed-in user and only streams that user's goals. It had no check.
- Bug report reviews are `owner_only`: the Zebra's owner reviews every user's report.
- A process keeps the user it was created with when code without a user (the daemon) saves it again.

## Non-goals

- Fail-closed scoping inside every store (#242). It is much broader; it can reuse this rule.
- A cancel button on the task page (#371); project isolation and nav link (#366).

## Capabilities

### New Capabilities
- `process-ownership`: who may see and act on a task, process or run.

### Modified Capabilities
- `tasks-inbox`: lists only what the viewer can act on.
- `bug-report`: the owner reviews; other users see only their own reports.
- `dream-cycle-history-page`: only the owner sees cycles that are not their own.

## Outcomes

| # | Outcome | How we'll know |
|---|---|---|
| O1 | A second signed-in user who has the id of my task, process or run gets the same 404 as for an id that does not exist, on every page, API route and the progress WebSocket, and nothing changes. A signed-out visitor gets nothing | A test takes the routes from the URL config and the WebSocket routes, calls each one as a second user with a real and a missing id, compares the answers and checks no process or task changed; ids posted in a form are tested by name. Each route also succeeds for the goal's own user. The test fails when a task, process or run route is not covered |
| O2 | No list shows another user's goals: `/`, the nav badge, `/tasks/`, `/activity/`, `/bugs/`, `/dreams/`, `/api/processes/`, `/api/review-tasks/` | A marker string in one user's goal is absent from each list for the second user and present for the first; the badge count is 0 and 1 |
| O3 | I can still see, answer, cancel and replay my own goals, including tasks in subflows that carry no user, and a replay stays mine | Tests for a user who is not the Zebra's owner, with a task two subflows down |
| O4 | Processes with no user (including old ones) are visible only to the Zebra's owner. The owner can find and answer tasks marked `owner_only` (approval of an imported workflow, bug report review) on another user's goal, but not open that goal; the goal's user cannot answer them | Tests as owner, as the goal's user and as a third user |
| O5 | The daemon and engine still see every user's goals, and a goal keeps its user after the daemon saves it. A web request without a user never gets the daemon's view | An integration test: a goal waits on a person, its user answers, the daemon's view completes it, the user is unchanged; one goal in prod |

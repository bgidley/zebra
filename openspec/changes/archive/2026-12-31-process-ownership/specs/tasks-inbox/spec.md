## MODIFIED Requirements

### Requirement: Tasks inbox page
`/tasks/` SHALL render an inbox page (not a redirect) listing every item waiting on the viewer, oldest first: READY human (`auto: false`) tasks whose process is not COMPLETE or FAILED, and tasks flagged for manual review by recovery. An item SHALL be listed only for the user who can act on it: the user the goal belongs to, or the Zebra's owner when the task is `owner_only` or the goal has no user. Each row SHALL show the task name, its goal, its workflow and how long it has waited. A human row SHALL link to `/tasks/<task_id>/`. A review row SHALL offer Retry and Fail. The goal SHALL link to the run detail page when the item has a run, otherwise to the root process trace, and SHALL be plain text when the viewer may not open the goal. When nothing is waiting the page SHALL say so.

#### Scenario: Only waiting items are listed
- **WHEN** one running goal waits on human task `ht-1`, another running goal has only an auto task in flight, and a third goal's task is flagged for manual review
- **THEN** `/tasks/` returns 200 and lists `ht-1` (linking to `/tasks/ht-1/`) and the flagged task (with Retry and Fail), and nothing for the second goal

#### Scenario: Oldest first
- **WHEN** two human tasks are waiting, created an hour apart
- **THEN** the older task is listed first

#### Scenario: Finished process
- **WHEN** a READY human task belongs to a process that is COMPLETE or FAILED
- **THEN** it is not listed

#### Scenario: Agent run over, process still waiting
- **WHEN** a goal's process is RUNNING with a READY human task but no in-progress run record
- **THEN** the task is listed

#### Scenario: Nothing waiting
- **WHEN** no item is waiting
- **THEN** the page shows an empty state saying nothing is waiting on you

#### Scenario: Store failure
- **WHEN** loading tasks raises an error
- **THEN** the page returns 200 with a message that tasks could not be loaded, and the error is logged

#### Scenario: Another user's goal
- **WHEN** another user's goal waits on a task that is not `owner_only`
- **THEN** it is not listed, and the badge and the dashboard strip do not count it

### Requirement: Bulk actions follow the inbox
Bulk answer and clear SHALL act only on items the inbox lists for the user. Tasks marked `owner_only` SHALL NOT be answered together. An `owner_only` task on another user's goal SHALL NOT be cleared: clearing stops the goal, which is not the owner's, so the owner answers it instead.

#### Scenario: Id not in the inbox
- **WHEN** a submitted id is unknown, already answered, on a finished process or on another user's goal
- **THEN** it is ignored

#### Scenario: Owner-only task
- **WHEN** a user who is not the owner clears an `owner_only` task
- **THEN** the task is unchanged

#### Scenario: Owner-only task on another user's goal
- **WHEN** the Zebra's owner clears an `owner_only` task on another user's goal
- **THEN** the task and the goal are unchanged

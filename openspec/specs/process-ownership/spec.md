# process-ownership Specification

## Purpose
Only the user a goal belongs to can see and act on its tasks, processes and runs; work with no user belongs to the Zebra's owner.

## Requirements

### Requirement: A process belongs to the user of its root process
The web layer SHALL decide access to a process, and to its tasks, by the user of its top-level process. A process whose top-level process has no user SHALL belong to the Zebra's owner (`commons_identity.is_owner`).

#### Scenario: Subflow without a user
- **WHEN** a goal of user A waits on a task in a subflow that carries no user
- **THEN** A can open and answer the task, and user B cannot

#### Scenario: Process with no user
- **WHEN** a top-level process has no user
- **THEN** the Zebra's owner can open it and any other user cannot

### Requirement: Others get the same 404 as for a missing id
Every page, API route and stream that takes a task, process or run id SHALL answer a user who may not see it exactly as it answers an id that does not exist, with status 404 (a refused handshake for the WebSocket), and SHALL change nothing. A test SHALL take these routes from the URL configuration and fail when one is not covered.

#### Scenario: Another user's id
- **WHEN** user B requests any such route with the id of user A's task, process or run
- **THEN** the answer is 404, the same as for an unknown id, and no process or task changes

#### Scenario: Bulk cancel
- **WHEN** user B posts user A's process id to `/processes/bulk-cancel/`
- **THEN** the process is skipped, as an unknown id is

### Requirement: Lists show only what the viewer may open
`/`, `/activity/`, `/api/processes/` and `/api/review-tasks/` SHALL list only tasks and processes the viewer may open.

#### Scenario: Another user's waiting goal
- **WHEN** user A's goal waits on a task
- **THEN** it is in A's lists and not in B's

### Requirement: The owner can answer tasks meant for them
A task whose definition sets `owner_only` SHALL be open to the Zebra's owner whoever started the process. This SHALL NOT open the process itself to them.

#### Scenario: Approval of an imported workflow
- **WHEN** user B's goal asks for approval to run an imported workflow
- **THEN** the owner can open and answer that task, gets 404 for B's process, and B gets 403 on answering

### Requirement: The engine and daemon see every process
Store methods used without a request user SHALL NOT be filtered, and saving a process without a user SHALL keep the user it was created with.

#### Scenario: Daemon saves a user's process
- **WHEN** a process created in user A's request, with no `__user_id__` property, is saved by the daemon
- **THEN** it still belongs to A

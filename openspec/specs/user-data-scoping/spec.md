# user-data-scoping Specification

## Purpose
Who may read which stored rows, what happens when a read names nobody, and who may add a passkey.

## Requirements

### Requirement: One visibility rule
Every Django store read of user data SHALL return only the rows whose user is the viewer. Rows with no user SHALL be returned to the Zebra's owner (`commons_identity`) and to processes that have no user, and to nobody else. A subflow's process, tasks and events SHALL follow the user of its root process.

#### Scenario: Two users
- **WHEN** users A and B each have goals, memories, lessons, knowledge, projects and ethics audit entries
- **THEN** no page, API route or export opened as A contains anything of B's, whether or not A is the Zebra's owner

#### Scenario: Row with no user
- **WHEN** a memory, run or process has no user
- **THEN** the Zebra's owner sees it and a member does not

### Requirement: Reads fail closed
A Django store read with no viewer, no signed-in request user and no `system=True` SHALL raise `ViewerRequiredError` and log it as an error. Passing both a viewer and `system=True` SHALL raise `ValueError`.

#### Scenario: Forgotten viewer
- **WHEN** background code reads a store without naming a viewer
- **THEN** the read raises and returns no rows

#### Scenario: New caller
- **WHEN** code outside the web request files calls a store read naming neither a viewer nor `system=True`
- **THEN** a test fails and names the call

### Requirement: Goals work as their submitter
Task actions SHALL read stores as the user of the process's root, taken from the stored process and not from a property a workflow can set, and SHALL store what they learn under that user. Upkeep over every user's rows SHALL be possible only from a process that has no user.

#### Scenario: Goal run by the daemon
- **WHEN** the daemon runs a goal of A's while B has similar memories, lessons and runs
- **THEN** only A's are given to the model, and the new conceptual memory belongs to A

#### Scenario: Another user resumes the goal
- **WHEN** the Zebra's owner approves a step on A's goal and the goal carries on inside the owner's request
- **THEN** the following steps read A's memory and knowledge, and the memories, knowledge, runs, spend and processes they create belong to A

#### Scenario: Upkeep action in a user's workflow
- **WHEN** a user's workflow runs a dream-cycle action such as memory compaction
- **THEN** it sees only that user's rows

### Requirement: A process keeps its owner
The store SHALL set a process's user when the process is created and SHALL NOT change it on later saves.

#### Scenario: Saved during another user's request
- **WHEN** a process of A's is saved by the daemon or during a request of B's
- **THEN** it still belongs to A

### Requirement: Clearing memories is per user
`clear_conceptual_memories` SHALL remove only the rows the viewer may see, unless called with `system=True`.

#### Scenario: One user clears
- **WHEN** A's conceptual memories are cleared
- **THEN** B's remain

### Requirement: Passkeys only for one's own account
Once any passkey exists, registration SHALL be accepted only from a signed-in user and only for their own username, checked when it begins and again when it completes. With no passkeys registered, set-up and recovery SHALL stay open. A challenge SHALL be valid only for the purpose and username it was issued for.

#### Scenario: Another username
- **WHEN** a signed-in user begins or completes registration for a new or another user's username
- **THEN** the answer is 403 and no user or passkey is created

#### Scenario: A further passkey
- **WHEN** a signed-in user registers a passkey for their own username
- **THEN** it is added to their account

#### Scenario: Recovery
- **WHEN** no passkeys exist
- **THEN** a passkey can be registered for the existing account without signing in

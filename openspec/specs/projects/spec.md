# projects Specification

## Purpose
A project is one user's workspace for a topic: standing instructions, notes and the goals run in it. This
spec covers who can reach a project, how its text reaches a goal, its history, and its deletion.

## Requirements

### Requirement: User-scoped projects
A signed-in user SHALL be able to create, edit, archive and list projects, each with a name, topic, instructions and notes. Every read and write SHALL be filtered by the owner, and another user's project SHALL look the same as a missing one.

#### Scenario: Another user's project
- **WHEN** user B opens, edits, deletes or starts a goal in user A's project
- **THEN** the response is 404 and nothing changes

#### Scenario: Notes over the cap
- **WHEN** a note would take the project's notes past 20,000 characters
- **THEN** it is refused with a message naming the limit

### Requirement: Goals use their project
A goal run in a project SHALL give the ethics gate, workflow selector, workflow creators and executed workflow the project's topic, instructions and notes as they are when the goal starts. Notes SHALL be delimited as reference material. The stored goal text SHALL be unchanged.

#### Scenario: Queued goal
- **WHEN** a goal is queued in a project, the instructions are edited, and the daemon then starts the goal
- **THEN** the prompts contain the edited instructions and the notes

#### Scenario: Goal outside the project
- **WHEN** the same goal runs with no project
- **THEN** no prompt contains the project's text

#### Scenario: Project deleted before the goal starts
- **WHEN** a goal's project no longer exists when it starts
- **THEN** the goal fails with an error naming the reason

### Requirement: Goals stay in their project
Continue and follow-up runs of a project run, and goals queued by a project goal, SHALL belong to the same project.

#### Scenario: Continue a project run
- **WHEN** a user continues a project run from the web page or the API
- **THEN** the new run has the same project and appears in its history

### Requirement: Truthful goal history
The project page SHALL list its goals with one of the outcomes queued, running, waiting, succeeded, failed or rejected.

#### Scenario: Ethics rejection
- **WHEN** an ethics gate rejects a project goal, so its process ends COMPLETE with no run record
- **THEN** the goal shows as rejected, with the reason

### Requirement: Project deletion
Deleting a project SHALL remove its notes, goals, runs, workflow memories, postmortems and processes, after confirmation, and SHALL be refused while one of its goals is running or waiting. Project goals SHALL NOT update conceptual memory or learned personal knowledge.

#### Scenario: Nothing left
- **WHEN** a project whose notes, goals and results contain a marker is deleted
- **THEN** no project, run, memory, postmortem, process, task or event row contains the marker

#### Scenario: Goal still running
- **WHEN** the owner deletes a project with a running goal
- **THEN** it is refused and nothing is removed

### Requirement: Export and user deletion cover projects
The data export SHALL include the user's projects, notes and project goals, and a hard delete of the user's data SHALL remove them.

#### Scenario: Export then delete
- **WHEN** a user with a project exports and then hard-deletes their data
- **THEN** the export contains the project and no project row remains for the user

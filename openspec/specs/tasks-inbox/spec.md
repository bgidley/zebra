# tasks-inbox Specification

## Purpose
One place to see everything waiting on a person, and to answer or clear it, one task at a time or several at once.

## Requirements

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

### Requirement: One source for what needs you
The inbox page, the nav needs-you badge and the dashboard Needs-you strip SHALL all be built from one read model (`inbox_items`), so their counts agree.

#### Scenario: Counts agree
- **WHEN** there is a mix of running goals with human tasks, finished processes with leftover READY tasks and review-flagged tasks
- **THEN** the badge count equals the number of inbox rows, which equals the number of items behind the dashboard strip

### Requirement: Answer tasks together
The inbox SHALL let the user select several human tasks that ask the same question and answer them with one form. Tasks ask the same question only when their workflow, task, editable fields, prefilled values and routes are the same. The form SHALL show each task's goal, title, read-only details and earlier task outputs, as its own page does. Answers SHALL be sent in the background, and a task being answered SHALL NOT be listed in the inbox. A task whose answer could not be stored SHALL be listed again.

#### Scenario: One answer for the same question
- **WHEN** the user selects three tasks asking the same question and submits one valid answer
- **THEN** each task is completed with that answer and its goal carries on

#### Scenario: Different questions
- **WHEN** a submitted selection contains tasks that ask different questions
- **THEN** the response is 409 and no task is changed

#### Scenario: Invalid answer
- **WHEN** a required field is missing
- **THEN** the form is shown again with the error and no task is changed

#### Scenario: One answer fails
- **WHEN** completing one of the selected tasks raises an error before its answer is stored
- **THEN** the other tasks are still answered and the failed one is listed again

#### Scenario: The workflow cannot move on
- **WHEN** an answer is stored but its process cannot be locked to carry on
- **THEN** the task is put back and listed again

#### Scenario: Goal hangs after the answer
- **WHEN** a goal is still running after the goal time limit
- **THEN** it is failed and the remaining answers are sent

### Requirement: Malformed forms do not hide the inbox
A task whose form is malformed SHALL still be listed and SHALL be clearable, but not answerable together with others.

#### Scenario: Malformed form
- **WHEN** one waiting task's schema has `required: null`
- **THEN** the inbox lists it along with every other item

### Requirement: Clear tasks
The inbox SHALL let the user clear any selection of items after a confirmation. Clearing SHALL fail each item's process and its unfinished ancestors, and SHALL leave items that were not selected unchanged.

#### Scenario: Clear a mixed selection
- **WHEN** the user clears one human task and one interrupted task
- **THEN** both processes are FAILED, neither is listed, and other items still are

#### Scenario: Task in a subflow
- **WHEN** the user clears a task in a subflow its parent goal is waiting for
- **THEN** both are FAILED and no further step of the parent runs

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

## ADDED Requirements

### Requirement: Answer tasks together
The inbox SHALL let the user select several human tasks that ask the same question and answer them with one form. Tasks ask the same question only when their workflow, task, editable fields, prefilled values and routes are the same. The form SHALL show each task's goal and read-only details. Answers SHALL be sent in the background, and a task being answered SHALL NOT be listed in the inbox. A task whose answer could not be stored SHALL be listed again.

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

### Requirement: Clear tasks
The inbox SHALL let the user clear any selection of items after a confirmation. Clearing SHALL fail each item's process and its unfinished ancestors, and SHALL leave items that were not selected unchanged.

#### Scenario: Clear a mixed selection
- **WHEN** the user clears one human task and one interrupted task
- **THEN** both processes are FAILED, neither is listed, and other items still are

#### Scenario: Task in a subflow
- **WHEN** the user clears a task whose process has a running parent
- **THEN** the parent is FAILED too

### Requirement: Bulk actions follow the inbox
Bulk answer and clear SHALL act only on items the inbox lists for the user. Tasks marked `owner_only` SHALL NOT be answered together, and SHALL be cleared only by the Zebra's owner.

#### Scenario: Id not in the inbox
- **WHEN** a submitted id is unknown, already answered or on a finished process
- **THEN** it is ignored

#### Scenario: Owner-only task
- **WHEN** a user who is not the owner clears an `owner_only` task
- **THEN** the task is unchanged

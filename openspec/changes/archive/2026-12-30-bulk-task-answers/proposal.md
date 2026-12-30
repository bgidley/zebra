## Why

The tasks inbox can only be handled one task at a time. One failing routine asks the same question every
day: on 2026-12-30 prod had 21 items waiting, 12 of them the same "I'm stuck" question from the news
routine and 6 improvement requests to review. Tasks that no longer matter cannot be cleared from the inbox.

## What Changes

- `/tasks/` rows get checkboxes, "Select all", and one "Select" link per question asked more than once.
- **Answer together**: one form for a selection of tasks that ask the same question.
- **Clear**: stop the goals of the selected tasks, after a confirmation.

## Non-goals

A cancel button on a single task's page (#371), per-user ownership (#370), stopping a routine from asking
the same question every day.

## Capabilities

### Modified Capabilities
- `tasks-inbox`: bulk answer and bulk clear.

## Outcomes

| # | Outcome | How we'll know |
|---|---|---|
| O1 | I can answer several tasks that ask the same question with one form, and each goal carries on with that answer | Tests: one answer reaches every selected task's process with its route; one task failing does not stop the others |
| O2 | An answer never reaches a different question: tasks can be answered together only when their editable fields, choices and prefilled values are the same, and I can read each task's own details before answering | Tests: a mixed selection is refused and changes nothing; the page shows each task's read-only text |
| O3 | I can clear any selection, including interrupted tasks, after a confirmation; their goals are stopped and leave the inbox, badge and dashboard | Tests for human, interrupted and subflow tasks; the ids not selected are untouched |
| O4 | The page returns at once after a bulk answer, and tasks being answered are not offered again; any that could not be answered come back | Tests with a slow and a failing workflow, and a double submit |
| O5 | The bulk routes act only on what the inbox shows the signed-in user, and owner-only tasks stay the owner's | Tests: an id not in the inbox is ignored; a non-owner cannot answer or clear an owner-only task |

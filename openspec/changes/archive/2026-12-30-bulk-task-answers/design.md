## Same question

`question_key` (in `api/bulk_tasks.py`) hashes the workflow name, the task id, the resolved editable fields
(type, choices, limits, prefilled values), the required list and the named routes. Read-only fields are left out: they are
what differs between tasks, so the answer page shows them per task. The key is computed on the server when
the page is shown and again when the answer is posted; a mixed selection is a 409 and changes nothing.
Two versions of a workflow share a key when the question did not change.

## Answering

`complete_task` runs the rest of the goal, so answers are sent in the background, three goals at a time.
Tasks being answered are held in memory and hidden by `inbox_items`, so the page, badge and dashboard agree
and a second submit finds nothing to answer. If the server restarts, or an answer fails before it is stored,
the task is still READY and shows up again. Nothing is lost and nothing needs a new table.

## Clearing

A cleared task's process and its unfinished ancestors are failed, like "Fail" on an interrupted task
(`manual_review.fail_run`). Children are failed by the engine.

## Who may

Both routes accept ids only from `inbox_items`, so they follow whatever the inbox shows. #370 scopes that
to the user. Owner-only tasks cannot be answered together, and only the owner can clear them.

## Risks

Answering "retry" on many tasks runs many goals; the page says so before sending.

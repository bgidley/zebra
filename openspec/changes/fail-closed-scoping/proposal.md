## Why

Every Django store filters by the signed-in user only when a web request is in progress. Anything else
(the daemon, routines, commands, a missed code path) reads every user's rows. That must end before a
second person uses a Zebra. (#242, REQ-USR-002, REQ-DATA-001)

## What Changes

- **One rule, one helper**: `visible_to(qs, viewer)`. A user sees their own rows; rows with no user are
  seen only by the Zebra's owner (the rule #370 sets for processes).
- **Fail closed**: a Django store read with no viewer and no `system=True` raises `ViewerRequiredError`.
  A web request's user stays the default.
- **Goals read as their submitter**: task actions pass the process's user (a child process: its root
  goal's). Zebra-wide upkeep (dream cycle, compaction, budget, recovery) says `system=True`, with a reason.
- **Interfaces**: the abstract stores take `viewer` and `system`; every implementation accepts them.
- `clear_conceptual_memories` clears one user's rows, not everybody's.
- Conceptual memories learnt by daemon-run goals are stamped with their user (they had none).
- `zebra_llm_spend.user_id`, taken from the root process.
- **Passkeys**: a signed-in user can add a passkey only to their own account; the check is repeated when
  the registration completes.
- **Two pages that always failed** and that the walk opens: `GET /api/runs/` and `/knowledge/create/`.

## Non-goals

Task and process pages, inbox and WebSocket (#370, merged first), sharing and members (#59), member invites (#59), project isolation (#366), postmortems in deletion and
export (#367), Oracle VPD.

## Capabilities

### New Capabilities
- `user-data-scoping`: who may read which stored rows, and what happens when nobody is named.

### Modified Capabilities
- `llm-spend-ledger`: spend rows carry the goal owner.

## Outcomes

| # | Outcome | How we'll know |
|---|---|---|
| O1 | One user sees nothing of another's anywhere in the web app or API | An end-to-end test gives A and B goals, memories, knowledge, postmortems and audit entries, then walks every GET route in the URL config plus the export as A (once as an ordinary user, once as the Zebra's owner) and never finds B's marker; a new route is covered automatically. Runs on SQLite, PostgreSQL and Oracle |
| O2 | A goal the daemon runs for A recalls only A's memories, lessons, knowledge and history, and what it learns is A's | A test runs a goal through the daemon tick with both users' memories in the store and checks the text given to the model and the rows written |
| O3 | A store read that names nobody fails loudly instead of returning everyone's rows | Every Django store read method, listed from the class, raises without a viewer; a source scan fails on any caller outside a web request that names neither a viewer nor `system=True` with a reason |
| O4 | Prod keeps working for the owner: goals, routines, recovery and budget run, and no existing row is lost or handed to someone by guesswork | Full test suite; rows with no user stay as they are and visible to the owner; after the deploy, web and daemon logs show no `ViewerRequiredError` and the pages and budget still load |
| O5 | A signed-in user cannot create an account or add a passkey to someone else's | Tests for a new and for another user's username at both steps; first-user setup, recovery with no passkeys, and adding one's own passkey still work |

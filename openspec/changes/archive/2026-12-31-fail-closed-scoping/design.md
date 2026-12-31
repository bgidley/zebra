## Context

Django stores filtered by the request user from a ContextVar. With no request (daemon, routines, commands)
the filter was skipped and a read returned everyone's rows. #370 fixed task and process pages with an
ownership check in the web layer; this change puts the same rule in the stores.

## Decisions

**Signature.** Every read of user data takes `viewer: int | None = None, system: bool = False`. In Django
stores the order is: `system=True` → all rows; `viewer` → that user's; neither → the request user; nobody →
`ViewerRequiredError`. Many callers catch store errors and carry on, so it is also logged as an error.
In-memory, SQLite and Postgres library stores hold one person's data: they filter when a viewer is given and
return everything otherwise.

**Rows with no user** go to the Zebra's owner only (the rule of #370), not to all members as the household
design had it. A process with no user reads as `UNOWNED` (0): only rows with no user.

**Who owns a process** is asked of the store (`process_owner`): the stored user of the root process.
`__user_id__` in properties is not trusted for this, since a workflow can write properties. `save_process`
sets the owner at creation only. `api/ownership.py` uses the same call, so there is one rule.

**Whoever's request it is** (#381). A goal can resume inside another user's request, when the owner approves
one of its steps. The engine runs every action inside `store.acting_for(process)`; the Django store makes the
process's owner the current user meanwhile, so rows written with no user, and processes started without one,
are the goal's user's too. Knowledge, trust and ethics-record actions still take the user from
`__user_id__` (#384).

**Upkeep** (`maintenance_scope`): the dream cycle and compaction read everybody's rows only when their
process has no user. The same action in a user's workflow sees that user's rows.

**Shared, so not scoped:** workflow definitions, values taxonomy, gym scores, routine runs, Commons data.

## Existing data

| Rows | Decision |
|---|---|
| Subflows with no user, root has one | Given the root's user (0042) |
| Spend whose root process exists and has a user | Given that user (0042) |
| Spend whose process is gone, or whose root has no user | Stays without a user; counts in the budget; no page shows it per user |
| Memories, runs, lessons, knowledge with no user | Left as they are; only the owner sees them. Goals no longer recall them, except goals with no user |

Nothing is deleted and no row that has a user changes. The reverse migration of 0042 is a no-op.

## Caller audit: every `system=True`

| Where | Why |
|---|---|
| `zebra/core/engine.py`, `storage/base.py` | The engine runs every user's processes, by id |
| `scheduler/` (`goal_queue`, `goal_tracker`, `loop`, `builder_watch`), `loop.py`, `human_tasks.py` | The daemon serves one queue for all users |
| `budget.py`; `commons/dream.py` import cap | One wallet: everybody's spend counts |
| `metrics.py` `run_process_ids`, ledger totals of a run | Ids and cost of the caller's own tree |
| `goal_outcome.py` | Loads by the ids a user's project goal names, then refuses another user's |
| `agent/curator.py`, `commons/{sync,offer_actions,sync_actions,dream}.py` `get_stats` | Counts per workflow; the library is shared |
| `agent/project_context.py` `is_project_run` | Answers yes or no; no content |
| `agent/execute_workflow.py`, `agent/gym.py`, `subtasks/{parallel,wait}.py`, `commons/guard.py` | A process's own children or journal |
| `maintenance_scope` users: `compact_memory`, `improvements`, `analyzer`, `knowledge/review`, `commons/dream` | Upkeep, only when the process has no user |
| `direct_run.py`, `replay.py`, `cli.py`, commands (`cleanup_stale`, `commons_import`, `commons_offer`, `compact_memory`, `run_workflow`) | The operator at the host's shell |
| `api/onboarding*.py` | Visitors have no account; access is by a secret signed token |
| `api/ownership.py`, `api/inbox.py` | Check ownership themselves, so that `owner_only` tasks reach the owner |
| `api/views.py` health and metrics | Queue depth, a number, served without sign-in |

Everything else names the viewer (task actions through `process_viewer`) or is a web request, whose user is
the default. `test_fail_closed_scoping.py` scans the source for callers outside web requests that name
neither.

## Passkeys

`begin_register` let any signed-in user register for any username, and `complete_register` checked nothing, so
a member could create accounts or add a passkey to the owner's. Now only one's own username is accepted, at
both steps. With no passkeys at all, registration stays open (first set-up, and
recovery after an RP ID change). Whoever reaches the page first in that state can claim an account; that was
so before and is left alone so the owner can never be locked out.

## Known gaps (outcome review)

- A dream cycle stores excerpts of every user's runs on its own process, which the Zebra's owner may open (#385).
- A workflow that writes `__user_id__` can recall another user's knowledge and queue a goal as them (#384).

## Risks

- A caller missed by the scan fails instead of leaking. The logs say which (`ViewerRequiredError`).
- `scripts/zebra-feedback.sh` goals have no user, so they recall only rows with no user.
- Project isolation (#366) can extend `visible_filter`; sharing (#59) too.

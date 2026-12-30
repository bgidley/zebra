## Context

`load_process`, `load_task`, `get_ready_tasks` and `get_running_tasks` are shared by web views, the engine
and the daemon, and are not user-scoped. Views used them directly. List methods such as
`get_running_processes` filter on the `user_id` column when a request user is set.

## Decisions

**Check in the web layer, not the store.** The engine and daemon call the same store methods with no user
and must see everything. `api/ownership.py` holds the rule; views ask it for a process, task or run and get
`None` when it is missing *or* not theirs, so one branch gives one 404.

**The root process decides.** Subflows often carry no user, or the user whose request happened to save
them. Ownership climbs `parent_process_id` to the top. The user is `__user_id__` in the root's properties,
else its `user_id` column (older rows have only that). A cycle or a missing parent stops the climb there.

**Which owner.** The code has two notions:
- `commons_identity.is_owner`: the configured `ZEBRA_COMMONS_OWNER_USERNAME`, else the stored first user;
- `resolve_routine_user(None)`: first active superuser, else first active user; decides who routine goals
  *run as*.

`is_owner` is used: `owner_only` tasks already refuse everyone else with it, so using the other could show
the owner's tasks to someone who then may not answer them. Routine goals carry their user, so they are not
affected. If the configured username names no user there is no owner, and processes with no user are visible
to nobody (fail closed; the error is already logged).

**`owner_only` tasks on another user's goal.** The owner gets the task (form, submit, API task detail and
complete) but not the process, trace or run. The user who started the goal can open it, and is refused with
403 as before. The inbox lists it for the owner only, since only they can act on it, and shows the goal
without a link when it is not the owner's.

**Bug reports.** A report belongs to its reporter, so with the rule alone the owner could no longer review
it. Its review task becomes `owner_only` (workflow version 2), and `/bugs/` shows the owner all reports.

**`/dreams/`.** Cycles are system work: the owner sees all, others only ones they own.

**Runs.** A run id is a goal by another name, so run pages, ratings, feedback and the WebSocket use the
same rule. `DjangoMetricsStore.get_run` still returns runs with no user to anyone; the views narrow that to
the owner, and #242 should move it into the store.

**WebSocket.** `asgi.py` had no auth middleware, so the socket was open to anyone with a run id. It now
uses `AuthMiddlewareStack` and sets the request-user context, and refuses the handshake for a run that is
missing or not the user's. A goal that has just started has no record yet, so its user is kept in memory
with its background task.

**Keeping the user.** `save_process` rewrote `user_id` on every save from the properties or the request
user, so a daemon save cleared it. It now sets the fallback only when the row is created.

## Relation to #242

#242 asks for a viewer on every store read, and memory, knowledge and spend scoping too. It is kept
separate. This change fixes the reported holes with one rule #242 can move into `visible_to()`.

## Risks

- Each ownership check loads the parent chain (short: goals are two or three deep). List pages cache it.
- New routes must use the check: the route-inventory test fails for any uncovered one.

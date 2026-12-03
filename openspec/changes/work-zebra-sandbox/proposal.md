## Why

The work Zebra (#334) must run on the corporate Mac with no access to the laptop beyond a
`127.0.0.1` port and one read-only folder, on Postgres, as a database role that cannot change the
schema (#336, WZ2). The egress proxy (WZ3), the Bedrock provider (WZ1) and the token bridge (WZ6)
exist; nothing brings them up together yet.

## What Changes

- **Least-privilege Postgres roles.** `deploy/mac-container/pg/roles.sql` (psql, idempotent, run
  by the superuser): `zebra_owner` owns the database and schema; `zebra_app` is DML only (no DDL,
  no TEMP, not superuser, not in `pg_execute_server_program` / `pg_read_server_files` /
  `pg_write_server_files`); default privileges give the app every table the owner creates.
  `CREATE EXTENSION vector` runs there as the superuser.
- `db_config.py`: `ZEBRA_PG_MIGRATE_USER` / `ZEBRA_PG_MIGRATE_PASSWORD` are used for `manage.py
  migrate` (the only DDL command); every other process connects as `PGUSER`.
- CI `unit-postgres` (now pgvector **pg17**, the work image): roles.sql, migrate as the owner, then
  the web unit suite as `zebra_app` in that database (`ZEBRA_TEST_DB_EXISTING=1`, flush by DELETE);
  `test_pg_least_privilege.py` asserts DDL is refused.
- **`deploy/mac-container/zebra-work.sh up|down|upgrade|status|backup|uninstall`** for Apple
  `container` (default) or Podman (`ZEBRA_WORK_RUNTIME=podman`): internal network, pg, one-shot
  migrate (owner) and embed (app), web on `127.0.0.1:8100` and daemon (via `with-extra-ca.sh`,
  #341) as `zebra_app`, egress on the internal and default networks, read-only roots with tmpfs,
  `--rm` app containers, named volumes, only the bridge folder mounted (`:ro`), `work.env` passed
  as an env file. `upgrade` keeps `:previous` and rolls back on a failed health check.
- `com.zebra.work.plist` (`up` at login) and `work.env.example`.
- Image/entrypoint: `ZEBRA_SKIP_SETUP=1` (no migrate / collectstatic in web), `ZEBRA_LOG_FILES=0`
  (console-only logging). No embedding model is baked in: #306 (pgvector embeddings) is not
  implemented yet; see design.
- Docs: WZ2 in `specs/work-zebra-mac-design.md`; runbook (install, upgrade, backup and restore,
  sleep, uninstall, macOS spike checklist, Linux/podman rehearsal); `zebra-as-is.md`; CLAUDE.md.

## Non-goals

pgvector embeddings themselves (#306); the macOS spike and a fresh-Mac `up` (owner, on the Mac);
pairing with the home Zebra (WZ5, #339). Prod (Oracle, Quadlet) is unchanged.

## Outcomes

Revised after Zebra's feedback (owner secret, default privileges, forward-only migrations,
operator errors, a real restore, CA moved into O3). The Mac checks are **owner checks, not gating
for this change**: their results go into the runbook's spike checklist.

| # | Outcome | How we'll know |
|---|---------|----------------|
| O1 | Web and daemon reach Postgres only as a DML-only role that holds no owner secret; DDL from it is refused; migrations succeed as the owner and the app can use every table they create | CI `unit-postgres`: roles.sql, `migrate` as `zebra_owner`, then the whole web unit suite as `zebra_app` on the migrated tables (default privileges) with `test_pg_least_privilege.py` (CREATE / ALTER / DROP / TRUNCATE / TEMP / EXTENSION / COPY PROGRAM refused, role flags all false) passing; stub test: `app.env` has no owner password; rehearsal: DDL from inside the running web refused, no owner password in web/daemon env |
| O2 | One `zebra-work.sh up` takes an empty machine to a healthy sandboxed Zebra (web, daemon, Postgres with the `vector` extension, egress); a second `up` stays healthy; a taken port or missing `work.env` fails with a clear message | Linux/podman rehearsal recorded in the runbook (health 200 on `127.0.0.1` only, both runs); stub tests for the error messages. Owner check on the Mac (not gating): fresh macOS 26 `up`. Vector-ranked memory search is out of scope: it needs #306 |
| O3 | The sandbox has no network route except via the egress proxy, no host mounts except the read-only bridge folder, and the daemon gets the corporate CA from it | Rehearsal: direct connection from web fails; through `zebra-egress` an allowlisted host gets 200, others 403; web/daemon mounts are only the bridge (`ro`) and named volumes, root read-only. Stub test: `--internal`, `--read-only`, `127.0.0.1:` publish, `:ro` bridge, no other host path, daemon through `/app/docker/with-extra-ca.sh` (#341 item 3). Owner check on the Mac (not gating): the go/no-go spike |
| O4 | `upgrade` is safe: a pre-upgrade backup, daemon stopped, migrate, restart; a failed health check rolls back to `:previous` and Zebra is healthy again | Rehearsal: a normal `upgrade` ends healthy with `:previous` kept; `upgrade --image <broken>` fails, rolls back and ends healthy on the old image. Migrations are forward-only: the runbook says to `restore` the pre-upgrade backup if `:previous` cannot run on the new schema |
| O5 | `backup` / `restore` round-trip, and `uninstall` keeps data unless `--purge` | Rehearsal: `backup` (0700 folder, 0600 files), `restore` of it gives the same row counts and a healthy Zebra; `uninstall` keeps the volumes, `uninstall --purge` leaves no container, network, volume or image with the prefix |

## Context

WZ2 of the work Zebra (#334, #336). The narrative design lives in
`specs/work-zebra-mac-design.md` § WZ2; this file records the decisions.

## Decisions

### Roles in one SQL file, run by the superuser
`deploy/mac-container/pg/roles.sql` is fed to `psql` by both `zebra-work.sh` and CI, with the
passwords as `\set` lines on stdin (never on a command line). It creates `zebra_owner` (owner of
the database and the `public` schema) and `zebra_app` (`CONNECT`, `USAGE` on the schema,
`SELECT/INSERT/UPDATE/DELETE` on tables, `USAGE/SELECT` on sequences, by `ALTER DEFAULT
PRIVILEGES FOR ROLE zebra_owner` and on existing objects), revokes `CREATE` and `TEMPORARY` from
`PUBLIC`, and revokes the server-file / server-program roles from both. It runs `CREATE EXTENSION
IF NOT EXISTS vector` as the superuser, so neither role needs superuser and a later #306 migration
doing the same is a no-op. Re-running it rotates passwords and re-grants (used after `restore`).

### Migrate credentials picked by command, not by a second alias
`database_config(env, path, ddl=)`; settings pass `ddl=is_ddl_command(sys.argv)` (only `migrate`).
With `ZEBRA_PG_MIGRATE_USER` set, `migrate` connects as it; everything else as `PGUSER`. A second
`DATABASES` alias would need routers and `--database` everywhere. The real boundary is that only
the migrate container is given the owner password.

### Tests as the app role
pytest-django normally creates `test_<db>` and migrates it, which a DML-only role cannot do.
`ZEBRA_TEST_DB_EXISTING=1` overrides `django_db_setup` to use the migrated `PGDATABASE` and
replaces the backend's `sql_flush` (TRUNCATE, needs the TRUNCATE privilege) with `DELETE FROM`
for `transaction=True` tests (Django's FKs are deferred, so order does not matter). The app role
stays pure DML in CI and on the Mac.

### Runtime abstraction
One script, `ZEBRA_WORK_RUNTIME=container|podman`. Verified against Apple's
`docs/command-reference.md`, `networking.md`, `volumes.md`, `container-inspection.md` (main
branch, Dec 2026): `network create --internal`, `run --network` (repeatable: "if your container
attaches to multiple networks"), `-v`, `--read-only`, `--tmpfs`, `--env-file`, `--entrypoint`,
`--rm`, `-p host-ip:port:port`, `exec -i`, `image tag|inspect|pull|rm`, `volume create|inspect|rm`,
`build -t -f`. Differences handled:
- **No bare-name DNS on custom networks** (apple/container#1809): containers reach `pg` and
  `egress` by the IPv4 address from `container inspect` (`status.networks[].ipv4Address` for the
  `zebra-int` entry); Podman uses names.
- **No `--health-*` flags**: health is polled from the host with curl on `127.0.0.1:$PORT`, the
  same for both runtimes.
- Apple needs `container system start`; the script runs it when `system status` fails.
- Podman's DNS on an `--internal` network does not forward, and would be egress's first
  resolver: egress gets `--dns <host resolvers>` (`ZEBRA_WORK_EGRESS_DNS`). Whether Apple's
  per-container DNS resolves public names for a container on an internal + default network is
  unverified (spike item).
Unverified on a Mac: `--internal` really blocking the host and LAN (the reference says
"host-only", so the host may be reachable: spike item), `exec -i` stdin streaming, `run -i`,
repeated `--network` order, `network inspect` / `volume inspect` exit codes, `--dns` on `run`,
`image rm`, `rm -f`, the inspect JSON shape on the installed version.

### Secrets on disk
`db.env` (0600, generated once): superuser, owner and app passwords, Django secret key. Per-
container env files in `run/` (0600, rewritten on every `up`): `app.env` (work.env + sandbox
settings), `migrate.env` (+ owner creds), `egress.env` (only `ZEBRA_EGRESS_*`), `pg.env`. One
`--env-file` per container avoids relying on repeated `--env-file`. work.env is never mounted.

### One host folder
The bridge (`:ro`) carries the Bedrock token (WZ6) **and** the optional `corp-ca.pem` (WZ3): the
script sets `ZEBRA_EXTRA_CA_FILE=/bridge/corp-ca.pem` when the file exists. The daemon and the
one-shot containers run through `docker/with-extra-ca.sh` (#341 item 3); web through the image
entrypoint, which now honours `ZEBRA_SKIP_SETUP=1` (no migrate, embeddings or collectstatic: the
role cannot, the root is read-only).

### Read-only root
`--read-only --tmpfs /tmp --tmpfs /app/workspace`; `ZEBRA_LOG_FILES=0` drops the rotating file
handlers (console only). Library and Commons keys are named volumes at the image's default paths.

### Upgrade
Build (or `--image REF`) → `:candidate`; `:current` → `:previous`; backup to
`backups/pre-upgrade-<ts>`; stop daemon then web; `:candidate` → `:current`; migrate; embed; web;
health → daemon. Failure: stop, `:previous` → `:current`, web, health, daemon, exit 1. Migrations
are forward-only (as on prod); the pre-upgrade backup + `restore` is the way back if `:previous`
cannot run on the new schema.

### Embedding model (#306) not baked in
#306 (pgvector embeddings in Python with the ONNX model) is not implemented. Baking a 127 MB model
into the shared image now would bloat prod (Oracle embeds in-database and does not need it) for no
user. Options when #306 lands: (a) a build arg `ZEBRA_EMBED_MODEL=1` adding a checksum-pinned
model layer only to the work image, (b) a separate `zebra-work` image `FROM` the app image with
the model, (c) download into a volume (impossible: no egress to model hosts). Recommended: (a),
built by `zebra-work.sh` (`container build --build-arg`). For now `up` runs
`ZEBRA_WORK_EMBED_CMD` (default `load_embedding_model`, a no-op on Postgres) as the app role, so
#306 only has to provide a DML-only backfill command.

## Risks
- Apple `container`'s `--internal` may let containers reach the host ("host-only"). If the spike
  shows that, fall back to Podman with the machine's home share disabled (issue's plan).
- Container IPs are resolved at `up`; if `pg` or `egress` is restarted alone (not via the
  script), web and daemon keep stale addresses until the next `up`.
- `restore` drops the database; it is only run by hand.

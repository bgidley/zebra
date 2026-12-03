# work-sandbox Specification

## Purpose
TBD - created by archiving change work-zebra-sandbox. Update Purpose after archive.

## Requirements

### Requirement: One-command sandboxed work Zebra
`deploy/mac-container/zebra-work.sh up` SHALL, on Apple `container` or Podman
(`ZEBRA_WORK_RUNTIME`), create what is missing (internal network, the `pgdata`, `library` and
`commons-keys` volumes, generated secrets), start Postgres with pgvector, apply the roles, migrate
in a one-shot container as the owner, run the embeddings step as the app role, start web on
`127.0.0.1` only and then the daemon, and fail unless `/api/health/` answers 200. Re-running it
SHALL keep Postgres and the data and recreate egress, web and daemon.

#### Scenario: Empty machine
- **WHEN** `up` runs with only `work.env` in place
- **THEN** web, daemon, Postgres and egress run and `http://127.0.0.1:$PORT/api/health/` is 200

#### Scenario: Unhealthy web
- **WHEN** web does not answer 200 within the timeout
- **THEN** `up` exits non-zero and the daemon is not started

### Requirement: Sandbox boundaries
Web, daemon and the one-shot containers SHALL run with `--rm`, a read-only root filesystem with
tmpfs for `/tmp` and `/app/workspace`, only the internal network, one generated env file, the named
volumes and the bridge folder mounted read-only, and no other host path. Only the migrate container
SHALL receive the owner's credentials. The egress proxy SHALL be the only container on both the
internal and the default network and SHALL receive only `ZEBRA_EGRESS_*` settings. The daemon SHALL
run through `docker/with-extra-ca.sh`, and `ZEBRA_EXTRA_CA_FILE` SHALL point at
`/bridge/corp-ca.pem` when that file exists.

#### Scenario: No route out
- **WHEN** web connects directly to an internet address
- **THEN** the connection fails, while a CONNECT through egress to an allowlisted host succeeds

### Requirement: Safe upgrade
`upgrade [--image REF]` SHALL build or take the new image, keep the running one as `:previous`,
back up to `backups/pre-upgrade-<time>`, stop the daemon before web, migrate and restart, and on a
failed health check SHALL restore `:previous`, restart web and daemon and exit non-zero.

#### Scenario: Broken image
- **WHEN** the new image's web never becomes healthy
- **THEN** `:current` is the previous image again, health is 200 and the command fails

### Requirement: Backup, restore and uninstall
`backup [DIR]` SHALL write a `pg_dump` custom-format dump, a library tarball and a Commons-keys
tarball to a 0700 folder with 0600 files. `restore DIR` SHALL replace the database (owned by the
owner role, grants re-applied), the library and the keys, then run `up`. `uninstall` SHALL remove
containers, network, generated env files and images and keep the volumes; `uninstall --purge`
SHALL also remove the volumes and `db.env`.

#### Scenario: Round trip
- **WHEN** a backup is restored
- **THEN** the database has the same rows and Zebra is healthy

#### Scenario: Purge
- **WHEN** `uninstall --purge` runs
- **THEN** no container, network, volume or image with the prefix remains

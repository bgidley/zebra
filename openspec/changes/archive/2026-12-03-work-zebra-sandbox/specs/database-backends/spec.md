## ADDED Requirements

### Requirement: Separate migrate credentials on PostgreSQL
With `ZEBRA_DB_ENGINE=postgresql` and `ZEBRA_PG_MIGRATE_USER` set, `manage.py migrate` SHALL
connect as `ZEBRA_PG_MIGRATE_USER` / `ZEBRA_PG_MIGRATE_PASSWORD`; every other process SHALL connect
as `PGUSER` / `PGPASSWORD`. Without `ZEBRA_PG_MIGRATE_USER`, `migrate` SHALL use `PGUSER` as before.

#### Scenario: Migrate as the owner
- **WHEN** `PGUSER=zebra_app`, `ZEBRA_PG_MIGRATE_USER=zebra_owner` and the command is `migrate`
- **THEN** the default database connects as `zebra_owner` with `ZEBRA_PG_MIGRATE_PASSWORD`

#### Scenario: Everything else as the app
- **WHEN** the same environment runs `run_daemon` or the web server
- **THEN** the default database connects as `zebra_app`

### Requirement: Least-privilege PostgreSQL roles
`deploy/mac-container/pg/roles.sql`, run by a superuser, SHALL create an owner role that owns the
database and `public` schema and an app role limited to `CONNECT`, schema `USAGE`, table
`SELECT/INSERT/UPDATE/DELETE` and sequence `USAGE/SELECT`, including on tables the owner creates
later; the app role SHALL NOT be superuser, create databases, roles, schemas, tables or temporary
tables, or be a member of `pg_execute_server_program`, `pg_read_server_files` or
`pg_write_server_files`. It SHALL create the `vector` extension and be safe to re-run.

#### Scenario: DDL from the app role
- **WHEN** the app role runs CREATE TABLE, CREATE TEMP TABLE, ALTER TABLE, DROP TABLE, TRUNCATE,
  CREATE INDEX, CREATE SCHEMA, CREATE EXTENSION, CREATE FUNCTION or COPY ... TO PROGRAM
- **THEN** PostgreSQL refuses it

#### Scenario: Suite as the app role
- **WHEN** CI migrates as the owner and runs the web unit suite as the app role with
  `ZEBRA_TEST_DB_EXISTING=1`
- **THEN** the suite passes on the tables the owner created

## 1. Least privilege
- [x] 1.1 `deploy/mac-container/pg/roles.sql` (owner, DML-only app, default privileges, vector)
- [x] 1.2 `db_config.py`: `ZEBRA_PG_MIGRATE_USER` / `_PASSWORD` for `migrate`; settings pass `ddl`
- [x] 1.3 Runtime DDL audit: only `migrate` and Oracle's `load_embedding_model` do DDL; nothing on Postgres at runtime
- [x] 1.4 `ZEBRA_TEST_DB_EXISTING=1` (existing database, DELETE flush); CI `unit-postgres` on pg17 as `zebra_app`
- [x] 1.5 `test_pg_least_privilege.py`, `test_db_config.py` additions

## 2. Sandbox script
- [x] 2.1 `deploy/mac-container/zebra-work.sh` up / down / upgrade / status / backup / restore / uninstall
- [x] 2.2 `com.zebra.work.plist`, `work.env.example`
- [x] 2.3 Entrypoint `ZEBRA_SKIP_SETUP`, settings `ZEBRA_LOG_FILES`
- [x] 2.4 Stub-runtime tests (`tests/work_sandbox/test_zebra_work_script.py`)

## 3. Rehearsal
- [x] 3.1 Linux/podman rehearsal on the CI host; results in the runbook
- [x] 3.2 Gated end-to-end test `tests/work_sandbox/test_rehearsal.py` (`ZEBRA_WORK_REHEARSAL=1`)

## 4. Docs
- [x] 4.1 WZ2 in `specs/work-zebra-mac-design.md`; runbook (install, upgrade, backup/restore, sleep, uninstall, spike checklist, rehearsal)
- [x] 4.2 `specs/zebra-as-is.md`, CLAUDE.md settings rows

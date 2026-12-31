## 1. Rule and interfaces
- [x] 1.1 `zebra/storage/viewer.py`; `viewer` / `system` on `StateStore`, memory, metrics, knowledge, profile, trust and audit stores
- [x] 1.2 `zebra_agent_web/scoping.py`: `resolve_viewer`, `visible_to`, `visible_sql`; every Django store read uses it
- [x] 1.3 `save_process` sets the owner once

## 2. Callers
- [x] 2.1 Engine, daemon, routines, recovery, budget, CLI, commands, onboarding, Commons name a viewer or `system=True`
- [x] 2.2 Task actions read as the root process's user; upkeep through `maintenance_scope`
- [x] 2.3 `api/ownership.py` (#370) asks the store who owns a process

- [x] 2.4 Actions run as the process's owner in anyone's request (`acting_for`, #381)

## 3. Data
- [x] 3.1 `zebra_llm_spend.user_id` (0041) and backfill from root processes (0042)
- [x] 3.2 `clear_conceptual_memories` per user; learnt memories stamped

## 4. Passkeys
- [x] 4.1 Own account only, checked at both steps; challenge bound to purpose and username

## 5. Proof
- [x] 5.1 Every store read raises without a viewer; caller scan
- [x] 5.2 Two-user walk of every GET route, writes, export, daemon goal (SQLite, PostgreSQL, Oracle)
- [x] 5.3 `specs/zebra-as-is.md`, `specs/distributed-data-model.md`, package `AGENTS.md`

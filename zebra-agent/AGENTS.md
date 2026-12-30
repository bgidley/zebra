# AGENTS.md - zebra-agent (Agent Framework)

This file provides coding agent guidelines specific to the `zebra-agent` package - a self-improving agent console that uses zebra workflows to achieve goals.

> **Note**: For project-wide guidelines (code style, testing patterns, important rules), see the [root AGENTS.md](../AGENTS.md).

## Package Overview

`zebra-agent` is an interactive agent console that:
- **Workflow Selection**: Uses LLM to select the best workflow for a given goal
- **Workflow Creation**: Automatically creates new workflows when no match exists
- **Performance Tracking**: Tracks success rates and user ratings for continuous improvement
- **Expanding Library**: Each interaction can expand the workflow library

## File Locations

| Directory | Purpose |
|-----------|---------|
| `zebra_agent/` | Package root |
| `zebra_agent/cli.py` | Interactive console CLI |
| `zebra_agent/loop.py` | Main agent loop logic |
| `zebra_agent/library.py` | Workflow library management |
| `zebra_agent/metrics.py` | Metrics dataclasses |
| `zebra_agent/memory.py` | Memory dataclasses |
| `zebra_agent/storage/` | Pluggable storage backends |
| `zebra_agent/storage/interfaces.py` | Abstract storage interfaces (MemoryStore, MetricsStore) |
| `zebra_agent/storage/memory.py` | InMemoryMemoryStore implementation |
| `zebra_agent/storage/metrics.py` | InMemoryMetricsStore implementation |
| `zebra_agent/budget.py` | BudgetManager — daily budget with linear pacing, from the spend ledger (#206) |
| `zebra_agent/metrics.py` | `WorkflowRun` etc.; `record_run_totals(metrics, store, process)` sets a finished goal's run cost/tokens to the ledger sum over its process tree (`run_process_ids`), fallback root `__total_cost__` + `execution_result.cost` (#206) |
| `zebra_agent/scheduler.py` | GoalScheduler — priority + deadline + age scoring |
| `zebra_agent/scheduler/` | Polling scheduler: `Routine` (cron/interval; `workflow`, or `goal` + `goal_priority` + `run_as` to queue a goal — F155), `RoutineRegistry`, `SchedulerLoop` (`queue_goal_fn` dispatches goal routines; skips while one is `CREATED`/`RUNNING`) |
| `zebra_agent/scheduler/goal_tracker.py` | GoalTracker — daemon's in-flight goals: background start, human-task hand-off, reconciliation (#141) |
| `zebra_agent/gym.py` | `GoldenTask`, `load_golden_tasks()`, `golden_dir()` (`ZEBRA_GOLDEN_TASKS_DIR`, default `golden/`); `WorkflowLibrary.list_golden_tasks()` (#171) |
| `golden/` | Golden task YAML files (`id`, `workflow`, `goal`, `expected`, `criteria`) the gym scores workflows on (#171) |
| `zebra_agent/postmortem.py` | `start_postmortem` / `postmortem_failed_goal` / `needs_failure_postmortem` — run the *Postmortem* workflow for timeouts, crashes and low ratings (#175); `unreflected_trigger()` labels a timed-out goal `timeout` and a crash `failure` (#199) |
| `zebra_agent/human_tasks.py` | `find_pending_human_task` — READY `auto: false` task in a process tree (external waits included, so the goal parks) |
| `zebra_agent/scheduler/builder_watch.py` | `BuilderWatcher` — on each daemon tick, completes READY `external: builder` waits from the host builder's spool (routed by result state, violations to `__builder_violations__`) and cancels builds whose process ended (#98) |
| `zebra_agent/direct_run.py` | `run_named_workflow()` (start a named workflow from inputs, required `inputs` checked, no selection) and `workflow_status()` (`complete` + `result_key` output / `awaiting_input` + task id / `failed` / `running`) — used by `manage.py run_workflow` (#190) |
| `zebra_agent/commons/__init__.py` | `commons_exportable(workflow)`: false for protected workflows (`system` tag or `SYSTEM_WORKFLOW_NAMES`) and for `commons.foreign_users` or a missing `commons` block (unknown lineage), which never leave the deployment; the Commons offer / export / sync call it (#245, #229) |
| `zebra_agent/provenance.py` | Workflow provenance (#229): `content_sha256()` (canonical hash: no timestamps, no `commons` / `name` / local tags; `NotHashableError`), `strip_commons()` / `with_commons()` / `read_commons()`, `Exposure` (run / goal texts, `allow_text`, `user_ids`, `reject`, `foreign_users` / `tainted_by` folded in from shown workflows by `with_shown()`; `to_dict` / `from_dict`), `next_block()` (local-change rules, `ANCESTOR_WINDOW` 32; `parent_unknown` taints), `legacy_block(builtin=)` (a blockless file: foreign unless an unmodified built-in), `builtin_block(hash, sphere)` (an installed built-in, #269) |
| `zebra_agent/commons/export.py` | Signed single-workflow export (#229 S2b): `export_workflow(library, name, device_secret=, zebra_pubkey=, chain=)` (refused unless `commons_exportable`; `ExportRefused`), `build_export`, `dump_export` (canonical JSON), `verify_export(text, expected_zebra=, revocations=, now=)` → `ExportVerification` (reasons `malformed`, `not_canonical`, `bad_signature`, `bad_chain`, `revoked`, `no_cert`, `expired`, `wrong_zebra`, `hash_mismatch`, `foreign_users`, …), `adopt_export(library, verified, name=)`. Event kind 31229 (fixed in #231, never on a relay) |
| `zebra_agent/commons/client.py` / `skill.py` / `sync.py` | Skill sync between own devices (#236, S3b-1): `CommonsClient` ABC + `InMemoryCommonsClient` (SKILL only on a private relay); `build_skill_events` / `verify_skill` (recipients = certified devices of `share_with` spheres; same Zebra only); `SyncService` (`extras["__commons_sync__"]`: `after_run`, `after_dream`, `start_share`, `receive_pending`, `send`, `apply_received`), `merge_decision`, share decisions as `share` journal records, `share_status()`; `leak_kept(library, hash, block)`: a `kept` / `error` leak result (writer status or `save_check`) on the hash or any ancestor taints it, and so does no `saved` record for the hash (or a non-built-in ancestor outside a synced lineage), built-ins excepted, so it is never proposed or sent; `configured_direction()` (`ZEBRA_SYNC_DIRECTION`, default `both`, unknown → `off`) is `SyncService.direction`'s default; share statuses `skipped` / `failed` are not decisions. Workflows `skill_share.yaml` / `skill_receive.yaml` |
| `zebra_agent/commons/nostr.py` / `relay.py` / `receipts.py` | Private sync relay (#246, off by default): `nostr.py` the only `nostr-sdk` importer (`NostrSdkTransport`: NIP-42 by device key, outage reset; `nip44_encrypt` / `nip44_decrypt`); `relay.py` `RelayCommonsClient` over `RelayTransport` (re-verifies fetched events, `Outbox` offline queue + ordered `flush()`, `PublishRefused` on permanent refusals); `receipts.py` (`RECEIPT` 1246 `{seq, event_id}`, `make_receipt`, `parse_receipt`, `receipt_order`, `ReceiptSigner` sidecar `python -m zebra_agent.commons.receipts [--keygen]`). `SKILL`s are NIP-44 + NIP-70; `verify_device_chain(receipt_seq=, event_id=)` orders revocation by receipts; `SyncService.refresh()` / `publish_identity()` / `flush()`. Relay files: `deploy/podman/sync-relay/` |
| `zebra_agent/commons/kinds.py` / `offer.py` / `mirror.py` / `publisher.py` | Public offers (#231, off by default): `kinds.py`: the one kind table (fixed: `OFFER` 30231, `ATTEST` 1232, `TRUST` 30233, `GRANT`/`TRADE`/`OUTCOME` 1234–1236, plus the S1–#246 kinds; `PUBLIC_KINDS`; relay policies repeat it, a test keeps them equal); `client.check_publish` refuses non-public kinds and untagged events on a public client; `offer.py` `build_offer` / `verify_offer` / `public_parent` (parent only if publicly offered) / `offer_content` / `offer_refusal` / `publish_refusal`, `MIN_RUNS_TO_OFFER` 5; `mirror.py` `CommonsMirror` (append-only) + `InMemoryCommonsMirror`; `publisher.py` `CommonsPublisher` (`extras["__commons_publisher__"]`: canonical + mirrors, device cert first, receipts, local mirror, `observed_taint`). Workflow `commons_offer.yaml` |
| `zebra_agent/commons/attest.py` / `offers.py` / `exchange.py` | Offers in, attestations out (#232, off by default): `attest.py` `ATTEST` (1232) `build_attest` / `verify_attest`: tags exactly `L`/`l`/`x`/`zebra`/`t`/`v`, content `{reason, rating?}` with `reason` from the fixed `REASONS` table (no free text: never goal, output, names); `offers.py` `OfferRecord`, status table (`seen`/`judging`/`adopted`/`rejected`/`delisted`, `check_transition`, `IMPORTABLE`), `OfferStore` + `InMemoryOfferStore`; `exchange.py` `CommonsExchange` (`extras["__commons_exchange__"]`, only alongside the publisher): `poll()` (intake via `verify_offer`, one row per hash, revocation delisting only by the row's own event, attestations by `#x`), `begin_import` / `abandon_import`, `record_import`, `after_run` (worked / failed only while the current YAML's hash equals the offered hash), `attestation_summary`, `own_offers`. `offer.py` `offer_input` / `offer_as_export` (an `OFFER` as the import's input); `CommonsPublisher.publish_event`; `Filter.hashes` |
| `zebra_agent/commons/trust.py` / `peers.py` / `web_of_trust.py` | Web of trust (#233, off by default): `trust.py` `TRUST` (30233) `build_trust` / `verify_trust` (tags exactly `d`/`p`/`zebra`/`t`/`v`, content `{reason, weight}`, fixed reasons or the owner's note, device-signed), `compute_trust` (≤ 3 hops from a human-vouched seed, `∏ w × 0.9^(hops-1)`, negative only as the last hop, own negative wins and a distrusted Zebra is never a hop, no seed path = 0, deterministic), `path_text`, `experience_update` (EWMA 0.2, vouch floor / distrust ceiling), `should_publish` (0.1), `attestation_signal` / `import_score` (0.7·trust + 0.3·signal) / `IMPORT_SCORE_THRESHOLD` 0.5; `peers.py` `PeerRecord`, `TrustEdge`, `is_newer` (receipt order, else `created_at`), `TrustStore` + `InMemoryTrustStore`; `web_of_trust.py` `WebOfTrust` (owner `vouch` / `withdraw` / `distrust`, `record_experience`, `publish_pending`, `ingest`, `recompute`, `offer_score`; no publisher = local only; every mutation under one `asyncio.Lock`). Peers are written only by column (`set_owner_fields` / `set_computed` / `touch_peer`), never a read-then-`save_peer`, so a stale copy cannot undo the owner; owner edges carry `pending` until `mark_published`, and `publish_pending` always retries them. `CommonsExchange.trust` / `fetch_trust()` in `poll()`, experience after each own `ATTEST`. Never let an LLM set trust |
| `zebra_agent/commons/public_genealogy.py` | Public genealogy (#247): `PUBLIC_GENEALOGY_KINDS` (`OFFER`, `ATTEST`, `TRUST`, `DEVICE_CERT`; all else dropped unread), `build_public_genealogy(events, me)` → `PublicGenealogy` (`PublicOffer` per offered hash: publishers, parent only if a held offer, children, attestations only on held offers with fixed reasons, layer / order; `TrustLink` latest per pair; device counts; `family(sha)`). Takes no library, journal or run: a private hash can never appear. `CommonsMirror.public_hashes()` (every held `OFFER` hash) feeds `public_parent`, so a derived offer names another Zebra's public offer |
| `zebra_agent/projects.py` / `storage/projects.py` | Projects (#361): `Project`, `ProjectDocument`, `ProjectGoal` (frozen, `to_dict()`), errors, size limits and the input checks both stores share; `InMemoryProjectStore`. Interface `ProjectStore` (`engine.extras["__project_store__"]`): every method takes `user_id` first, None raises `ValueError`, missing and someone else's project raise the same `ProjectNotFoundError` |
| `zebra_agent/goal_outcome.py` | `goal_outcome(process, run, waiting)` (#361): queued / running / waiting / succeeded / failed / rejected, from process and run together; `project_goal_history()` builds a project's history rows |
| `zebra_agent/project_goals.py` | `create_goal_process(engine, properties, create)` (#361): the one way a goal entry point creates its process. With `__project_id__` it records the goal first (owner + archived checks), then creates and links the process, deleting it if the project went in between |
| `zebra_agent/genealogy.py` | Private skill genealogy (#238): `LineageJournal` (`<library>/.lineage/journal.jsonl`, append-only, one record per `save()` incl. leak-guard rejections; hit text dropped; local only, never in the `commons` block), `journal_record()`, `normalize_reason()`, `scrub_leak()` (keeps `save_check` / `check_failed`), `merge_leak()`, `writer_label()`; `layer_dag(parents, sort_key)` (shared layered layout, cycle-safe; also #247); `build_genealogy(library, name)` → `Genealogy` (versions per content hash from `parent_sha256` / `ancestors` / `fork_of` over active + retired files, hash-only ancestors, writer / reason / date from the journal, diff to parent, layers) |
| `zebra_agent/release.py` | Release manifests (#283): schema v1 `validate_manifest` / `manifest_errors` (strict), `verify_blob` (cosign `sign-blob` format: base64 DER ECDSA P-256 over SHA-256), `load_verified` (signature first, then schema), `dump_manifest`, `sign_blob` (tests/offline). Shared by `scripts/release_manifest.py` and the instance updater (#280) |
| `zebra_agent/replay.py` | `replay_process()` / `replay_status()`: create and run a replay of a finished process (#170), status plus `replay_of`, `live`, `cost`. Used by `manage.py replay_process` |
| `zebra_agent/commons/` | Zebra Commons S1 identity (#228), no Django or network: `keys.py` (the only importer of `btclib-secp256k1`: BIP-340 sign/verify, NIP-19 npub/nsec), `events.py` (NIP-01 `Event`, `sign_event`, `verify_event`), `identity.py` (`make_device_cert` / `make_device_revoke`, pairing code + fingerprint, `zcert1` cert codes, `verify_device_chain` / `verify_attributed`), `keystore.py` (`CommonsKeys`: Zebra/device secret keys in a `CredentialStore`, nsec backup/restore). Never log secret keys or nsecs |
| `zebra_agent/ioc/` | IoC (Inversion of Control) module |
| `zebra_agent/ioc/container.py` | `ZebraContainer` - dependency injection container |
| `zebra_agent/ioc/registry.py` | `IoCActionRegistry` - action registry with constructor injection |
| `zebra_agent/ioc/discovery.py` | Entry point discovery for task actions and conditions |
| `workflows/` | Built-in workflow definitions |
| `tests/` | Test suite |

## Data Storage

### Storage Architecture
zebra-agent uses pluggable storage interfaces defined in `zebra_agent/storage/interfaces.py`:
- `MemoryStore`: Interface for agent memory (short-term/long-term)
- `MetricsStore`: Interface for workflow metrics tracking
- `ProfileStore`: Interface for the per-user values profile (F18/F19 / REQ-ETH-002/003) — also read by `EthicsGateAction` when `user_id` is supplied

### Standalone Usage (In-Memory - Default)
When used directly via the CLI, in-memory implementations are used:

| Component | Implementation | Persistence |
|-----------|---------------|-------------|
| Workflows | File-based (`~/.zebra-agent/workflows/`) | Persistent (YAML files) |
| Memory | `InMemoryMemoryStore` | Transient (lost on exit) |
| Metrics | `InMemoryMetricsStore` | Transient (lost on exit) |
| Profile | `InMemoryProfileStore` | Transient (lost on exit) |

### Web Usage (Django ORM)
When used through `zebra-agent-web`, Django ORM implementations are used:
- `DjangoMemoryStore` implements `MemoryStore`
- `DjangoMetricsStore` implements `MetricsStore`
- `DjangoProfileStore` implements `ProfileStore`
- `DjangoProjectStore` implements `ProjectStore`
- Database backend configured via Django's `DATABASES` setting

## Module-Specific Commands

```bash
# Run tests for this package only
uv run pytest zebra-agent/tests/ -v

# Run single test file
uv run pytest zebra-agent/tests/test_loop.py -v

# Run the agent CLI
uv run python -m zebra_agent.cli

# Or if installed as package
zebra-agent
```

## Architecture

### Workflow-Based Agent Loop

The agent loop is implemented as a **declarative Zebra workflow** (`workflows/agent_main_loop.yaml`),
not imperative Python code. The `AgentLoop` class is a thin wrapper that runs this workflow.

**Design Benefits:**
- **Composability**: Each step is a reusable task action
- **Visibility**: The entire flow is visible and editable as YAML
- **Testability**: Steps can be individually unit tested
- **Extensibility**: Easy to add new steps or modify the flow

### Agent Main Loop Workflow

The workflow handles the complete goal processing flow:

```
load_project_context  (#361; no-op outside a project, fails if the project is gone)
        |
consult_memory --> consult_knowledge --> assess_history_need
                       (needs_history → get_workflow_history — F138)
                --> ethics_input_gate --> assess_continuation --> select_workflow
                       |
             +---------+---------+
             |         |         |
        create_new  create_variant  use_existing
             |         |         |
             +---------+---------+
                       |
                flag_concerns  (advisory, non-blocking)
                       |
                ethics_plan_review  (blocking gate; may escalate)
                       |          \
                       |           escalate → resolve dilemma → record (F22)
                       |
                execute_workflow  <-------------- retry ---------------+
                       |                                               |
                assess_stuck  -- failed, budget left --> stuck_help_request → apply_help_response (#176)
                       |                                  redirect → ethics_input_gate; abandon ↓
                assess_and_record   (also runs for failed goal runs — #140)
                       |
                write_postmortem    (failed runs: lesson into memory — #175)
                       |
             update_conceptual_memory
                       |
        ethics_post_review → record_ethics_review
                       |
        extract_knowledge → store_learned_knowledge   (F152; no_candidates skips the store)
                       |
                report_outcome  (fails with the goal workflow's error, if any)
```

**Steps:**

0. **load_project_context** (#361): `LoadProjectContextAction` reads the goal's project as the goal starts; `with_project_context()` then adds it to the ethics gate, selector, creator, variant and executed-workflow goal. Project goals skip steps 7 and 8b, visibly (`skipped: "project"`)
1. **consult_memory**: `ConsultMemoryAction` retrieves the conceptual memory entries and similar past runs most relevant to the goal (`MemoryStore.search_*`; Oracle vector search, keyword overlap elsewhere — #169) to produce a workflow shortlist
2. **select_workflow**: `WorkflowSelectorAction` uses LLM to pick best workflow (informed by memory shortlist)
3. **create_workflow**: `WorkflowCreatorAction` creates new workflow if no match (route: `create_new`)
4. **create_variant**: `WorkflowVariantCreatorAction` modifies existing workflow (route: `create_variant`)
4b. **flag_concerns**: `FlagConcernsAction` proactively flags planning concerns (advisory, non-blocking; F21) before the ethics plan-review gate
4c. **ethics_plan_review → escalate**: when values genuinely conflict on a Kantian-permissible plan, the gate routes `escalate` to the `ethics_dilemma_resolution` human task (both sides shown); `record_dilemma_resolution` records the choice and routes proceed/reject (F22)
5. **execute_workflow**: `ExecuteGoalWorkflowAction` runs the selected/created workflow as a child process and suspends on it (#185), so a human task in the child parks the whole goal (no goal timeout while waiting) and failing the goal fails the child
5a. **assess_stuck → stuck_help_request → apply_help_response** (#176): a failed run, while fewer than `max_help_requests` (2) help requests have been made, parks on a human task showing a low-tier help request (what I tried / where I'm stuck / what I need). The answer routes `retry` (same workflow, guidance appended to the child goal via `with_help_guidance`), `redirect` (`goal` replaced, back to `ethics_input_gate`) or `abandon` (record and fail as #140). Successful runs and a spent budget route `proceed`
6. **assess_and_record**: `AssessAndRecordAction` records metrics + LLM effectiveness assessment + workflow memory entry
6a. **write_postmortem** (#175): `WritePostmortemAction` has a low-tier call write what happened, the root cause and the lesson for a failed run and stores a `PostmortemEntry` (`MemoryStore.add_postmortem`). `consult_memory` recalls relevant lessons on later goals into `memory_context` and `execute_goal_workflow` appends them to the child goal (`with_lessons`). Goals that fail before this step (timeout, crash) and runs rated 1–2 get one from the *Postmortem* workflow via `zebra_agent/postmortem.py` (daemon reconcile, `AgentLoop._run_agent_workflow`, `AgentLoop.record_rating`)
7. **update_conceptual_memory**: `UpdateConceptualMemoryAction` incrementally updates the conceptual memory index
8. **ethics_post_review → record_ethics_review**: advisory LLM review of the completed run, then `RecordEthicsReviewAction` audits it (`check_type="post_review"`). Runs after the memory update so a failed review cannot skip it (#143)
8b. **extract_knowledge → store_learned_knowledge** (F152): a low-tier call extracts personal-fact candidates from the goal, the child's human-task answers (`execution_result.user_inputs`), `continuation_comment` and the result; they are stored as `source="agent"` with confidence ≤ 0.5. A conflicting value starts a *Resolve Knowledge Contradiction* process instead of overwriting. Skipped when there is no `__user_id__`
9. **report_outcome**: `PropagateFailureAction` fails with `execution_result.error` when the goal workflow failed, so the process ends FAILED only after the failure was recorded (`execute_workflow` sets `continue_on_failure: true`; #140)
10. **ethics_rejection** (terminal, any gate `reject`): `RecordEthicsRejectionAction` stores `ethics_rejection = {gate, reasoning, concerns}`; `AgentResult.ethics_rejection` / `error` surface it (#143)

### Task Actions for Agent Loop

These actions (in `zebra-tasks/zebra_tasks/agent/`) power the agent loop:

| Action | File | Purpose |
|--------|------|---------|
| `consult_memory` | `consult_memory.py` | Read conceptual memory for workflow shortlist |
| `assess_history_need` | `history.py` | Decide if the goal needs past runs; route `needs_history`/`no_history` (F138) |
| `get_workflow_history` | `history.py` | Fetch past runs by time window + text via `MetricsStore.search_runs` (F138) |
| `workflow_selector` | `selector.py` | LLM-powered workflow selection |
| `workflow_creator` | `creator.py` | LLM-powered workflow creation |
| `workflow_variant_creator` | `variant_creator.py` | LLM-powered workflow variant creation |
| `flag_concerns` | `flag_concerns.py` | Advisory proactive concern flagging before the plan-review gate (F21) |
| `record_dilemma_resolution` | `record_dilemma_resolution.py` | Record a human ethics-dilemma resolution and route proceed/reject (F22) |
| `assess_stuck` / `apply_help_response` | `stuck.py` | "I'm stuck" handoff: ask a human for help on a failed run, then retry/redirect/abandon (#176) |
| `execute_goal_workflow` | `execute_workflow.py` | Execute workflow by name |
| `assess_and_record` | `assess_and_record.py` | LLM assessment + metrics + memory write |
| `write_postmortem` | `postmortem.py` | Postmortem (what happened, root cause, lesson) into memory; `with_lessons()` (#175) |
| `update_conceptual_memory` | `update_conceptual_memory.py` | Incrementally update conceptual memory index |
| `record_ethics_review` | `record_ethics_review.py` | Normalise + audit the post-execution ethics review (#143) |
| `record_ethics_rejection` | `record_ethics_rejection.py` | Record which ethics gate rejected the goal and why (#143) |
| `extract_knowledge` | `../knowledge/extract.py` | LLM-extract personal knowledge candidates (no writes; reusable) (F152) |
| `store_learned_knowledge` | `../knowledge/store_learned.py` | Store candidates as agent-sourced; conflicts → resolve-contradiction process (F152) |

These actions power the Dream Cycle self-improvement workflow:

| Action | File | Purpose |
|--------|------|---------|
| `metrics_analyzer` | `analyzer.py` | Analyze metrics via MetricsStore interface |
| `workflow_curator` | `curator.py` | Retire broken / superseded / failing / unused / duplicate workflows (`WorkflowLibrary.retire`; #148) |
| `load_workflow_definitions` | `load_definitions.py` | Load workflow YAML via WorkflowLibrary |
| `workflow_evaluator` | `evaluator.py` | LLM-based evaluation of workflow effectiveness |
| `workflow_optimizer` | `optimizer.py` | Create/optimize workflows based on evaluation; with `gym_gate` modifications wait for the gym (#171) |
| `run_golden_gym` | `gym.py` | Run the current and modified versions of each staged workflow on its golden tasks; save the modification only if it scores no worse (fails closed; #171) |
| `review_knowledge` | `knowledge/review.py` | Review each active user's personal knowledge against runs since the last dream cycle; human entries only via contradiction/verification workflows (#153) |
| `commons_dream` | `../commons/dream.py` | Commons step (#235): propose offers of good learnt workflows and imports of trusted offers matching capability gaps through *Commons Offer* / *Commons Import*, capped and budgeted; ask for `sharing` promotion; "Commons off" without relays; never fails the cycle |
| `propose_zebra_improvements` | `improvements.py` | Turn findings a workflow edit cannot fix into *Zebra Improvement Request* processes for human review; capped, deduped by title (#189) |

### IoC (Inversion of Control) for Stores

Stores are passed to task actions via `engine.extras` (engine-level dependency injection), not process properties:

```python
# In AgentLoop.__init__(), stores are injected into engine.extras
self.engine.extras["__memory_store__"] = memory
self.engine.extras["__metrics_store__"] = metrics
self.engine.extras["__workflow_library__"] = library
self.engine.extras["__profile_store__"] = profile   # optional; enables values-informed ethics gate
```

This approach keeps non-serializable objects out of process properties (which must be JSON-serializable for persistence).

Actions retrieve stores from `context.extras`:

```python
async def run(self, task: TaskInstance, context: ExecutionContext) -> TaskResult:
    memory_store = context.extras.get("__memory_store__")
    if memory_store is None:
        return TaskResult.ok(output={"added": False})  # Graceful degradation
    # Use store...
```

**Note:** Previous versions used `context.process.properties` for store injection, but this violated the JSON-serialization requirement for process properties.

### Storage Abstraction Design Rules

All task actions that read or write agent data **must** use the abstract store
interfaces (`MemoryStore`, `MetricsStore`) from `context.extras`, never direct
database access or raw file I/O.

**Why**: `zebra-agent` supports multiple storage backends — `InMemoryMemoryStore`
for CLI/testing, `DjangoMemoryStore` / `DjangoMetricsStore` for the web app
(Oracle, PostgreSQL, etc.). Task actions must work identically regardless of
the backend. Coupling to a specific driver (e.g. `aiosqlite`, `psycopg2`)
breaks portability across deployments.

**Rules:**

1. **Never import a database driver** (e.g. `aiosqlite`, `psycopg2`) in a task
   action. All data access goes through the injected store interfaces.

2. **Never read workflow files from disk directly.** Use `WorkflowLibrary` from
   `context.extras["__workflow_library__"]`, which handles caching, versioning,
   and path resolution.

3. **Always degrade gracefully** when a store is `None` — return a sensible
   default rather than failing. This supports standalone use without a database.

4. **New interface methods** must be added to the ABC in
   `storage/interfaces.py` first, then implemented in *all* backends
   (`InMemoryMetricsStore`, `DjangoMetricsStore`, and any future backends).
   A downstream storage implementation must never be required to work around
   a missing interface method.

5. **Test with mocks**, not real databases. Mock the store interface in unit
   tests (see `zebra-tasks/tests/test_agent_loop_actions.py` for examples).

### Key Components

**AgentLoop** (`loop.py`):
- Thin wrapper that runs the "Agent Main Loop" workflow
- Prepares initial properties with stores and goal
- Waits for workflow completion and extracts results
- ~200 lines (down from ~700 lines in imperative version)

**WorkflowLibrary** (`library.py`):
- Manages the collection of available workflows
- Loads workflows from YAML files
- Provides search/matching capabilities
- Tracks usage metrics per workflow
- `retire()` / `restore()` / `list_retired_workflows()`: soft retirement into `retired/`. Retired workflows are hidden from `list_workflows` but still load by name (#148)
- `quarantine_unparseable()`: runs before library scans and moves unparseable / non-mapping YAML to `retired/<stem>.unparseable.yaml` as a stub (`<name> [unparseable]`, raw text kept, reason `unparseable: …`); never selected or restorable. `add_workflow` raises `ValueError` for such YAML (`parse_workflow_yaml`) (#158)
- `save(yaml, *, writer, parent, exposure, filename, llm_defined)` is the one save path (#229): drops an incoming `commons` block, runs the leak guard on the exposure (`LeakGuardRejected` when `reject`), writes a new file with the library-owned `commons` block. `add_workflow` and `zebra_tasks.agent.optimizer.save_workflow_file` delegate to it; never write workflow files any other way. `save(..., reason=, leak=)` journals who wrote the version and why (#238, `zebra_agent/genealogy.py`); pass only a reason the writer recorded. `get_workflow_yaml` returns YAML without the block; `commons_block(name)` returns the block (a blockless file: `legacy_block()`, foreign unless its hash is a shipped built-in's, `builtin_hashes()`); a blockless non-built-in parent makes the save `foreign_users` (fail closed). `owner_user_id` / `sphere` / `owner_resolver` + `refresh_owner()` give the Commons owner (unknown → any user's runs set `foreign_users`). `save(writer="adopt", received=, expected_sha256=, name=, origin_pubkey=)` (#229 S2b) keeps a received block verbatim after checking the hashes (`provenance.adopted_block`: only `sphere`, `share_with: []`, `adopted_at`, `supervised: true`, missing `origin_pubkey`), drops local tags, never `llm-defined`, raises `AdoptionRefused` on a mismatch, `foreign_users`, a taken name or a reserved `Supervised run: …` name (#230). Same-name files resolve by lineage (`lineage_order`: newest non-ancestor, non-forks first, #236); `save(writer="adopt", sync=True, replace=, fork_of=)`, `approve_share`, `set_fork_of`, `resolve_fork` serve skill sync. `get_workflow_info(name)`: metadata of the current file. Stamped workflows load with `c:` definition ids
- Supervised use (#230): `is_supervised(name)`, `record_supervised_run(name)` (clears the flag in place after `SUPERVISED_RUNS` = 3), `clear_supervision(name)` (owner), `resupervise_adopted()` (emergency override); counts in `.lineage/supervision.json`, never in the block
- `add_workflow(..., llm_defined=True)` tags LLM-written workflows `llm-defined`; only those can be retired for being unused
- `copy_builtin_workflows()` (startup): installs new built-ins and higher versions; a built-in shipped above its retired copy is reinstated (old file kept as `retired/<stem>.builtin-v<N>.yaml`) and same-name dream copies are retired; a built-in that stays retired while a copy runs is logged as shadowed (#224); installed built-ins carry `builtin_block()` (hash, sphere, `foreign_users: false`), a blockless unmodified copy is stamped in place with its mtime kept, and `restore()` keeps or re-derives the block (#269)

**MetricsStore** (`storage/interfaces.py`):
- Abstract interface for workflow metrics storage
- Records workflow runs and task executions
- Tracks user ratings (1-5 scale)
- Calculates success rates for workflow selection

**BudgetManager** (`budget.py`):
- Tracks daily LLM spend against a configurable dollar budget
- Linear pacing: `allowed_at_time = daily_budget * (elapsed / 24h)`
- `can_start_goal(estimated_cost)` checks remaining budget
- `warn_if_over(goal_id, cost_so_far)` logs soft warning if per-goal threshold exceeded
- Stateless: "spent today" is `MetricsStore.get_total_cost_since()`, the sum of the LLM spend ledger (every call made with a task context, #206)

**GoalScheduler** (`scheduler.py`):
- Picks the next goal to execute from CREATED processes
- Scoring formula: `priority_score + deadline_boost + age_bonus`
- Priority 1-5 mapped to scores (1=highest gets highest score)
- Approaching deadlines exponentially boost effective priority
- Age-based anti-starvation prevents low-priority goals from waiting forever

**MemoryStore** (`storage/interfaces.py`):
- Abstract interface for agent memory storage
- Two-tier memory: workflow memory (detailed per-run records) + conceptual memory (compact goal-pattern index)
- Conceptual memory is consulted at the start of each goal for workflow shortlisting
- Updated incrementally after each run via LLM classification

### IoC (Inversion of Control) Module

The `ioc/` module provides dependency injection and automatic task discovery, sitting on
top of `zebra-py`'s `ActionRegistry` without modifying the core engine.

**ZebraContainer** (`ioc/container.py`):
- Wraps `dependency-injector`'s `DeclarativeContainer`
- Registers services by name: `container.register_service("llm_provider", my_provider)`
- Provides typed retrieval: `container.get_service("llm_provider")`
- Includes built-in `config` and `store` providers

**IoCActionRegistry** (`ioc/registry.py`):
- Extends `ActionRegistry` with constructor injection
- Overrides `get_action()` to inspect `__init__` signatures and resolve dependencies from the container
- `discover_and_register()` loads built-in defaults + entry point discoveries
- Priority order: pre-existing registrations > built-in defaults > entry points

**Discovery** (`ioc/discovery.py`):
- `discover_actions()` scans the `zebra.tasks` entry point group
- `discover_conditions()` scans the `zebra.conditions` entry point group
- Handles Python 3.11 vs 3.12+ `importlib.metadata` API differences

**Usage:**

```python
from zebra_agent.ioc import ZebraContainer, IoCActionRegistry

container = ZebraContainer()
container.register_service("llm_provider", my_llm_provider)

registry = IoCActionRegistry(container)
registry.discover_and_register()  # loads defaults + entry points

engine = WorkflowEngine(store, registry)
```

**Entry Points** (defined in `zebra-tasks/pyproject.toml`):

All 21 task actions in `zebra-tasks` are registered as `zebra.tasks` entry points,
enabling automatic discovery without manual `register_action()` calls.

## Common Tasks

### System Workflows

These workflows are internal to the agent and excluded from LLM selection:

| Workflow | File | Purpose |
|----------|------|---------|
| `Agent Main Loop` | `agent_main_loop.yaml` | Main orchestration workflow |
| `Dream Cycle` | `dream_cycle.yaml` | Self-improvement: analyze, evaluate, optimize workflows |
| `Create Goal` | `create_goal.yaml` | Human input → queue goal as CREATED process |
| `Postmortem` | `postmortem.yaml` | `write_postmortem` for timed-out / crashed goals and runs rated 1–2, started by `zebra_agent/postmortem.py` (#175) |
| `Onboarding` | `onboarding.yaml` | The anonymous `/onboarding/` wizard (#276): six visitor steps (`external: onboarding_visitor`, never in the inbox) with what / cost / undo and a retry screen each; started only by `zebra_agent_web.api.onboarding` while its content is the shipped built-in. #278: `access` → `access_policy` (policy text) → `provision` (one-time callback token) → `await_instance` (`external: onboarding_callback`, completed by `POST /onboarding/callback/` after the control proof) |
| `Bug Report` | `bug_report.yaml` | Web UI "Report a bug": one human review task over the stored report (#186) |
| `Zebra Improvement Request` | `zebra_improvement_request.yaml` | Dream cycle request for a change to Zebra's code: human review task (accept / accept and build / reject / duplicate / later, issue link) (#189), then `file_issue` files an accepted request as a GitLab issue (#194) and `start_build` starts *Improve Zebra* for a `build` verdict (#251) |
| `Outcome Review` | `outcome_review.yaml` | Delivery review of a deployed change: Zebra reviews blind with *List/Read/Search Zebra Source* tools, compares with Claude's verdicts, reconsiders once, then a human ruling task (#190). Run with `manage.py run_workflow` |
| `Commons Offer` | `commons_offer.yaml` | Offer a learnt workflow publicly (#231): `commons_prepare_offer` (preconditions, listing) → `commons_pii_scan` → `ethics_gate` → `commons_offer_route` → `trust_gate` (sharing) / owner approval (observed taint always the owner) → `commons_offer_record` (`public` into `share_with`) → `commons_publish` → `commons_record_offer`. `manage.py commons_offer NAME`; refused without `ZEBRA_COMMONS_RELAYS` |
| `Commons Import` | `commons_import.yaml` | Judged import of a signed workflow file or (v2, #232) a public `OFFER` (`offer_event`): judge → personal-data scan → ethics → gym (import mode) → `sharing` trust gate / owner approval → adopt (supervised) → `commons_import_result` → `commons_attest_import` (offer outcomes only); started by the owner's upload or **Import this** on `/commons/`, or `manage.py commons_import F --judge` (#230) |
| `Golden Gym` | `golden_gym.yaml` | `run_golden_gym` on demand: score the current workflows on their golden tasks, or check `candidates` without saving. Run with `manage.py run_workflow "Golden Gym"` (#171) |
| `Define Workflow` | `define_workflow.yaml` | `llm_agent`'s `define_workflow` tool: ethics gate → `workflow_creator` (#146) |
| `Skill Share` / `Skill Receive` | `skill_share.yaml` / `skill_receive.yaml` | Skill sync between own devices (#236): suggest → scans → sensitivity → `observed_share_approval` / trust gate / `share_approval` → send; receive → verify → scans → trust gate → adopt by lineage, fork choice. Started by `SyncService` |
| `Improve Zebra` | `improve_zebra.yaml` | Deliver a change to Zebra's code from a GitLab issue: builder `propose` → Zebra's outcome feedback → `ship` → Zebra's recommendation → one human PR review (`merge` / `changes` / `reject`). Started by a request accepted with `build` or `manage.py run_workflow` (#251; see `specs/self-improvement-design.md`) |

System workflows are identified by the `system` tag in their YAML (`tags: [..., "system"]`) —
tag any new internal workflow. The dream cycle never loads, optimizes, retires or shadows them
(`is_system_workflow()` in `zebra_tasks/agent/load_definitions.py`, #251). `list_goal_workflows(library)` in `library.py` is the single
builder of the selector's `available_workflows` and excludes them; every goal entry point
(`AgentLoop.process_goal`, the web `queue_goal` helper, the `queue_goal` action) and the
selector itself use it (#144).

The Dream Cycle can be triggered explicitly via:
- `AgentLoop.run_dream_cycle()` in Python
- `python manage.py dream_cycle` in Django (zebra-agent-web)
- `POST /api/dream-cycle/` API endpoint (zebra-agent-web)

### `python_exec` code in workflows

Never hand-write which modules `python_exec` allows in a prompt: use `{{python_sandbox}}`
(contract in `zebra_tasks/compute/sandbox.py`, set in `engine.extras["__python_sandbox__"]` by
`AgentLoop` and the web engine factory; a new engine factory must set it too). `save()` refuses
literal `python_exec` code that breaks the contract (#323), any `globals()` / `locals()` in it, and
any routing `condition` that is not a registered condition name (no expressions, #373).

### Add a New Built-in Workflow

1. Create YAML file in `workflows/` directory
2. Follow the workflow definition format (see `zebra-py/README.md`)
3. Add descriptive `name`, `description`, and `use_when` for LLM selection
4. Add `tags` for categorization

**Example:**

```yaml
# workflows/code_review.yaml
name: "Code Review"
version: 1
description: "Review code changes and provide feedback"
tags: ["code", "review", "development"]
use_when: "User wants code reviewed, analyzed for bugs, or feedback on implementation"

tasks:
  get_code:
    name: "Get Code to Review"
    action: prompt
    auto: false
    properties:
      prompt: "Paste the code you want reviewed:"

  analyze:
    name: "Analyze Code"
    action: llm_call
    properties:
      system_prompt: "You are an expert code reviewer."
      prompt: |
        Review this code for:
        - Bugs and errors
        - Code style issues
        - Performance concerns
        - Security vulnerabilities

        Code:
        {{get_code.output}}
      output_key: review

  present_review:
    name: "Present Review"
    action: prompt
    auto: false
    properties:
      prompt: "{{review}}"

routings:
  - from: get_code
    to: analyze
  - from: analyze
    to: present_review
```

**Tool workflows (#146):** an optional top-level `inputs:` JSON Schema describes the workflow's arguments when an `llm_agent` calls it as a tool (default `{goal: string}`; `WorkflowInfo.inputs`). A workflow whose `inputs.required` names anything other than `goal` is tool-only and never selected for a goal (`is_tool_only`). Bump `version` when changing a built-in workflow, or prod keeps the old copy.

**Key metadata fields for LLM selection:**
- `name`: Human-readable workflow name
- `description`: Brief description of what the workflow does
- `use_when`: Detailed hint for when this workflow should be selected
- `entry_point`: optional bool, default `true`. `false` keeps the workflow out of goal routing (`list_goal_workflows`: selector, `queue_goal`, agent loop) while it stays in `list_workflows`/the library UI and callable by name as a sub-workflow or tool. Use it for variants only a dispatcher should call; a non-bool value logs a warning and counts as `true` (#324)
- `tags`: Categories for grouping similar workflows

### Modify the Agent Loop Flow

The agent loop is defined in `workflows/agent_main_loop.yaml`. To modify the flow:

1. Edit the YAML workflow definition
2. Add/remove/reorder tasks
3. Update routings for conditional flow
4. **Register a stub in `tests/test_ethics_workflow.py`** — the ethics workflow tests load the real YAML but use a minimal stub registry. Any new action added to the YAML must have a corresponding stub registered in `_make_registry()`, otherwise the test fails with "action not found". Example:
   ```python
   class StubMyNewAction(TaskAction):
       async def run(self, task, context):
           return TaskResult.ok(output={"result": ""})

   def _make_registry():
       # ... existing registrations ...
       registry.register_action("my_new_action", StubMyNewAction)
   ```

**Example: Adding a pre-execution validation step:**

```yaml
tasks:
  # ... existing tasks ...
  
  validate_workflow:
    name: "Validate Selected Workflow"
    action: my_validation_action
    auto: true
    properties:
      workflow_name: "{{workflow_name}}"
      goal: "{{goal}}"

routings:
  # Route from selection to validation before execution
  - from: select_workflow
    to: validate_workflow
    condition: route_name
    name: "use_existing"
  
  - from: validate_workflow
    to: execute_workflow
```

### Add a New Agent Loop Action

To add a new task action for the agent loop:

1. Create action in `zebra-tasks/zebra_tasks/agent/`
2. Register entry point in `zebra-tasks/pyproject.toml`
3. Use the action in `agent_main_loop.yaml`

**Example action with store access:**

```python
from zebra.core.models import TaskInstance, TaskResult
from zebra.tasks.base import ExecutionContext, TaskAction

class MyAgentAction(TaskAction):
    """Custom agent loop action."""

    async def run(self, task: TaskInstance, context: ExecutionContext) -> TaskResult:
        # Get stores from context.extras (engine-level IoC pattern)
        memory_store = context.extras.get("__memory_store__")
        metrics_store = context.extras.get("__metrics_store__")
        library = context.extras.get("__workflow_library__")
        
        # Graceful degradation if store not available
        if memory_store is None:
            return TaskResult.ok(output={"skipped": True})
        
        # Do work...
        result = await self._do_work(memory_store)
        
        # Set routing for conditional flow
        return TaskResult.ok(output=result, next_route="success")
```

### Add New Metrics

Extend the `MetricsStore` interface in `storage/interfaces.py`:

```python
class MetricsStore(ABC):
    # ... existing methods ...
    
    @abstractmethod
    async def record_custom_metric(self, run_id: str, metric_name: str, value: Any) -> None:
        """Record a custom metric for a run."""
        ...
```

Then implement in `InMemoryMetricsStore` and `DjangoMetricsStore`.

## CLI Commands

| Command | Description |
|---------|-------------|
| `/list` | Show available workflows |
| `/stats` | Show workflow statistics |
| `/help` | Show help |
| `/quit` | Exit |

## Testing

### Test Structure

```python
import pytest
from zebra_agent.loop import AgentLoop
from zebra_agent.library import WorkflowLibrary

@pytest.fixture
def library(tmp_path):
    """Create a test workflow library."""
    return WorkflowLibrary(tmp_path / "workflows")

@pytest.fixture
def agent(library, mock_llm_provider):
    """Create an agent for testing."""
    return AgentLoop(library=library, llm_provider=mock_llm_provider)

async def test_workflow_selection(agent):
    goal = "Help me write a function"
    workflow = await agent.select_workflow(goal)
    assert workflow is not None
```

### Mocking the LLM

```python
from unittest.mock import AsyncMock, MagicMock

@pytest.fixture
def mock_llm_provider():
    provider = MagicMock()
    provider.complete = AsyncMock(return_value=LLMResponse(
        content='{"selected_workflow": "code_helper"}',
        model="test-model",
        usage={},
    ))
    return provider
```

## Related Documentation

- **[README.md](README.md)** - Package overview and usage
- **[../zebra-py/AGENTS.md](../zebra-py/AGENTS.md)** - Core engine documentation
- **[../zebra-tasks/AGENTS.md](../zebra-tasks/AGENTS.md)** - Task actions documentation

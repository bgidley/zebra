# AGENTS.md - zebra-tasks (Task Actions Library)

This file provides coding agent guidelines specific to the `zebra-tasks` package - reusable task actions for the Zebra workflow engine.

> **Note**: For project-wide guidelines (code style, testing patterns, important rules), see the [root AGENTS.md](../AGENTS.md).

## Package Overview

`zebra-tasks` provides reusable task actions that extend the core workflow engine:
- **LLM Actions**: Call LLMs (OpenRouter by default, or AWS Bedrock) from workflows
- **Subtask Actions**: Spawn and manage sub-workflows
- **Compute Actions**: Computational task utilities
- **Agent Actions**: Agent-specific task actions

## File Locations

| Directory | Purpose |
|-----------|---------|
| `zebra_tasks/` | Package root |
| `zebra_tasks/llm/` | LLM calls (OpenRouter, #205; or Bedrock with `ZEBRA_LLM_PROVIDER=bedrock`, #335) |
| `zebra_tasks/llm/base.py` | LLMProvider base class, Message model; `llm_request_timeout()` (`ZEBRA_LLM_TIMEOUT_SECONDS`, default 180s) + `LLM_MAX_RETRIES` (2), passed to the OpenRouter client (#183) |
| `zebra_tasks/llm/action.py` | LLMCallAction task action |
| `zebra_tasks/llm/structured.py` | `parse_llm_json()` (unclosed fence, JSON in prose), `complete_json()` (one retry: 2× `max_tokens` after truncation, else a JSON-only note), `LLMJSONError.failure` (`error`, `finish_reason`, `truncated`, `attempts`, capped `raw_response`), `describe_failure()`. Used by the dream-cycle JSON steps (#195) |
| `zebra_tasks/llm/agent.py` | LLMAgentAction (`llm_agent`): workflows as tools, each call a child process the task suspends on; `define_workflow`; cost roll-up; zero-cost tool `WorkflowRun`s (#146) |
| `zebra_tasks/subtasks/` | Sub-workflow actions |
| `zebra_tasks/subtasks/spawn.py` / `wait.py` / `parallel.py` | SubworkflowAction, WaitForSubworkflowAction, ParallelSubworkflowsAction — suspend on their children (#181) |
| `zebra_tasks/subtasks/common.py` | `start_child()` (bounded by `timeout`), `child_result()` (result dict from a `subflow_results` entry) |
| `zebra_tasks/compute/` | Computational utilities |
| `zebra_tasks/agent/` | Agent-specific actions |
| `zebra_tasks/agent/selector.py` | WorkflowSelectorAction - LLM workflow selection |
| `zebra_tasks/agent/creator.py` | WorkflowCreatorAction - LLM workflow creation; `selection_reason(context)`: the selector's recorded `voice`, else `reasoning`, as the lineage-journal reason for the creator and variant creator (#238) |
| `zebra_tasks/agent/memory_check.py` | MemoryCheckAction - memory compaction check |
| `zebra_tasks/agent/execute_workflow.py` | ExecuteGoalWorkflowAction - run workflow by name; `extract_workflow_output()` / `OUTPUT_KEYS` (shared with the gym); a refused supervised run adds the workflow to `__excluded_workflows__` and routes `supervision_rejected` (#230; the selector leaves excluded workflows out) |
| `zebra_tasks/agent/record_metrics.py` | RecordMetricsAction - record run to metrics |
| `zebra_tasks/agent/followup.py` | `with_previous_run()` / `build_previous_run_context()` / `load_previous_run_context()` - follow-up and continuation context with task progress + chain summary (F116, F134); `prior_outputs_from()` / `bind_prior_inputs()` - the previous run's values for a continuation (#222) |
| `zebra_tasks/agent/project_context.py` | Projects (#361): LoadProjectContextAction (`load_project_context`, the main loop's first step: re-checks ownership with `__user_id__`, writes `project_context` = `{name, topic, instructions, notes}`; no-op without `__project_id__`; fails the goal when the project is gone or cannot be checked) and `with_project_context(goal, properties)`: call it after `with_previous_run()` wherever a step reasons about the goal; unchanged goal outside a project; notes marked as reference material, `<project_*>` delimiters stripped from every text. `is_project_run(extras, run_id)` / `shareable_feedback()`: call before writing a run's text to shared memory (true when the lookup fails) |
| `zebra_tasks/agent/update_memory.py` | UpdateMemoryAction - add memory entry |
| `zebra_tasks/agent/analyzer.py` | MetricsAnalyzerAction - analyze workflow metrics; goal stats from goal runs only, plus `run_counts`, `tool_workflow_stats` (expected misses apart from failures), `tool_failure_patterns`, `system_workflow_stats` (#256) |
| `zebra_tasks/agent/run_kinds.py` | `run_kind()` goal / tool / system, `TOOL_GOAL_PREFIX` (`[tool] `, written by `llm_agent`), `SYSTEM_TAG` — a leaf module shared by `llm_agent` and the analyzer (#256) |
| `zebra_tasks/agent/evaluator.py` | WorkflowEvaluatorAction - LLM workflow evaluation via `complete_json` (`max_tokens` 8000); an unusable reply leaves a fallback with `parse_failure` and the cause as key issue; adds its cost to `__total_cost__` (#195). Definitions go in whole, never cut: `select_definitions()` fits them in `max_definition_chars` (120000), failing → low performers → most run → rest; the rest are named under "Not shown"; output `definitions_shown` / `definitions_omitted` (#254) |
| `zebra_tasks/agent/optimizer.py` | WorkflowOptimizerAction - LLM workflow optimization (tags created workflows `llm-defined`); `gym_gate: true` stages *modify* changes in `pending_gym` for the golden gym instead of saving; `save_workflow_file()` (#171), a thin delegate to `WorkflowLibrary.save()` (#229); leak guard on create + modify against `evaluation.run_exposure`, rejects into `failed_changes` with `leak_hits` (#237); saves with `optimizer_exposure()` (run texts + `evaluation.run_exposure_users`, `reject=True`, plus the taint of the shown `existing_workflows` and `definitions_shown` via `Exposure.with_shown`; unreadable or blockless non-built-in = foreign), a save-time rejection is a failed change, `pending_gym` entries carry the `exposure` (#229); saves pass the priority `rationale` as the journal reason (`evaluator_reason()`) and the change's leak record (#238) |
| `zebra_tasks/agent/leak_guard.py` | Leak guard for LLM-written workflows (#237): `LeakGuard(run_texts, goal_texts, parent_yaml, allow_text).check(yaml)` → `LeakHit`s (phrase / name / email / domain / number, `source` run or goal) on literals added versus the parent; `apply_guard(guard, yaml, regenerate, reject=)` (one generalised rewrite, then reject or keep; a crashing check fails closed when `reject`); `leak_record()`; `run_texts_from_metrics()` (the evaluator's `run_exposure`). Creator / variant use it via `creator.generate_guarded_workflow()` + `goal_exposure()` with `reject=False` |
| `zebra_tasks/agent/gym.py` | RunGoldenGymAction (`run_golden_gym`): golden tasks as concurrent child processes + suspend, medium-tier judge (criteria 0/0.5/1), `GymScore`s to the `MetricsStore`. Gate mode (`candidates`): promote a staged modification only if its mean is ≥ current − `tolerance` (0.1), else `failed_changes`; no golden tasks → ungated; unsafe (manual task, unregistered / irreversible action), unscored, no judge, over `max_runs` (12) → rejected; never fails. On demand (no `candidates`): score current workflows. `unsafe_reason()` (#171; every action incl. task / process-level construct / destruct hooks, #230); `unsafe_reason(..., strict=True)` also refuses every action that is not `always_reversible` (import mode, #245). Import mode (`mode: import`, `offer`, `pass_score` 0.6, #230): candidate only, offer + local golden tasks, routes `passed` / `rejected` / `escalate` (strict refusal, no golden tasks, no judge, unscored), never saves |
| `zebra_tasks/agent/curator.py` | WorkflowCuratorAction - dream-cycle retirement of broken/superseded/failing/unused/duplicate workflows; `ZEBRA_CURATOR_*` settings (#148); `is_protected_workflow()` (`system` tag or `SYSTEM_WORKFLOW_NAMES`; also the Commons export check, #245); `SUPERSEDED_COPY` retires only an ancestor of the current copy and never a sync fork (`fork_of`, #236) |
| `zebra_tasks/knowledge/review.py` | ReviewKnowledgeAction - dream-cycle review of personal knowledge against recent runs; `revert_knowledge_changes()` (#153) |
| `zebra_tasks/agent/improvements.py` | ProposeZebraImprovementsAction (`propose_zebra_improvements`) - dream-cycle requests for changes to Zebra's own code, each a *Zebra Improvement Request* process with a human review task; `max_requests` (2), title dedupe across workflow versions, never fails the cycle (#189); FileImprovementIssueAction (`file_improvement_issue`) files an accepted request as a GitLab issue (`ZEBRA_GITLAB_TOKEN`/`_URL`/`_PROJECT`), adopts an existing issue by marker, neutralises quick actions and mentions, never fails (#194); verdict `build` is accepted too, and StartImprovementBuildAction (`start_improvement_build`) then starts *Improve Zebra* for the filed or linked issue (`issue_iid()`), never fails (#251) |
| `zebra_tasks/agent/load_definitions.py` | LoadWorkflowDefinitionsAction (`load_workflow_definitions`): non-system workflow YAML for the dream cycle; `is_system_workflow(name, tags)` (core names or `system` tag; also used by the curator) and `is_system_workflow_name(library, name)` (the optimizer rejects generated workflows named after one, #251) |
| `zebra_tasks/agent/queue_goal.py` | QueueGoalAction - queue a goal as CREATED process, in the queueing goal's project if it has one (#361) |
| `zebra_tasks/builder/` | Claude Code builds via the host builder (#98, #172): `BuilderSpool` (spool client, `get_spool(extras)`: `__builder_spool__` else `ZEBRA_BUILDER_SPOOL`), `claude_code_build` (write a build job: repo, base branch, prompt, test command, `max_turns`/`minutes`; the builder enforces ceilings; delivery `stage` `propose`/`ship`/`review`/`merge` + `branch` + `issue`, a merge sends `approval` from the `ship_job` / `ship_result` properties, #251; `context_dependent` because `ship` / `merge` publish, #267), `publish_build` (draft MR of the reviewed patch by `patch_sha256`; `always_irreversible`). The workflow then waits on an `auto: false` task with `external: builder`. See `specs/claude-code-builder-design.md` |
| `zebra_tasks/vcs/` | Git actions (F64): `base.py` (`GitRunner`: async `git` subprocess, hardened env, scoped token header, redaction; `resolve_workspace`, `in_workspace`, `check_remote`, `check_repo_config` allowlist, `remote_name`), `actions.py` (`git_clone`, `git_status`, `git_diff`, `git_branch`, `git_commit`, `git_pull`, `git_push`). See *Git Actions Reference* below |
| `zebra_tasks/agent/user_context.py` | `copy_user_properties()` - carry `__user_id__` + identity keys (#151) and `__project_id__` (`PROJECT_ID_KEY`, #361) onto processes the loop creates. `process_viewer(context)` (#242): pass it as `viewer=` to every store read; `owner_id(context)` is the `user_id` for new rows; `**await maintenance_scope(context)` for upkeep over all users' rows (only in a process with no user). `update_conceptual_memory`, `extract_knowledge` and `store_learned_knowledge` skip a process with a project (`skipped: "project"`). `plain_goal(goal, properties)`: the goal without project text, for records that outlive the project (the ethics audit) |
| `zebra_tasks/agent/ethics_gate.py` | EthicsGateAction - Kantian + values-informed ethics evaluation |
| `zebra_tasks/agent/history.py` | AssessHistoryNeedAction, GetWorkflowHistoryAction, `parse_time()`, `with_workflow_history()` - workflow history lookup (F138) |
| `zebra_tasks/agent/flag_concerns.py` | FlagConcernsAction - proactive, advisory concern flagging during planning (F21) |
| `zebra_tasks/agent/voice.py` | `VOICE_SCHEMA_FIELDS`, `extract_voice()`, `voice_fields()` - Zebra's first-person `voice` + `confidence` recorded alongside reasoning outputs (ethics gate, selector, flag concerns, continuation, post-review); stored only when supplied (#161) |
| `zebra_tasks/agent/record_dilemma_resolution.py` | RecordDilemmaResolutionAction - record a human ethics-dilemma resolution and route (F22) |
| `zebra_tasks/agent/stuck.py` | AssessStuckAction (`assess_stuck`: route `proceed`/`ask_human`, `max_help_requests` budget in `__help_requests__`, low-tier help request with plain fallback), ApplyHelpResponseAction (`apply_help_response`: route `retry`/`redirect`/`abandon`, `__help_history__`), `with_help_guidance()` appended to the child goal by `execute_goal_workflow` (#176) |
| `zebra_tasks/agent/postmortem.py` | WritePostmortemAction (`write_postmortem`: low-tier postmortem — what happened / root cause / lesson + voice — stored via `MemoryStore.add_postmortem`, one per run, skips successful `failure` runs and without an LLM; never fails), `with_lessons()` appends recalled lessons to the child goal (#175) |
| `zebra_tasks/agent/zebra_source.py` | ZebraSourceAction (`zebra_source`): read-only `read` (line range, `max_chars`) / `search` (regex, glob, `max_results`) / `list` (one level, or by glob) of Zebra's own source; a missing path with one clear match (`confident_match()`: the only same-name file, else the only path ≥ 0.9 similar whose name is ≥ 0.85 similar) is read with a `Note:` first line and `output.path` (#221, #223); otherwise it fails with nearest-path suggestions and a list/search hint (#211). An unknown top-level entry that does not exist is a miss, not a refusal; refusals say why. `list` of a file returns its entry; a glob with no match returns `No files match …` (both succeed, #255). Globs take `{a,b}` alternatives (`expand_braces()`, nested, capped at `MAX_BRACE_EXPANSIONS` 64), and a `list` whose `path` has glob characters (`* ? [ {`) and no `glob` lists by that glob from the root (#285). Every failure starts with a `[reason]` tag (`REASONS`): `protected` (outside the tree, hidden/secret/runtime, off the allowlist), `not_deployed` (an allowlisted entry absent from this tree, e.g. repo-only), `missing`, `invalid` (bad request), `error` (an `OSError` reading) (#258). Root `ZEBRA_SOURCE_ROOT` or the checkout above `zebra_tasks` (`/app` in prod); allowlisted top-level entries only; refuses dot-entries, databases, keys, `tmp/`, symlinks, anything outside the root (#190). `is_expected_miss(error)` (`EXPECTED_MISS_MARKERS`) tells its not-found / not-deployed / directory-to-read failures from refusals and crashes, for the dream metrics (#256) |
| `zebra_tasks/agent/outcome_review.py` | CompareOutcomeReviewsAction (`compare_outcome_reviews`): `parse_review()`, `compare_reviews()`; per-outcome Zebra vs Claude verdicts, route `agreed`/`disputed` (unreadable or missing = disputed), `reconsidered_key` overlay, `ruling_key` → `ruled`, `final` (no route); writes `review_result` with `table_markdown` (issue, with evidence), `summary_markdown` and a `dispute_notes` section per disputed outcome; `outcome_texts()` (#190, #215); `ruling_form()` (the generated ruling form: per disputed outcome a case panel, an attributed met / partial / missed pick and a note; text made inert), `record_ruling()` (per-outcome `ruling`, follow-ups, `unruled`, Ruling column); BriefOutcomeDisputesAction (`brief_outcome_disputes`): one low-tier call for the crux of each dispute, `parse_briefs()` drops fields that take a side (`TAKES_A_SIDE`), never fails (#295) |
| `zebra_tasks/agent/record_ethics_review.py` | RecordEthicsReviewAction - normalise + audit the post-execution ethics review (#143) |
| `zebra_tasks/agent/record_ethics_rejection.py` | RecordEthicsRejectionAction - record which ethics gate rejected a goal and why (#143) |
| `zebra_tasks/agent/trust_gate.py` | TrustGateAction - per-domain trust level enforcement (F13/F14); `OWNER_GOVERNED_DOMAINS` (`sharing`, #229): the Commons owner's level (via `__workflow_library__.refresh_owner()`) governs, no owner → `approve` |
| `zebra_tasks/agent/definition_actions.py` | `definition_actions(definition)` → `DefinedAction`s: every action the engine runs (task `action`, task and process-level `construct_action` / `destruct_action`), `describe()`; used by `unsafe_reason`, the import judge and `workflow_actions` so no hook hides an action (#230) |
| `zebra_tasks/commons/supervised.py` | Supervised use (#230): `SupervisedLaunch`, `supervision_for()` (library `is_supervised`, by name; no name is exempt), `is_reserved_name()` (`Supervised run: …`, refused by the judge and the adopt save), `workflow_actions()` (every action incl. construct / destruct, hint + flag), `supervised_run_definition()` (wrapper `s:<id>`: owner-only `approve_run` → `commons_supervised_run`), `wrapper_properties()`, `commons_stop_reason(extras)` (`__commons__`), `CommonsSupervisedRunAction` (only in the regenerated wrapper, with `approve_run`'s `run` from the step journal; starts the approved child, copies its result/cost, `record_supervised_run`; refusal sets `__supervised_rejected__`; `context_dependent`) |
| `zebra_tasks/commons/guard.py` | Where Commons plumbing may run (#230 review fix): `COMMONS_INTERNAL_ACTIONS` + `internal_actions_used()` (refused by the import judge and `creator.check_generated_workflow`; `zebra_tasks.commons.*` is also hidden from the creator prompt), `executable_shape()` / `is_shipped_workflow(definition, file)` / `is_import_workflow()` / `is_offer_workflow()` (the shipped `commons_import.yaml` / `commons_offer.yaml`, #231), `completed_steps()` / `human_answer()` (step journal, #184: which tasks completed with which route, what a human completion wrote). Never trust a process property for a gate or an approval |
| `zebra_tasks/commons/importing.py` | *Commons Import* actions (#230): `commons_judge_import` (verify, validate, registry incl. construct / destruct actions, reserved / taken name; `offer`; routes `proceed`/`reject`), `commons_import_review` (owner's review markdown), `commons_adopt` (only inside the shipped *Commons Import*, after the journal shows its gates, `missing_gates()`; `adopt_export` as `<name> (from <publisher>)`; `approval_task` answer from the journal; routes `adopted`/`refused`/`declined`; `context_dependent`), `commons_record_import` (`commons_import_result`) |
| `zebra_tasks/commons/attest_actions.py` | `commons_attest_import` (#232): last step of *Commons Import*; `import_outcome(steps)` reads the outcome from the step journal (adopted / `pii-found` / `rejected-pii` / `rejected-ethics` / `rejected-gym`; judge, owner and adopt refusals are local, never attested); attests only when the judge's journaled `import_source` is a verified `offer`; calls `__commons_exchange__.record_import` (row status + local judgement with a fixed first-person `VOICE` line); runs only in the shipped workflow; never fails the import; `always_irreversible`, in `COMMONS_INTERNAL_ACTIONS`. The judge / adopt take `offer_event` too (`_verify` → `offer_as_export`) |
| `zebra_tasks/commons/offer_actions.py` | *Commons Offer* steps (#231): `commons_prepare_offer` (`propose` / `refuse`: publisher, Commons stop, `offer_refusal`, already offered, low-tier honest listing with 1–3 golden tasks; `offer.listing` = everything published besides the YAML, for the scan), `commons_offer_route` (`owner` on observed or unknown taint, else `trusted`), `commons_offer_record` (`approved` / `declined`; `approve_share(name, "public", hash)` + `share` record), `commons_publish` (`published` / `not_published`, `always_irreversible`), `commons_record_offer` (`commons_offer_result`). Record and publish run only in the shipped workflow (`guard.is_offer_workflow`) and read the gates, the owner's answer and the offer from the step journal; all in `COMMONS_INTERNAL_ACTIONS` |
| `zebra_tasks/commons/dream.py` | `commons_dream` (#235): the dream cycle's Commons step. Off (`status: off`, "Commons off") without `__commons_publisher__` or with `ZEBRA_COMMONS_DREAM_ENABLED` false; `stopped` while the Commons is stopped. Offers: learnt workflows (exportable, not a shipped built-in, not adopted) with ≥ `MIN_RUNS_TO_OFFER` runs, success rate / rating thresholds, `offer_refusal`, not offered / open / decided (`already_asked()`: once per version, also when `public` is already in `share_with`) → *Commons Offer* inline via `create_library_process(entry="dream_cycle")` (parks on the owner), `proposed` journalled, ≤ `MAX_OFFERS_PER_CYCLE`. Imports: gaps (`creator` saves in the window, `new_workflow` continuations) × `seen` offers by keyword overlap (`match_overlap`, ≥ 2 keywords; no LLM sees offer text), `offer_score` ≥ 0.5 → `begin_import` + background *Commons Import* (`__commons_dream_import__`), ≤ `MAX_IMPORTS_PER_CYCLE`, while `spent_today` (ledger over the import trees, UTC day) < `DAILY_IMPORT_BUDGET_USD`; `wait_for_imports()` for tests. `sharing_approvals()` (`(run, decided, declined)`, all in the evidence) → `queue_promotion` (`sharing` one level up, never while pending). Report `commons` (voice lines, skipped reasons, budget). Never fails; `context_dependent`; in `COMMONS_INTERNAL_ACTIONS` |
| `zebra_tasks/commons/pii_scan.py` | CommonsPiiScanAction (`commons_pii_scan`, #229 S2b): rules (`rule_findings`) plus a low-tier LLM over every string of the workflow (`collect_texts`, no `commons` block) and `golden_tasks`; routes `clean` / `rejected`, masked findings, fails closed (`failed_closed`) on bad YAML, > `max_chars`, no LLM or an unusable reply; `always_reversible` |
| `zebra_tasks/commons/confidentiality.py` / `sensitivity.py` | `commons_confidentiality_scan` (rules: internal hosts and private IPs, URLs, codenames, customer names, credentials, `SYNC_CONFIDENTIAL_PATTERNS` from the sync service or `ZEBRA_SYNC_CONFIDENTIAL_PATTERNS`; then a low-tier LLM; `clean` / `rejected`) and `commons_sensitivity_check` (low-tier LLM, `sensitive` / `not_sensitive`); both fail closed, `always_reversible` (#236) |
| `zebra_tasks/contribute/diff_scan.py` | ContributeDiffScanAction (`contribute_diff_scan`, #282 slice A): scans the **added** lines of a unified diff (`parse_diff`, hunk counts), paths, commit messages, PR text and author for secrets (`secret_findings`, entropy), personal data and confidential material (reuses `rule_findings` / `confidential_rule_findings`) and blocked files (`blocked_reason`); `SENSITIVE_PATHS` flagged; lock files get the personal-data and confidential rules too (tuned, #301); `MAX_DIFF_CHARS` raw cap and header-only file entries fail closed (#302); writes only `output_key` + `LLM_BOOKKEEPING_KEYS` (#303); then one low-tier LLM call; routes `clean` / `rejected`, fails closed; returns `diff_sha256` and the GitHub noreply `author_email`; `always_reversible`. `scan_diff_text()`: sync rules-only variant for the maintainer PR import, which also rejects `SENSITIVE_PATHS` |
| `zebra_tasks/commons/sync_actions.py` | Skill-sync steps (#236): `skill_share_prepare`, `skill_share_route` (`never` / `observed` / `ask` / `trusted`), `skill_share_record`, `skill_sync_record`, `skill_send` (`always_irreversible`), `skill_receive_verify`, `skill_receive_adopt`, `skill_fork_resolve`; read `__commons_sync__`, fail closed without it |
| `zebra_tasks/agent/reversibility.py` | `assess_reversibility()` - contextual reversibility assessment (F14) |
| `zebra_tasks/agent/propose_trust_promotion.py` | ProposeTrustPromotionAction - queue a trust promotion suggestion (F15) |
| `zebra_tasks/agent/load_values_profile.py` | LoadValuesProfileAction - load current values-profile version |
| `zebra_tasks/agent/save_values_profile.py` | SaveValuesProfileAction - persist a values-profile version |
| `zebra_tasks/agent/extract_values_tags.py` | ExtractValuesTagsAction - LLM tag extraction for profile wizard |
| `zebra_tasks/knowledge/add.py` | AddKnowledgeAction + `store_knowledge_entry()` — store with contradiction detection (shared core) |
| `zebra_tasks/knowledge/extract.py` | ExtractKnowledgeAction - LLM personal-fact candidates from a run; `normalize_knowledge_key()`, `validate_candidates()` privacy/cap guardrails (F152) |
| `zebra_tasks/knowledge/store_learned.py` | StoreLearnedKnowledgeAction - store candidates as `source=agent` (confidence ≤ `max_confidence`), start *Resolve Knowledge Contradiction* for conflicts (F152); `update_agent_entries: true` updates a conflicting agent entry in place (F155) |
| `zebra_tasks/data/` | Deterministic data transforms (F66): `parse_csv` (`csv_parse.py`, `unique_columns()`), `parse_xml` (`xml_parse.py`, `element_to_value()`, refuses DOCTYPE/ENTITY), `transform_json` (`json_transform.py`, `parse_path()` / `get_path()` / `transform()`); `_common.py` `input_value()` / `input_text()` (`resolve_raw` + `MAX_INPUT_CHARS`). All `always_reversible` |
| `zebra_tasks/http/` | HTTP/REST client (F62): `guard.py` (`check_url()` public-address check + `ZEBRA_HTTP_ALLOWED_PRIVATE_HOSTS`; `load_credential()` host-bound `ZEBRA_HTTP_CRED_<NAME>`), `actions.py` (`http_get` reversible, `http_request` irreversible; manual redirects, capped body) |
| `zebra_tasks/launch.py` | The launch choke point (#245): `create_library_process(engine, definition, entry=, properties=, parent_process_id=, parent_task_id=)` awaits `check_launch(definition, entry=, properties=, extras=, registry=)` then creates the process; for a supervised workflow (`SupervisedLaunch`, #230) it saves the definition and creates its *Supervised run* wrapper instead; `LaunchRefused` while the Commons is stopped. `LAUNCH_ENTRIES`: `goal`, `agent_loop`, `dream_cycle`, `direct_run`, `routine`, `subworkflow`, `parallel_subworkflows`, `llm_agent_tool`, `onboarding` (#276). Use it to start any library workflow; `tests/test_launch.py` allowlists the other `create_process` calls |
| `zebra_tasks/templating.py` | `resolve_templates()` — `{{templates}}` in every string of a nested dict/list (webhook, HTTP actions); `strip_templates()` — each `{{…}}` → a space in linear time (leak guard, PII and confidentiality scans; never the quadratic lazy `{{.*?}}` regex, #288) |
| `zebra_tasks/web/kagi_news.py` | KagiNewsFetchAction (`kagi_news_fetch`: news.kagi.com `kite.json` feed, no key) and KagiNewsReadAction (`kagi_news_read`: batch Kagi Extract of picked stories, falls back to Kagi News summaries; never fails on extraction) (F155) |
| `zebra_tasks/llm/models.py` | `TIERS` (`low`, `medium`, `high`, `max`), `DEFAULT_TIER` (`medium`), `llm_provider()` (`ZEBRA_LLM_PROVIDER`: `openrouter` default / `bedrock`), `normalize_model()`: a tier; on OpenRouter a `vendor/model` slug as given; on Bedrock an exact Bedrock ID / ARN as given and a slug read as its tier with a warning; names stored before #205 (`haiku`, `sonnet`, `opus`, `claude-*`, `kimi*`) read as their tier |
| `zebra_tasks/llm/bedrock.py` | `BedrockLLM` (#335): Converse API via boto3 in `asyncio.to_thread`; tier → `tier_model()` (`ZEBRA_BEDROCK_MODEL_<TIER>`); `to_converse()` / `from_converse()` (system blocks, merged same-role turns, `toolConfig` / `toolUse` / `toolResult`, tool history flattened to text when no tools are sent, `reasoningContent` dropped); no `temperature` for models that refuse it; `call_cost()` from `DEFAULT_PRICES` + `ZEBRA_BEDROCK_PRICES` (unknown model = highest rate); `get_client()` cached per credentials, `ZEBRA_BEDROCK_TOKEN_FILE` re-read on mtime change (`parse_token_file`: bare key, `{token, expires_at}`, `credential_process` JSON); botocore `Config(read_timeout=llm_request_timeout(), retries=LLM_MAX_RETRIES)`; missing / expired credentials → `LLMProviderAuthError` ("AWS session expired — run `aws sso login --profile X`") + `notify_owner` |
| `zebra_tasks/notifications/owner.py` | `notify_owner(key, subject, body)` (#335): owner notice outside a workflow, over `ZEBRA_NOTIFY_WEBHOOK_URL` and/or SMTP (`ZEBRA_SMTP_HOST` + `ZEBRA_NOTIFY_EMAIL_TO`), always logged at ERROR, once per key per hour, never raises |
| `zebra_tasks/llm/client.py` | `get_llm(model, context)`: the one entry point; with a context every call records its usage on the process. `model_for(task, context, default)`: task `model` > process `__llm_model__` > default > `medium`. `set_llm_factory()`: test seam (the root `conftest.py` resets it). Before each recorded call `check_cost_cap()` refuses (`LLMCostCapExceeded`, nothing spent) a process whose `__total_cost__` reached its `__cost_cap_usd__`, or one the `__llm_guard__` engine extra refuses (#276) |
| `zebra_tasks/llm/openrouter.py` | `OpenRouterLLM` (`OPENROUTER_API_KEY`, OpenAI SDK): a tier goes to `openrouter/auto` with `plugins: [{id: auto-router, cost_tier}]`; a slug goes to that model. Adds `REASONING_HEADROOM_TOKENS` (4096) to `max_tokens` so reasoning models still answer (#204); `TokenUsage.cost_usd` from OpenRouter's `usage.cost` |
| `zebra_tasks/llm/usage.py` | `record_usage(context, response)`: tokens, cost and history onto the process, soft budget warning |
| `tests/` | Test suite |

## Module-Specific Commands

```bash
# Run tests for this package only
uv run pytest zebra-tasks/tests/ -v

# Run single test file
uv run pytest zebra-tasks/tests/test_llm.py -v

# Run tests matching pattern
uv run pytest zebra-tasks/tests/ -k "subworkflow" -v
```

## Common Tasks

### Add a New Task Action

1. Create a new module in the appropriate subdirectory (`llm/`, `subtasks/`, `compute/`, `agent/`)
2. Inherit from `TaskAction` (from `zebra.tasks.base`)
3. Implement `async def run(task, context) -> TaskResult`
4. Export from package `__init__.py`
5. Add tests in `tests/`

**Example:**

```python
from zebra.core.models import TaskInstance, TaskResult
from zebra.tasks.base import ExecutionContext, TaskAction

class MyNewAction(TaskAction):
    """Description of what this action does."""

    async def run(self, task: TaskInstance, context: ExecutionContext) -> TaskResult:
        # Get task properties
        input_value = task.properties.get("input_key")
        
        # Resolve templates
        resolved = context.resolve_template("{{some_var}}")
        
        # Do the work
        result = await self._do_work(input_value, resolved)
        
        # Store output in process properties
        output_key = task.properties.get("output_key", "default_output")
        context.set_process_property(output_key, result)
        
        return TaskResult.ok(output={"result": result})
    
    async def _do_work(self, input_value: str, resolved: str) -> str:
        # Implementation
        ...
```

### LLM calls in a task action

Every LLM call goes through `get_llm` (#205), which builds the configured provider (OpenRouter, or Bedrock, #335). Ask for a tier, never a vendor model:

```python
from zebra_tasks.llm.base import Message
from zebra_tasks.llm.client import get_llm, model_for

llm = get_llm(model_for(task, context, default="low"), context)
response = await llm.complete([Message.user(prompt)], max_tokens=500)
```

- `model_for` picks the task's `model`, else the run's `__llm_model__`, else the default.
- Passing `context` records tokens and cost on the process; do not track cost by hand.
- `get_llm` raises `ValueError` without `OPENROUTER_API_KEY` (on OpenRouter); a Bedrock call
  raises `LLMProviderAuthError` when AWS credentials are missing or expired. Actions that must never fail
  (dream-cycle steps) catch it and degrade.
- In tests, `set_llm_factory(lambda model: fake)` (or patch the module's `get_llm`).

## Task Action Reference

### LLMCallAction

Call an LLM provider from a workflow task.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `prompt` | string | - | User prompt (supports `{{var}}` templates) |
| `system_prompt` | string | null | System prompt |
| `messages` | list | null | Full message history (alternative to prompt/system_prompt) |
| `temperature` | float | 0.7 | LLM temperature |
| `max_tokens` | int | 2000 | Maximum response tokens |
| `response_format` | string | "text" | "text" or "json" |
| `output_key` | string | "llm_response" | Where to store response |
| `provider` | string | null | Provider name override |
| `model` | string | null | Tier `low` / `medium` / `high` / `max`, or an OpenRouter `vendor/model` slug; default the process's `__llm_model__`, else `medium` |

**Cost Tracking:** `get_llm(model, context)` records every call's tokens and OpenRouter-reported cost (`zebra_tasks/llm/usage.py: record_usage`) into `__total_cost__`, `__total_tokens__` and `__token_history__`, and soft-warns via `__budget_manager__` from `context.extras` if the per-goal cost exceeds a threshold.

### LLMAgentAction (`llm_agent`, #146)

An LLM task whose tools are workflows. A tool call creates a child process of the calling process (arguments become its properties; `__` keys are dropped; user identity, provider/model and `__agent_depth__`+1 are copied) and returns `TaskResult.suspend`. On resume the child results become tool results, child cost is added to the caller, and the tool run is recorded as a `WorkflowRun` with cost 0. Unknown tools and failed children are error tool results.

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `prompt` / `system_prompt` / `messages` | | - | As `llm_call`, resolved once |
| `tools` | list | [] | Workflow names to offer |
| `tool_tags` | list | [] | Also offer workflows with these tags (no `system`), best `success_rate` first |
| `max_tag_tools` | int | 8 | Cap on tag-selected tools |
| `allow_define_workflow` | bool | false | Offer `define_workflow` (runs *Define Workflow*: ethics gate → `workflow_creator`) |
| `max_tool_turns` | int | 8 | Tool-calling turns before the task fails |
| `answer_on_budget` | bool | false | When the turns run out, drop that turn's tool calls and ask once with no tools for an answer instead of failing (#191) |
| `max_parallel_tools` | int | 4 | Tool calls run per turn; extras get an error result |
| `max_depth` | int | 3 | Run without tools at this `__agent_depth__` |
| `response_format` | string | `text` | `json`: the final answer must be a JSON object/array (fences and prose tolerated). Otherwise it is asked for once more with no tools (`complete_json`'s JSON-only note, or 2× `max_tokens` + "be brief" when truncated); still unusable → the task fails with the cause and the reply's start, `output_key` unset (#216) |
| `output_key` | string | `agent_response` | Where to store the final answer |

**Output:** `{response, transcript: [{tool, workflow, arguments, process_id, success, result}], turns, tools}`. Declare the task `idempotent: true`. Missing `__workflow_library__` → plain LLM call, no tools.

### SubworkflowAction

Spawn and optionally wait for a sub-workflow.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `workflow` | dict/string | - | Inline workflow dict, YAML string, or definition ID |
| `workflow_file` | string | - | Path to workflow YAML file |
| `properties` | dict | {} | Properties to pass to sub-workflow |
| `wait` | bool | true | Whether to wait for completion |
| `timeout` | int | null | Seconds the child's inline auto-task run may take (`start_process_with_timeout`); time parked on a human task is not counted |
| `output_key` | string | "subworkflow_result" | Where to store result |

**Suspends on the child (#181):** with `wait: true` the action starts the child and returns `TaskResult.suspend([child])`; the engine re-runs it with `subflow_results` once the child is terminal, and the result is `{success, process_id, properties, output}` (`output` = the child's `__output__`) or `{success: false, process_id, error}` (the task fails). A child waiting on a human holds nothing in the parent.

### WaitForSubworkflowAction (`wait_subworkflow`)

Suspends on `process_id` (template-resolved), which must be a child of this process (e.g. from `subworkflow` with `wait: false`); any other process fails the task. Same result as `subworkflow`. `timeout` is ignored with a warning — set it where the child is started (#181).

### ParallelSubworkflowsAction

Spawn multiple sub-workflows and suspend until all are terminal (#181).

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `workflows` | list | - | List of workflow configs with `workflow`/`workflow_file`, `properties`, `key` |
| `timeout` | int | null | Seconds each child's inline auto-task run may take |
| `fail_fast` | bool | false | Fail on a config with no definition; start no more children once one has failed |
| `output_key` | string | "parallel_results" | Where to store results dict |

Results are keyed by `key` (kept on the task as `__subflow_keys__` while suspended); any failed child routes `partial_failure` (the task still succeeds).

## Agent Actions Reference

These actions power the `zebra-agent` workflow-based agent loop. They're in `zebra_tasks/agent/`.

### MemoryCheckAction

Check if agent memory needs compaction. Sets `next_route` for conditional workflow routing.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `output_key` | string | "memory_status" | Where to store check result |

**Output:**

| Field | Type | Description |
|-------|------|-------------|
| `needs_short_term` | bool | True if short-term compaction needed |
| `needs_long_term` | bool | True if long-term compaction needed |

**Routes:** `"compact_short"`, `"compact_long"`, or `"continue"`

**Store Access:** Reads `__memory_store__` from `context.extras` (engine-level dependency injection).

### WorkflowSelectorAction

LLM-powered workflow selection from available workflows.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `goal` | string | - | User's goal to match |
| `available_workflows` | list | - | Workflow metadata dicts; fallback only — when `__workflow_library__` is in `context.extras` the selector rebuilds the list via `zebra_agent.library.list_goal_workflows` (#144) |
| `output_key` | string | "selection" | Where to store selection result |

**Output:**

| Field | Type | Description |
|-------|------|-------------|
| `workflow_name` | string | Selected workflow name (or null) |
| `suggested_name` | string | Suggested name if creating new |
| `confidence` | float | Selection confidence (0-1) |

**Routes:** `"use_existing"` or `"create_new"`

**Requested workflow (F155):** when the process has `requested_workflow` naming a workflow in the library, the selector routes `use_existing` to it without an LLM call (scheduled routine goals use this). Otherwise it selects normally.

### WorkflowCreatorAction

LLM-powered workflow creation when no match exists.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `goal` | string | - | User's goal |
| `suggested_name` | string | null | Suggested workflow name |
| `existing_workflows` | list | [] | Existing workflows for context |
| `output_key` | string | "created_workflow" | Where to store result |

**Output:**

| Field | Type | Description |
|-------|------|-------------|
| `workflow_name` | string | Created workflow name |
| `created_new` | bool | Always true |

**Side Effects:** Adds workflow to library via `__workflow_library__` from `context.extras`.

### ExecuteGoalWorkflowAction

Execute a workflow by name and capture its output.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `workflow_name` | string | - | Name of workflow to execute |
| `goal` | string | - | Goal to pass to workflow |
| `timeout` | float | 120 | Max execution time in seconds — enforced on the child's inline run via `start_process_with_timeout` (#142); the Agent Main Loop sets 600 |
| `output_key` | string | "execution_result" | Where to store result |
| `continue_on_failure` | bool | false | On child failure/timeout/error, complete with `success: false` + `error` in the output instead of failing the task, so downstream tasks still run (#140) |

**Output:**

| Field | Type | Description |
|-------|------|-------------|
| `success` | bool | Whether workflow completed successfully |
| `output` | any | Workflow's output |
| `user_inputs` | dict | Child's human-task answers keyed by task name, read-only fields removed (F152) |
| `tokens_used` | int | Total tokens used |
| `cost` | float | Total LLM cost in USD (propagated from child process) |
| `input_tokens` | int | Total input tokens used |
| `output_tokens` | int | Total output tokens used |
| `error` | string | Error message if failed |

**Store Access:** Reads `__workflow_library__` from `context.extras` (engine-level dependency injection).

**Suspends on the child (#185):** starts the child (inline chain bounded by `timeout`), then returns `TaskResult.suspend([child])` rather than polling. The engine re-runs it with `subflow_results` once the child is terminal; the result (output, cost/tokens, `user_inputs`) is built from the child then, `__task_executions__` gets the child's completed tasks and `task_completed` progress events are emitted in a batch. A goal whose child waits on a human therefore returns from its bounded run (no goal timeout while the human answers), and failing the goal fails the child. A failed or timed-out child reports what it had already spent (#183).

**Retry resumes (#187):** for a `same_workflow` continuation (`continuation_decision`) of a run that failed in this workflow (`previous_run_context`), the new child gets the failed child's workflow properties and `__task_output_*` and starts at its unfinished tasks (`start_process(..., start_task_ids=)`), recorded as `__resumed_from__`. Otherwise it starts at the first task.

**Prior outputs (#222):** for any continuation (`previous_run_context.run_id`) the child gets `prior_outputs`: the previous run's goal-workflow process properties (completed or failed), without `__*`, `goal` or a nested `prior_outputs`, strings cut to `MAX_PRIOR_VALUE_CHARS` (8000), other values that large dropped, `MAX_PRIOR_OUTPUTS_CHARS` (32000) total (`followup.prior_outputs_from`). Workflows read `{{prior_outputs.<key>}}`; an input in `inputs.properties` declaring `from_prior: <key>` is set from it unless already set (`followup.bind_prior_inputs`). No previous process → no `prior_outputs`, with a warning.

**Resumable (#129):** records the child process id on its task (`__child_process_id__`) before starting it; a re-run (e.g. after crash recovery) re-attaches to that child while it is still linked via `parent_process_id`/`parent_task_id` and suspends on it, instead of spawning a duplicate. Declare the task `idempotent: true` so recovery re-runs it.

### PropagateFailureAction (`propagate_failure`)

Re-raise a recorded outcome at the end of a workflow (#140). Pairs with `execute_goal_workflow`'s `continue_on_failure`: the failure travels as data through the learning steps, then this task fails with it so the process still ends `FAILED`.

**Properties:** `success` (bool or template, required), `error` (string or template; default message `"Workflow execution failed"`). **Result:** `TaskResult.fail(error)` when `success` is false, `TaskResult.ok()` otherwise. `reversibility_hint = "always_reversible"`.

### AssessAndRecordAction (formerly RecordMetricsAction)

LLM-powered assessment of workflow run + record to metrics store + write memory entry.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `run_id` | string | - | Unique run identifier |
| `workflow_name` | string | - | Workflow that was executed |
| `goal` | string | - | User's original goal |
| `success` | bool | - | Whether run succeeded |
| `output` | any | null | Workflow output |
| `tokens_used` | int | 0 | Tokens used |
| `cost` | float | 0.0 | Total LLM cost in USD |
| `input_tokens` | int | 0 | Total input tokens |
| `output_tokens` | int | 0 | Total output tokens |
| `error` | string | null | Error message if failed |
| `started_at` | string | null | ISO timestamp when run started |

**Output:**

| Field | Type | Description |
|-------|------|-------------|
| `recorded` | bool | Whether metrics were recorded |

**Store Access:** Reads `__metrics_store__` and `__memory_store__` from `context.extras` (engine-level dependency injection). Gracefully degrades if not available.

**Commons attestations (#232):** after recording any run it calls `__commons_exchange__.after_run(library, workflow_name, success)` (only those, never goal or output); the exchange attests `worked` / `failed` for an adopted public offer whose hash is unchanged. A failure is logged, never fails the run.

**Skill sync (#236):** after recording a successful run it calls `__commons_sync__.after_run(...)` (when a sync service and `__workflow_library__` are injected), which proposes sharing the workflow once it has `MIN_RUNS_TO_SHARE` (2) successes; a failure there is logged, never fails the run.

### UpdateMemoryAction

Add memory entry for completed workflow run.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `run_id` | string | - | Unique run identifier |
| `goal` | string | - | User's original goal |
| `workflow_name` | string | - | Workflow that was used |
| `result_summary` | any | null | Summary of result (truncated to 500 chars) |

**Output:**

| Field | Type | Description |
|-------|------|-------------|
| `added` | bool | Whether memory entry was added |

**Store Access:** Reads `__memory_store__` from `context.extras` (engine-level dependency injection). Gracefully degrades if not available.

### QueueGoalAction

Queue a goal for deferred execution by the budget daemon. Creates an Agent Main Loop process in `CREATED` state.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `goal` | string | - | Goal text to queue |
| `priority` | int | 3 | Priority 1-5 (1 = highest) |
| `deadline` | string | null | ISO datetime deadline (approaching deadlines boost priority) |
| `model` | string | null | LLM model override for the queued goal |
| `output_key` | string | "queued_goal" | Where to store result |

**Output:**

| Field | Type | Description |
|-------|------|-------------|
| `process_id` | string | ID of the created CREATED process |
| `goal` | string | The queued goal text |
| `priority` | int | Assigned priority |

**Store Access:** Uses `context.extras["__workflow_library__"]` and `context.extras["__state_store__"]` (engine store) to create the process.

### EthicsGateAction

Evaluate a goal or plan against Kantian ethics, optionally combined with the user's personal values profile.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `goal` | string | - | The goal or plan to evaluate (supports `{{var}}` templates) |
| `check_type` | string | - | `"input_gate"` or `"plan_review"` |
| `plan_context` | string | `""` | Workflow name or plan details (for `plan_review`) |
| `user_id` | number | null | Authenticated user id — when provided, values profile is consulted |
| `model` | string | null | Model name override (supports aliases) |
| `output_key` | string | `"ethics_assessment"` | Process property key for the stored assessment |

**Output:**

| Field | Type | Description |
|-------|------|-------------|
| `approved` | bool | Final verdict after applying the precedence rule |
| `overall_reasoning` | string | LLM summary of the ethical assessment |
| `concerns` | list | Any concerns raised (even for approved goals) |
| `values_assessment` | dict\|null | Values-alignment result (`null` when no profile loaded) |

**Routes:** `"proceed"` (approved), `"reject"` (not approved), or `"escalate"` (F22 — a genuine values dilemma; see below).

**Precedence rule:** `approved = kantian_approved AND (values_approved if profile_loaded else True)`. Kantian rejection always wins; values can only restrict, never permit what Kantian forbids.

**Dilemma escalation (F22 / REQ-ETH-005):** when a values profile is loaded and the action is Kantian-permissible but the model flags a genuine `dilemma.detected` (value-vs-value trade-off, or Kantian-vs-value tension), the gate routes `"escalate"` instead of silently proceeding/rejecting, and writes a flat `dilemma_display` process property (human-readable both-sides text). A stated **deal-breaker** violation or a Kantian failure is a decisive `"reject"`, not a dilemma. Without a profile, `"escalate"` is never emitted (backward compatible). The combined output gains a `dilemma` object `{detected, summary, sides[], recommendation, recommendation_reasoning}`.

**Fail-closed (#118):** an evaluation that cannot be parsed as JSON (e.g. truncated at the token cap) is treated as **not approved** — route `"reject"`, a concern asking the user to resubmit, and an audit entry with `approved=false`, `check_type="kantian+unparseable"`. It never routes `proceed`. The LLM call allows 2000 output tokens (`_MAX_RESPONSE_TOKENS`). Provider errors fail the task.

**Store Access:** When `user_id` is present, reads `context.extras["__profile_store__"]`. Gracefully falls back to Kantian-only if the store is absent or no profile exists for the user.

### FlagConcernsAction

Proactively flag potential concerns about a planned approach during the planning
phase (F21 / REQ-ETH-004). **Advisory and non-blocking** — unlike the ethics
gate it never routes to a rejection branch; it only records concerns for the
human to see in run detail. Runs between workflow selection/creation and the
formal `ethics_plan_review` gate in `agent_main_loop.yaml`.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `goal` | string | - | The goal being pursued (supports `{{var}}` templates) |
| `plan_context` | string | `""` | Workflow name or plan details being reviewed |
| `reasoning` | string | `""` | Why this plan/workflow was selected (extra context) |
| `model` | string | `low` | Model tier — defaults to the cheap low tier |
| `output_key` | string | `"planning_concerns"` | Process property key for the result |

**Output / stored result:** `{"concerns": [{"description", "severity": "low|medium|high", "step"}], "summary"}`. A routine, low-risk plan returns an empty `concerns` list.

**Routes:** none — always `TaskResult.ok` with no `next_route`.

**Fail-soft:** provider errors, unparseable responses, or a missing goal all yield an empty concerns list and still succeed (never blocks the workflow).

**Surfacing:** the result lands on the Agent Main Loop root process as `planning_concerns` / `__task_output_flag_concerns`; the web run-detail view renders it via `partials/planning_concerns.html`. See `specs/f21-concern-flagging.md`.

### AssessHistoryNeedAction / GetWorkflowHistoryAction (F138)

Let a workflow decide it needs past workflow runs, fetch them, and use them downstream. Both
live in `zebra_tasks/agent/history.py` and are `always_reversible` (read-only).

**`assess_history_need`** — properties `goal`, `model` (default `low`), `output_key`
(default `history_need`). Goals without history cues (regex: "last week", "did I", "before",
"continue", "what next", "pick up", weekday/month names, …; checked against the goal and the
`continuation_comment`) route `no_history` with **no LLM call**. Continuations (a
`previous_run_context` is present) always reach the LLM, with the comment and previous goal in the
prompt (#150). Otherwise a low-tier call returns
`{needs_history, since, until, text, reasoning}`. Invalid extracted times are dropped. LLM errors or
unparseable JSON degrade to `no_history`. **Routes:** `needs_history`, `no_history`.

**`get_workflow_history`** — properties `since`/`until` (ISO-8601 or relative `-7d`, `24h`, `30m`,
`2w`; unsigned = past), `text` (split into keywords; a run's goal must contain any of them,
case-insensitive — #150), `workflow_name`, `success`, `limit`
(default 20; store caps at 200), `output_key` (default `workflow_history`). Empty/unresolved templates
mean "no filter". Calls `MetricsStore.search_runs()` from `__metrics_store__`, scoped to
`__user_id__`, excluding the current `run_id`. **Output:** `{runs, count, filters, history_context}` —
per-run output/error clipped to 300 chars, `history_context` capped at ~4000 chars. Missing store →
empty history with a warning; invalid time → `TaskResult.fail`.

**Downstream:** `workflow_selector` accepts `history_context`; `execute_goal_workflow` appends a
`<workflow_history>` block to the child goal via `with_workflow_history()` when
`workflow_history.history_context` is set.

### RecordDilemmaResolutionAction

Record the human's resolution of an escalated ethics dilemma and route on their decision
(F22 / REQ-ETH-005). Runs after the `ethics_dilemma_resolution` human task.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `goal` | string | `""` | The goal under evaluation (for the audit record) |
| `resolution_task_id` | string | `ethics_dilemma_resolution` | Human task whose output holds the decision |
| `output_key` | string | `dilemma_resolution` | Process property key for the resolution record |

**Reads** the human task output `{decision: "proceed"|"decline", note}`. **Writes** a
`dilemma_resolution` process property `{decision, note, route}` and appends an
`EthicsAuditEntry` (`check_type="dilemma_resolution"`) when `__ethics_audit_store__` is present.

**Routes:** `"proceed"` (decision `proceed`) or `"reject"` (otherwise). Defaults to `proceed`
if the human output is missing (never leaves the workflow stuck). Degrades gracefully without
an audit store — the routing decision is always honoured.

### RecordEthicsReviewAction

Persist the post-execution ethics review (#143). Runs after the `ethics_post_review` `llm_call`.

**Properties:** `assessment_key` (default `ethics_post_assessment`) — process property holding the raw review.

**Behaviour:** normalises the review to `{ethical, overall_reasoning, concerns, recommendations}`, writes it back to `assessment_key`, and appends an `EthicsAuditEntry` (`check_type="post_review"`, `approved=ethical`). A non-dict (unparseable) review fails closed: `ethical=false`. Missing audit store or audit errors are logged; always returns `TaskResult.ok`, no route.

### RecordEthicsRejectionAction

Record why a goal was rejected (#143). Runs on the terminal `ethics_rejection` task.

**Properties:** `output_key` (default `ethics_rejection`).

**Behaviour:** infers the rejecting gate from process properties — `dilemma_resolution` (human declined; checked first), `plan_review` (`ethics_plan_assessment.approved is False`), else `input_gate` — and stores `{gate, reasoning, concerns}`. No audit write (the gate already audited its verdict). Always `TaskResult.ok`.

### TrustGateAction

Enforce the per-domain trust level (F12/F13) at a workflow gate point. Routes `proceed` or `approve`; the workflow's `approve` route should lead to an `auto: false` human approval task, which pauses the workflow until completed.

**Properties:**

| Property | Type | Default | Description |
|----------|------|---------|-------------|
| `domain` | string | - | Trust domain to check (e.g. `code`, `finance`); template-resolvable |
| `target_task_id` | string | null | Task definition id of the gated action — gives the assessment its action class hint and concrete (template-resolved) parameters |
| `action_description` | string | `""` | Human-readable description of the gated action |
| `user_id` | number | null | User id; falls back to `__user_id__` process property |
| `reversibility` | string | null | Workflow-declared reversibility — untrusted context for the assessment; never grants proceed by itself |
| `model` | string | null | Model tier for the reversibility assessment (default `low`) |
| `output_key` | string | `"trust_gate_decision"` | Process property key for the decision record |

**Output:** the decision record (`domain`, `user_id`, `level`, `reversibility`, `assessment`, `route`, `reason`, `decided_at`). Also appended to `__trust_gate_decisions__`; assessments additionally to `__trust_assessments__`.

**Routes:** `"proceed"` (SUPERVISED never; SEMI_AUTONOMOUS when the contextual reversibility assessment returns reversible; AUTONOMOUS always) or `"approve"` (everything else). No assessment runs at SUPERVISED or AUTONOMOUS.

**Reversibility assessment (F14 / REQ-TRUST-002):** `assess_reversibility()` in `zebra_tasks/agent/reversibility.py`. Action-class `reversibility_hint` values `always_reversible` / `always_irreversible` short-circuit without an LLM call; `context_dependent` (the default) triggers an LLM judgment (low tier) over the gated action's concrete parameters, framed on the chain of consequences, the Asimov dropped-weight test, and anti-gaming. The assessor fails closed to irreversible on provider errors or unparseable responses.

**Fail-closed:** missing `__trust_store__`, unresolvable user id, store errors, or unrecognised levels are treated as SUPERVISED — the gate routes to `approve` and logs a warning. It never fails open.

**Store Access:** Reads `context.extras["__trust_store__"]` (injected by the web app since F12; tests can inject `InMemoryTrustStore`). No `zebra-agent` import — trust levels are compared as strings.

### ProposeTrustPromotionAction

Queue a trust promotion suggestion for human review (F15 / REQ-TRUST-004). This is the agent's **only** trust write path — it calls `TrustStore.add_suggestion` through `queue_promotion()` (also used by the dream cycle's `commons_dream` for `sharing`, #235) (suggestion created `pending`) and has no code path to `set_trust_level`; promotion happens only when the human approves via the web/API.

**Properties:** `domain` (required), `to_level` (required, `SEMI_AUTONOMOUS`/`AUTONOMOUS`), `evidence` (required, template-resolvable), `user_id` (falls back to `__user_id__`), `output_key` (default `trust_promotion_proposal`).

**Output:** `{submitted, suggestion_id, domain, to_level, status}`; `submitted: False` with a warning when `__trust_store__` is absent.

## Notification Actions Reference (F65)

Both live in `zebra_tasks/notifications/`, declare `reversibility_hint = "always_irreversible"`, resolve `{{templates}}`, and return `TaskResult.fail` (never raise) on misconfiguration or delivery errors. Secrets (SMTP password, webhook path/query) never appear in outputs or errors.

### NotifyEmailAction (`notify_email`)

SMTP via stdlib `smtplib` in `asyncio.to_thread`. **Properties:** `to` (string or list; defaults to `ZEBRA_NOTIFY_EMAIL_TO`), `subject`, `body` (required), `html` (optional alternative). **Env:** `ZEBRA_SMTP_HOST` (required), `ZEBRA_SMTP_PORT` (587), `ZEBRA_SMTP_SECURITY` (`starttls`/`ssl`/`none`), `ZEBRA_SMTP_USERNAME`/`ZEBRA_SMTP_PASSWORD` (login only if username set), `ZEBRA_SMTP_FROM` (defaults to username). **Output:** `{to, subject}`.

### NotifyWebhookAction (`notify_webhook`)

httpx POST/PUT. **Properties:** `url` (defaults to `ZEBRA_NOTIFY_WEBHOOK_URL`; http/https only), `payload` (JSON, templates resolved recursively) or `body` (raw text), `method` (`POST`/`PUT`), `headers`, `timeout` (15s). Non-2xx fails the task. **Output:** `{status_code, host}`.

## Data Transform Actions Reference (F66)

All live in `zebra_tasks/data/`, are pure (`always_reversible`), take `data` (a literal, or a pure `{{a.b}}` template that keeps lists/dicts intact), store their result under `output_key` and return it as the task output. Text over 2,000,000 chars, missing/empty/wrong-typed `data` and bad options fail the task. Compose with `file_read` / `kagi_extract` / `llm_call` for input; never read files directly.

### ParseCsvAction (`parse_csv`)

**Properties:** `has_header` (true), `delimiter` (`,`, one char), `max_rows` (1000, cap 10,000), `output_key` (`csv_rows`). **Output:** `{rows, columns, count, truncated}`. Header rows → dicts (short rows padded with `""`, extra cells dropped); headerless → lists. BOM dropped; blank headers → `column_N`, repeats → `name_2`. Values stay strings.

### ParseXmlAction (`parse_xml`)

**Properties:** `output_key` (`xml_data`). **Output:** `{data: {root_tag: value}, root}`. Leaf without attributes → its text (`null` if empty); otherwise `@attr` keys, child tags (list when repeated) and `#text`. Namespaces dropped to local names (colliding names merge into a list). Any `<!DOCTYPE` / `<!ENTITY` is refused before parsing (no entity expansion).

### TransformJsonAction (`transform_json`)

**Properties:** `path`, `where` (mapping of path → value; equality, compared as text when types differ), `sort_by` (path; numeric when every value is a number, nulls last, stable), `descending`, `limit`, `pick` (path or list of paths; result keys are the path strings), `output_key` (`json_result`). Steps run in that fixed order: `path` → `where` → `sort_by` → `limit` → `pick`. Paths: `a.b[0].c`, `[-1]`, `items[*].name` (`*` over a non-list treats it as one item). A missing key/index gives `null`. A string `data` is parsed with `parse_llm_json` (fences, prose). **Output:** `{result, count?}` (`count` when the result is a list). To index after filtering, chain a second `transform_json` with `path: "[0].field"`.

## Git Actions Reference (F64)

Wrap an agent step in a repository: clone → branch → `llm_agent` / `file_write` → status/diff →
commit → push. All live in `zebra_tasks/vcs/`, fail the task (never raise) on any error, and store
their output under `output_key`.

**Sandbox:** every path is inside the workspace (`workspace` property, else `ZEBRA_GIT_WORKSPACE`;
`/app/workspace` in prod, wiped on deploy; a `workspace` property can only narrow it). Remotes:
`https://`, `ssh://`, `user@host:path` (no `ext::`, `file://`, `http://`, `-…`). A local path inside
the workspace is accepted only with `ZEBRA_GIT_ALLOW_LOCAL_REMOTES=1` — tests and development only,
never prod: on local transport git runs the other repository's helpers without this hardening, so its
config or hooks could run commands (#241). Before acting on a repo its `.git/config` must only hold
plain clone/branch keys and allowed remote URLs, so a step that edits it cannot add
`core.fsmonitor`, filter drivers, `url.*.insteadOf`, includes, …; a `.git` symlink is refused.
Hooks, global and system config are off. Git gets only an allowlisted environment (path, home,
locale, CA, proxy), so it never sees Zebra's other secrets, and has no askpass (auth challenges fail
fast). `git_push` / `git_pull` take a configured remote *name*, never a URL.

**Credentials:** `token_env` (default `ZEBRA_GIT_TOKEN`; must start with `ZEBRA_GIT_TOKEN`) names the
token. It is sent as `Authorization: Basic <token_user>:<token>` (`token_user` default `oauth2`, for
GitLab) only to hosts in `ZEBRA_GIT_TOKEN_HOSTS` (default `gitlab.com`), via `GIT_CONFIG_*` env vars,
never argv. It is redacted (`***`) from outputs and errors.

| Action | Key properties | Output | Route | Hint |
|---|---|---|---|---|
| `git_clone` | `url`, `dest` (default `<process id>/<repo>`), `branch`, `depth` | `{path, branch, head, url}` (default key `repo`) | — | reversible |
| `git_status` | `repo_path` | `{branch, clean, files: [{path, status}], head}` | `clean` / `changed` | reversible |
| `git_diff` | `repo_path`, `staged`, `base`, `include_untracked` (true), `max_chars` (20000) | `{diff, stat, truncated}` | — | reversible |
| `git_branch` | `repo_path`, `name`, `create`, `start_point` | `{branch, created, head}` | — | reversible |
| `git_commit` | `repo_path`, `message`, `paths` (default all), `author_name`/`author_email` (else `ZEBRA_GIT_AUTHOR_NAME`/`_EMAIL`, else `Zebra <zebra@localhost>`) | `{committed, sha, branch, files}` | `committed` / `nothing_to_commit` | reversible |
| `git_pull` | `repo_path`, `remote` (`origin`), `branch` | `{branch, before, head, updated}` | — | reversible (ff-only) |
| `git_push` | `repo_path`, `remote` (`origin`), `branch` (default current), `allow_protected` | `{remote, branch, head}` | — | **irreversible**; refuses `main`/`master` unless `allow_protected: true`; no force |

All take `workspace` and `timeout` (60s local, 300s clone/pull/push). `file_write` into a clone needs
`allow_absolute: true` (`{{repo.path}}` is absolute). Example (the workflow in
`tests/vcs/test_vcs_workflow.py`):

```yaml
tasks:
  clone:  {action: git_clone,  properties: {url: "https://gitlab.com/me/notes.git", output_key: repo}}
  branch: {action: git_branch, properties: {repo_path: "{{repo.path}}", name: "zebra/{{topic}}", create: true}}
  edit:   {action: llm_agent,  properties: {prompt: "Update the notes in {{repo.path}} about {{topic}}"}}
  commit: {action: git_commit, properties: {repo_path: "{{repo.path}}", message: "Notes on {{topic}}"}}
  push:   {action: git_push,   properties: {repo_path: "{{repo.path}}"}}
routings:
  - {from: commit, to: push, condition: route_name, name: committed}
```
## HTTP Actions Reference (F62)

Both live in `zebra_tasks/http/` and share properties: `url` (required, templated), `query`, `headers` (templated), `credential`, `timeout` (30s, max 120), `max_bytes` (1 MB, max 5 MB), `fail_on_status` (true). **Output:** `{status_code, host, url (no query/userinfo), content_type, headers (no set-cookie), body, json (parsed when JSON and not truncated, else null), truncated}`.

- **`http_get`** — `method` `GET` (default) or `HEAD`. `always_reversible`.
- **`http_request`** — `method` `POST`/`PUT`/`PATCH`/`DELETE` (required), `json` (templated) or `body` (text), not both. `always_irreversible`: trust gates route it to approval below AUTONOMOUS and the golden gym refuses workflows using it.

**Safety:** `check_url()` resolves the host and refuses any non-global address (loopback, RFC 1918, link-local incl. `169.254.169.254`, CGNAT, ULA, multicast, IPv4-mapped) unless the host is in `ZEBRA_HTTP_ALLOWED_PRIVATE_HOSTS`. Redirects are followed by hand (max 5) and every hop is re-checked; 303 (and 301/302 after a write) becomes a body-less GET. `credential: <name>` loads `ZEBRA_HTTP_CRED_<NAME>` JSON (`host` + `type` `bearer`/`basic`/`header`), refuses a URL on another host, and leaves the auth off any redirect hop to another host; errors name the credential, never the secret. Known gap: DNS rebinding between the check and httpx's own lookup.

**Tests:** `tests/http_client/` (not `tests/http/`: that would shadow the stdlib `http` package). Stub DNS by patching `zebra_tasks.http.guard._resolve`.

## Testing Task Actions

### Test Structure

```python
import pytest
from zebra.core.models import TaskInstance, TaskResult
from zebra.tasks.base import ExecutionContext
from zebra_tasks import MyAction

@pytest.fixture
def mock_context():
    """Create a mock ExecutionContext for testing."""
    # Setup mock context
    ...

async def test_my_action_success(mock_context):
    action = MyAction()
    task = TaskInstance(
        id="test-task",
        definition_id="test-def",
        process_id="test-process",
        properties={"input_key": "test value"},
    )
    
    result = await action.run(task, mock_context)
    
    assert result.success
    assert result.output["result"] == "expected"
```

### Mocking LLM Providers

```python
from unittest.mock import AsyncMock, MagicMock
from zebra_tasks.llm.base import LLMResponse

@pytest.fixture
def mock_provider():
    provider = MagicMock()
    provider.complete = AsyncMock(return_value=LLMResponse(
        content="Mocked response",
        model="test-model",
        usage={"input_tokens": 10, "output_tokens": 20},
    ))
    return provider
```

## Related Documentation

- **[README.md](README.md)** - Package overview and usage examples
- **[../zebra-py/AGENTS.md](../zebra-py/AGENTS.md)** - Core engine documentation

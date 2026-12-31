# AGENTS.md - zebra-agent-web (Web UI)

This file provides coding agent guidelines specific to the `zebra-agent-web` package - Web UI for Zebra Agent.

> **Note**: For project-wide guidelines (code style, testing patterns, important rules), see the [root AGENTS.md](../AGENTS.md).

## Package Overview

`zebra-agent-web` is a Django-based web application providing:
- **REST API**: For workflow and agent interactions
- **WebSocket Support**: Real-time updates via Django Channels
- **Web Interface**: Browser-based UI for the agent console

## Technology Stack

- **Django 5.0+**: Web framework
- **Django REST Framework**: REST API
- **Django Channels**: WebSocket support
- **Daphne**: ASGI server
- **Channels Redis**: WebSocket channel layer
- **Django ORM**: Database abstraction (PostgreSQL, Oracle, SQLite via Django)

## File Locations

| Directory | Purpose |
|-----------|---------|
| `zebra_agent_web/` | Django project root |
| `zebra_agent_web/settings.py` | Django settings |
| `zebra_agent_web/urls.py` | URL routing |
| `zebra_agent_web/asgi.py` | ASGI application |
| `zebra_agent_web/cli.py` | CLI entry points |
| `zebra_agent_web/api/` | API application |
| `zebra_agent_web/api/views.py` | REST API views |
| `zebra_agent_web/api/web_views.py` | Web page views |
| `zebra_agent_web/api/consumers.py` | WebSocket consumers |
| `zebra_agent_web/api/routing.py` | WebSocket routing |
| `zebra_agent_web/api/serializers.py` | DRF serializers |
| `zebra_agent_web/api/urls.py` | API URL routing |
| `zebra_agent_web/api/engine.py` | Engine integration |
| `zebra_agent_web/api/goals.py` | `queue_goal()` (daemon queue; `project_id=`, #361) and `goal_project(projects, user_id, project_id, previous_run_id)`: the project a submitted goal runs in, checked before anything starts; a continued or follow-up run stays in its project. `PROJECT_REFUSALS` / `project_refusal_status()`: 404 missing or foreign, 409 archived or a different project from the previous run |
| `zebra_agent_web/api/agent_engine.py` | Agent engine wrapper (creates BudgetManager + injection); `install_builtin_workflows()` copies new/upgraded built-ins and keeps old versions' stored definitions for processes pinned to them (#219) |
| `zebra_agent_web/api/daemon.py` | Shared daemon loop (`run_daemon_loop()`; with a builder spool each tick runs `BuilderWatcher`, `make_builder_watcher()`, #98); `queue_routine_goal()` / `resolve_routine_user()` queue scheduled routine goals as `run_as` or the owner (first active superuser, else earliest-created active user) (F155) |
| `fixtures/routines/*.yaml` | Built-in routines: `goal_queue_tick`, `dream_cycle`, `compact_memory`, `daily_news_reading` (F155) |
| `zebra_agent_web/api/dag_svg.py` | The layered-DAG inline SVG shared by both genealogy pages (#238, #247): `DagNode`, `DagEdge`, `dag_svg(nodes, edges, label, marker=)` (theme tokens, focusable node links, `<title>` per node, dashed edges); place nodes with `zebra_agent.genealogy.layer_dag` |
| `zebra_agent_web/api/public_genealogy_view.py` | Public genealogy (#247, off by default): `load_public_genealogy()` (the mirror read one public kind at a time + `PeerModel` names and best paths), `public_genealogy_context()`, `public_offer_context(sha)` (None → 404), `offers_svg()`, `trust_svg()`. Views `commons_views.commons_genealogy` / `commons_genealogy_offer`; templates `pages/commons_genealogy.html`, `pages/commons_genealogy_offer.html`, `partials/commons_genealogy_offer_card.html`. Never reads the library, journal, `SKILL` events or runs |
| `zebra_agent_web/api/genealogy_view.py` | Private genealogy page (#238): `genealogy_svg()` (an adapter onto `dag_svg`), `genealogy_context()` (version cards, diff lines, recorded reasons as `Thought`s, refused saves, per-sphere share status and sync forks, #236). Template `pages/workflow_genealogy.html` |
| `zebra_agent_web/api/commons_owner.py` | `resolve_commons_owner()` → `(owner_user_id, sphere, device_label)` (device for the lineage journal, #238): S1's `SystemStateModel.commons_owner_user_id` / `sphere` when present, else `resolve_routine_user(None)` and `local`. The library's `owner_resolver`, refreshed on `ensure_initialized()` and each daemon tick while unknown (#229) |
| `zebra_agent_web/api/identity.py` | Single-user identity; `goal_identity()` (async views) / `goal_identity_sync()` give the identity every goal entry point stamps with `__user_id__` (#151) |
| `zebra_agent_web/api/gym.py` | `/gym/` read model (#171): `golden_task_rows()` (latest + last 10 current-version scores per golden task), `gate_decisions()` (per gym run + workflow: decision and both means). Template `pages/golden_gym.html` |
| `zebra_agent_web/api/dream_history.py` | Load + flatten recent Dream Cycle processes and *Zebra Improvement Request* processes (#189) for the `/dreams/` page; `summarize_commons()` the Commons step's report (#235, shown as a "Commons" block) |
| `zebra_agent_web/api/run_trace.py` | Step trace (#184): build the parent/subflow tree from the engine step journal + live tasks, "where it is now", property snapshots (`properties_at`). Templates `pages/run_trace.html`, `partials/run_trace_tree.html` (live refresh), `partials/trace_process.html` (recursive), `partials/trace_properties.html` |
| `zebra_agent_web/api/bug_reports.py` | Bug reports (#186): validate the dialog's fields, parse the browser's `client_context`, add server context + linked process/task/run state, render the reviewer markdown, list reports for `/bugs/`. UI: `partials/bug_report_dialog.html` (in `base.html`), `static/js/bug-report.js` (buffers JS/HTMX errors from `<head>`). See `specs/bug-report-design.md` |
| `zebra_agent_web/api/thoughts.py` | Voice layer read model (#161): `thoughts_for_process(props)` (ordered recorded reasoning, voice line preferred) and `recent_thoughts()` (per-user feed for the dashboard). Rendered by `components/thought.html`, `partials/thought_trail.html`, `partials/on_my_mind.html` |
| `zebra_agent_web/api/commons_identity.py` / `commons_views.py` | Zebra Commons identity (#228): service over `zebra_agent.commons` + `SystemStateModel` Commons fields + `CommonsDeviceModel` (signed certs/revokes); `/commons/` page and owner-only POSTs (404 while `COMMONS_ENABLED` is off). Template `pages/commons.html`, `partials/commons_device_fields.html`; nav link via `api/context_processors.commons` |
| `zebra_agent_web/api/commons_export.py` | Commons S2b (#229): `export_workflow_file(name)` (device key + its cert chain) and `import_workflow_file(text, expected_zebra=, adopt=, name=)` (verifies against every held cert/revoke; adopts as `<name> (from <fingerprint>)`). `manage.py commons_export NAME [--out F]` / `commons_import F [--expect-zebra NPUB] [--adopt] [--name N]`; need `COMMONS_ENABLED` |
| `zebra_agent_web/api/commons_import.py` | Commons S3 (#230): `WebCommonsServices` (the `__commons__` engine extra: `stop_reason()` = Commons off / kill switch, `held_events()`; ORM via `sync_to_async(thread_sensitive=False)`), `start_judged_import(text, user_id=, expected_zebra=, wait=)`, `owner_only_refusal()` (owner-only tasks: 403 on the form and the task API), `resupervise_on_override()` (called by pause-all). `POST /commons/workflow-import/`, `/commons/workflows/<name>/clear-supervision/`, `commons_import F --judge` |
| `zebra_agent_web/api/commons_sync.py` | Skill sync over the private relay (#246): `build_sync_service(library)` (a `SyncService` with `RelayCommonsClient` only when `COMMONS_ENABLED`, `SYNC_RELAY` and an identity are set; injected as `__commons_sync__` by `agent_engine`), `sync_tick(engine, library)` (each daemon tick: DB certs, flush, refresh, publish identity, receive; never raises), `sync_status(stored_direction)` (the `/commons/` "Skill sync" row). Set-up guide on `/commons/`: `partials/commons_sync_guide.html`. Runbook: `specs/commons-sync-relay-runbook.md` |
| `zebra_agent_web/api/commons_publish.py` | Public Commons offers (#231, off by default): `build_commons_publisher(library)` (a `CommonsPublisher` over public `RelayCommonsClient`s only when `COMMONS_ENABLED`, `COMMONS_RELAYS` and an identity are set; injected as `__commons_publisher__` by `agent_engine`), `publish_tick(engine)` (each daemon tick: late receipts; never raises), `start_offer(name, user_id=)`; `manage.py commons_offer NAME`. Mirror: `zebra_agent_web/commons_mirror_store.py` `DjangoCommonsMirror` over `CommonsEventModel` (`zebra_commons_events`, append-only, `user_id` = owner). Runbook: `specs/commons-public-relay-runbook.md` |
| `zebra_agent_web/api/commons_exchange.py` | Offers in, attestations out (#232, off by default): `build_commons_exchange(publisher)` (only with a publisher; injected as `__commons_exchange__` by `agent_engine`), `exchange_tick(engine)` (from `publish_tick`: `poll()`; never raises), `start_offer_import(sha, user_id=)` (`begin_import` → *Commons Import* with `offer_event`, background), `offers_overview(zebra_pubkey, publishing_on=)` (DB only). Store: `zebra_agent_web/commons_offer_store.py` `DjangoOfferStore` over `WorkflowOfferModel` (`zebra_workflow_offers`, migration 0035, `user_id` = owner). Template `partials/commons_offers.html`; `POST /commons/offers/<sha>/import/` (owner only) |
| `zebra_agent_web/api/commons_trust.py` | Web of trust (#233, off by default): `get_web_of_trust()` (the exchange's `WebOfTrust`, or a local-only one while publishing is off), `owner_action(action, key, display_name=, note=)` (vouch / withdraw / distrust; npub or hex), `peers_overview(zebra_pubkey, publishing_on=)` (DB only). Store: `zebra_agent_web/commons_peer_store.py` `DjangoPeerTrustStore` over `PeerModel` (`zebra_commons_peers`) / `TrustEdgeModel` (`zebra_commons_trust_edges`, `pending` = owner change not yet published), migration 0036, `user_id` = owner; its peer writers are single-column `UPDATE`s so a recompute never undoes an owner action. Template `partials/commons_peers.html`; `POST /commons/peers/` (owner only). `offers_overview` adds each offer's import `score` (warning below 0.5) |
| `zebra_agent_web/api/onboarding_preflight.py` | Signup guide support (#277, #312): pure shape validators (tenancy OCID, region, secret shapes refused), `check_signup` / `signup_summary` used by the wizard's signup step, `ONBOARDING_GUIDE_VERSION`. Guide partial `onboarding/partials/signup_guide.html`; `/onboarding/signup/*` redirect to the wizard (`legacy_signup`). Links checked by `scripts/check_onboarding_links.py` |
| `zebra_agent_web/api/onboarding.py` / `onboarding_wizard_views.py` | Anonymous onboarding wizard (#276, off by default): signed resume token (`make_token` / `read_token`, only `__onboarding_nonce_sha256__` stored), `load_session` (one process by id), `rotate_nonce`, `forget_session`, `start_session` (`create_library_process(entry="onboarding")`, shipped built-in only, `user_id` NULL), `wizard_state` / `submit_step` (own process only, private keys refused), per-IP limits (`allow_request`, `allow_new_session`, `client_ip`), `live_session_count`, `spent_today`, `llm_guard` (the `__llm_guard__` extra), `expire_idle_sessions` (daemon tick). Views `/onboarding/` (+ `start/`, `step/`, `r/<token>/`, `new-link/`, `forget/`) and owner `/onboarding/manage/`, signed-in `/invite/` (share link from `PUBLIC_BASE_URL`, #330, `onboarding/invite.html`); templates `onboarding/wizard.html`, `onboarding/partials/step.html`, `onboarding/manage.html`. Never add a list query to a wizard view (stores fail open) |
| `zebra_agent_web/api/onboarding_access.py` / `onboarding_callback.py` | Onboarding access + callback (#278, design §6b): `stack()` (deploy link only for an https `ONBOARDING_STACK_ZIP_URL`), `policy_text(name)` (must equal the design's policy text; a test compares), `revoke_steps()`; callback token `issue_token` (1 h, only `__onboarding_cb_sha256__` stored), `find_session` (cache, then RUNNING scan), `normalize_instance_url` / `resolve_public` / `fetch_challenge` (SSRF guards: https/443, public IPs only, pinned IP + SNI, no redirects, 5 s, 4 KB), `handle_callback` / `manual_instance` (proof, then compare-and-set used flag, completes `await_instance`). Views `/onboarding/revoke/`, `token/`, `instance/`, `callback/` (CSRF-exempt JSON); template `onboarding/partials/panel.html` (`onboarding_panel` per task), `onboarding/revoke.html` |
| `zebra_agent_web/logging_filters.py` | `RedactSecretsFilter` on every log handler: masks `/onboarding/r/<token>`, the onboarding cookie, `*token=` / `*nonce=` values (#276) |
| `zebra_agent_web/api/manual_review.py` | Find / retry / fail tasks flagged `__requires_manual_review__` by recovery (#130) |
| `zebra_agent_web/scoping.py` | Which rows a user may see (#242): `viewer = resolve_viewer(viewer, system, "store.method")` then `visible_to(qs, viewer)` (or `visible_sql` for raw SQL, `may_see` for one row) in every Django store read. Own rows, plus rows with no user for the Zebra's owner. Nobody named = `ViewerRequiredError`. Outside a web request pass `viewer=` or, with a reason, `system=True`; `tests/unit/test_fail_closed_scoping.py` scans for callers that do neither and `test_user_isolation.py` opens every GET route as another user |
| `zebra_agent_web/api/ownership.py` | Who may see and act on a task, process or run (#370). `viewer = await viewer_for(request.user, store)`, then `viewer.process(id)` / `task(id)` / `run(metrics, id)` / `run_root(run_id)` (None = missing or not theirs: answer both with the same 404), `viewer.own(processes)` for lists. A process belongs to its root process's user; no user = the Zebra's owner (`commons_identity.is_owner`); `owner_only` tasks are open to the owner on anyone's goal. Every view or API route taking a task, process or run id must use it, never `store.load_task` / `load_process` directly; a new route must be added to `tests/unit/test_process_ownership.py`, which reads the URL config |
| `zebra_agent_web/api/inbox.py` | Tasks inbox read model (#217): `inbox_items(store, viewer)`: what waits on that viewer (#370), READY human tasks on unfinished processes plus review-flagged tasks, oldest first, with goal / run / workflow from the root process. Feeds `/tasks/` (`pages/tasks_inbox.html`), the nav badge and the dashboard Needs-you strip |
| `zebra_agent_web/api/bulk_tasks.py` / `bulk_task_views.py` / `question.py` | Answer or clear several inbox tasks at once (#372): `question_for()` gives each inbox item a `Question` whose `key` is equal when one answer means the same for both (editable fields, prefilled values, routes); `start_answers()` runs in the background, 3 goals at a time, with `inbox.answering` hiding tasks meanwhile; `clear()` fails the run (`manual_review.fail_run`, top-level process first so a waiting parent is not resumed). Both take `inbox_items` dicts, never raw ids, so they reach only what waits on the viewer; clearing skips another user's goal (#370). Template `pages/tasks_bulk_answer.html` |
| `zebra_agent_web/api/task_schema.py` | `task_schema(task_def, props)`: the resolved JSON Schema a human task renders and validates against; `prior_outputs()`: what earlier tasks produced |
| `zebra_agent_web/api/management/commands/run_workflow.py` | `manage.py run_workflow <name> --input-file -` runs a named workflow directly (default tier medium); `--status <process_id>` reports on it; JSON out, exit 1 on failure. Used by `scripts/zebra-outcome-review.sh` (#190) |
| `zebra_agent_web/api/management/commands/smoke_session.py` | `manage.py smoke_session [--username smoke] [--minutes 15]` prints a short-lived session key; the post-deploy `smoke` job exports it as `ZEBRA_SMOKE_SESSION` so logged-in pages (dashboard, `/tasks/`, budget) are smoke-tested (#218) |
| `zebra_agent_web/api/management/commands/replay_process.py` | `manage.py replay_process <process_id> [--live STEP]... [--definition FILE] [--continue-live]` replays a finished process from its recording (#170); JSON out, exit 1 if it cannot start |
| `zebra_agent_web/storage.py` | DjangoStore (StateStore for workflow state) |
| `zebra_agent_web/locking.py` | `first_for_update(queryset)`: lock and return one row without `LIMIT`. Never write `select_for_update().first()` (or a slice): Oracle refuses `FOR UPDATE` with `FETCH FIRST` and SQLite hides it (`tests/unit/test_locking.py` scans for it, #232) |
| `zebra_agent_web/memory_store.py` | DjangoMemoryStore (MemoryStore for agent memory); `search_*` use Oracle vector search (#169); postmortems (`PostmortemModel`, #175) |
| `zebra_agent_web/api/project_views.py` | The project pages (#361), routes `project_*` under `/projects/`; every route is 404 for another user (route inventory in `tests/unit/test_project_pages.py`); goals post to `run_goal_execute` / `run_goal_queue` |
| `zebra_agent_web/project_store.py` | DjangoProjectStore (ProjectStore, #361) over `ProjectModel` / `ProjectDocumentModel` / `ProjectGoalModel` (`zebra_projects`, `zebra_project_documents`, `zebra_project_goals`, migration 0040); writes lock the project row; `agent_engine.get_projects()`. `tests/unit/test_project_store.py` runs one contract against this and `InMemoryProjectStore` |
| `zebra_agent_web/project_deletion.py` | Permanent deletion of a project and its traces, behind `DjangoProjectStore.delete_project` (#361): finds processes (goals, `__project_id__`, children, replays, postmortems), refuses while any is busy. `DjangoStore.save_process` saves a project's process under the project row lock and never creates one for a missing project. A new table holding goal text must be added here (`tests/unit/test_project_deletion.py` searches every model) |
| `zebra_agent_web/embeddings.py` | In-database embeddings (#169): `embedding VECTOR` columns, ONNX model load from Object Storage (resource principal), triggers, backfill, `vector_search_ready()`, `nearest_ids()`. Run `manage.py load_embedding_model [--strict]` (entrypoint runs it after `migrate`). See `specs/memory-vector-embeddings-design.md` |
| `zebra_agent_web/metrics_store.py` | DjangoMetricsStore (MetricsStore for metrics); gym scores (`GymScoreModel`, table `zebra_gym_scores`, #171) |
| `zebra_agent_web/api/models.py` | Django models for workflow data |
| `zebra_agent_web/diagram.py` | Workflow SVG diagram generator |
| `templates/` | Django templates |
| `templates/pages/` | Full page templates |
| `templates/partials/` | Partial templates (HTMX) |
| `templates/pages/run_pending.html` | Queued/running/completed/failed process detail (no metrics record) |
| `templates/components/` | Reusable components |
| `static/` | Static assets (CSS, JS) |
| `static/css/src/app.css` | Tailwind v4 source: `@source` paths, design tokens (`@theme`), fonts, v3-compat base layer. Compiled to `static/css/app.css` (not committed) by `uv run python scripts/build_css.py [--watch]` (#159) |
| `static/vendor/` | Pinned HTMX and Alpine builds; versions and licences in its README |
| `static/fonts/` | Self-hosted Geist / Geist Mono (OFL) |
| `zebra_agent_web/icons/phosphor/` | Vendored Phosphor regular icons for `{% icon "name" class="..." %}` (`api/templatetags/icon_tags.py`) |
| `templates/layouts/bare.html` | No-nav layout for signed-out pages (sign-in, passkey setup, first-run setup); blocks `title`, `content`, `extra_js` (#160) |
| `templates/partials/head_assets.html` | `<head>` assets shared by `base.html` and the bare layout |
| `templates/partials/version_info.html` | Version hash + recent-commits panel (sidebar footer / bare footer) |
| `templates/components/state_dot.html`, `certainty.html` | State dot (`running`/`ok`/`fail`/`needs`) and certainty stripe (`confidence` 0 to 1) |
| `zebra_agent_web/api/templatetags/format_tags.py` | `{{ amount\|usd }}`: `$1,234.50`, `<$0.01` below a cent |
| `static/js/workflow-diagram.js` | Shared workflow diagram JavaScript |
| `manage.py` | Django management script |

## Module-Specific Commands

```bash
# Run development server (localhost only)
zebra-web-agent-dev

# Run development server (public access)
zebra-web-agent-dev-public

# Run production server (localhost only)
zebra-web-agent

# Run production server (public access)
zebra-web-agent-public

# Or using manage.py directly
uv run python manage.py runserver
uv run python manage.py migrate
uv run python manage.py collectstatic

# Run tests
uv run pytest zebra-agent-web/ -v
```

## Common Tasks

### Add a New API Endpoint

1. Define serializer in `api/serializers.py` (if needed)
2. Create view in `api/views.py`
3. Add URL route in `api/urls.py`

**Example:**

```python
# api/serializers.py
from rest_framework import serializers

class WorkflowStatusSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    state = serializers.CharField()
    progress = serializers.FloatField()

# api/views.py
from rest_framework.views import APIView
from rest_framework.response import Response

class WorkflowStatusView(APIView):
    def get(self, request, workflow_id):
        # Get workflow status from engine
        status = self.get_workflow_status(workflow_id)
        serializer = WorkflowStatusSerializer(status)
        return Response(serializer.data)

# api/urls.py
urlpatterns = [
    path("workflows/<str:workflow_id>/status/", WorkflowStatusView.as_view()),
]
```

### Add a New WebSocket Consumer

1. Create consumer in `api/consumers.py`
2. Add routing in `api/routing.py`

**Example:**

```python
# api/consumers.py
from channels.generic.websocket import AsyncJsonWebsocketConsumer

class WorkflowProgressConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        self.workflow_id = self.scope["url_route"]["kwargs"]["workflow_id"]
        self.group_name = f"workflow_{self.workflow_id}"
        
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def workflow_update(self, event):
        await self.send_json(event["data"])

# api/routing.py
websocket_urlpatterns = [
    re_path(r"ws/workflow/(?P<workflow_id>\w+)/$", WorkflowProgressConsumer.as_asgi()),
]
```

### Add a New Web Page

1. Create template in `templates/pages/`
2. Add view in `api/web_views.py`
3. Add URL route in `urls.py`

**Example:**

```python
# api/web_views.py
from django.shortcuts import render

def workflow_list(request):
    workflows = get_workflows()  # From engine
    return render(request, "pages/workflow_list.html", {"workflows": workflows})

# urls.py
urlpatterns = [
    path("workflows/", web_views.workflow_list, name="workflow_list"),
]
```

### Add HTMX Partial

For dynamic updates without full page reload:

```html
<!-- templates/partials/workflow_status.html -->
<div id="workflow-status" hx-swap-oob="true">
    <span class="status-{{ workflow.state }}">{{ workflow.state }}</span>
    <span>{{ workflow.progress }}%</span>
</div>
```

```python
# api/web_views.py
def workflow_status_partial(request, workflow_id):
    workflow = get_workflow(workflow_id)
    return render(request, "partials/workflow_status.html", {"workflow": workflow})
```

### Add Reusable Template Partial

For shared components used across multiple pages:

1. Create template in `templates/partials/`
2. Use `{% include %}` with parameters

**Example - Workflow Diagram Component:**

```html
<!-- templates/partials/workflow_diagram.html -->
{% comment %}
Parameters passed via include:
  - run_id: The run ID to fetch diagram for
  - workflow_name: Workflow name to display
  - auto_refresh: "true" or "false" (string, not boolean)
  - show_header: "true" or "false" (string, not boolean)
{% endcomment %}

<div class="workflow-diagram-component" 
     data-run-id="{{ run_id }}"
     data-auto-refresh="{{ auto_refresh|default:'false' }}">
    <!-- diagram content -->
</div>
```

**Usage:**

```html
<!-- In another template -->
{% include "partials/workflow_diagram.html" with run_id=run.id auto_refresh="true" show_header="false" %}
```

**Important Template Rules:**

1. **Use `{% comment %}` for documentation** - HTML comments (`<!-- -->`) do NOT prevent Django template tags from being parsed
2. **Pass booleans as strings** - Use `show_header="false"` not `show_header=False` to avoid template resolution issues
3. **Check for string values** - Use `{% if show_header != "false" %}` instead of `{% if show_header %}`

## Django Settings

Key settings in `settings.py`:

| Setting | Purpose |
|---------|---------|
| `CHANNEL_LAYERS` | Redis configuration for WebSockets |
| `DATABASES` | Database connection (via Django ORM), built by `db_config.database_config()`: `ZEBRA_DB_ENGINE` = `oracle` / `postgresql` / `sqlite` (unset: Oracle if `ORACLE_DSN`, else SQLite; unknown fails start-up). Postgres uses `PGHOST`/`PGPORT`/`PGDATABASE`/`PGUSER`/`PGPASSWORD`. Unit suite on Postgres: `ZEBRA_TEST_DB_ENGINE=postgresql` (#305). `migrate` connects as `ZEBRA_PG_MIGRATE_USER` when set; `ZEBRA_TEST_DB_EXISTING=1` runs the suite in an already-migrated database as a DML-only role (#336) |
| `CORS_ALLOWED_ORIGINS` | CORS configuration |
| `REST_FRAMEWORK` | DRF settings |
| `ZEBRA_AGENT_SETTINGS.DAEMON_AUTO_START` | Auto-start budget daemon in ASGI server (default: true) |
| `ZEBRA_AGENT_SETTINGS.DAILY_BUDGET_USD` | Daily LLM spend limit (default: 50.00) |
| `ZEBRA_AGENT_SETTINGS.DAEMON_POLL_INTERVAL` | Seconds between daemon queue polls (default: 30) |
| `ZEBRA_AGENT_SETTINGS.BUDGET_RESET_HOUR` | Hour (UTC) when daily budget resets (default: 0) |
| `ZEBRA_AGENT_SETTINGS.GOAL_COST_WARNING_USD` | Per-goal soft warning threshold (default: 5.00) |
| `ZEBRA_AGENT_SETTINGS.GOAL_TIMEOUT_SECONDS` | Max seconds a goal's auto tasks may run before the daemon / `AgentLoop` fails it; the kill switch also cancels mid-run (default: 900, #142) |
| `ZEBRA_AGENT_SETTINGS.RECOVERY_MAX_INTERRUPTED_ATTEMPTS` | Daemon-startup recovery fails a process once one of its tasks has been interrupted this many times, instead of flagging it for manual review again (default: 3, #130) |
| `ZEBRA_AGENT_SETTINGS.MEMORY_VECTOR_SEARCH` / `MEMORY_VECTOR_MAX_DISTANCE` | Oracle vector memory search on/off (default on) and cosine cut-off (default 0.8) (#169) |
| `ZEBRA_AGENT_SETTINGS.EMBEDDING_MODEL_NAME` / `_URI` / `_CREDENTIAL` | In-database model name (`ZEBRA_EMBED_V1`), its `zebra-models` Object Storage URI, and the DBMS_CLOUD credential (`OCI$RESOURCE_PRINCIPAL`) (#169) |
| `ZEBRA_AGENT_SETTINGS.COMMONS_ENABLED` / `COMMONS_KEY_DIR` | Commons master switch (default off) and the secret-key directory (`~/.zebra-agent/commons-keys`) (#228) |
| `ZEBRA_AGENT_SETTINGS.COMMONS_RELAYS` / `COMMONS_RECEIPT_PUBKEY` | Public Commons relays (canonical first, then mirrors; empty = no publishing) and the canonical relay's receipt operator key (#231) |
| `ZEBRA_AGENT_SETTINGS.SYNC_RELAY` / `SYNC_RECEIPT_PUBKEY` | Private sync relay URL (empty = skill sync off) and the receipt operator key (#246) |
| `ZEBRA_AGENT_SETTINGS.VALUES_TAG_PROMOTION_THRESHOLD` | Usage count at which a candidate values tag is suggested for promotion (default: 3) |

## Async Views and DRF

### DRF API Views with Async

Django REST Framework's `@api_view` decorator has issues with async views. If you need to call async functions from an API view, use a sync view with `async_to_sync`:

```python
from asgiref.sync import async_to_sync
from rest_framework.decorators import api_view
from rest_framework.response import Response

def _get_data_impl(run_id):
    """Sync helper that uses async_to_sync internally."""
    async def _get_data():
        await agent_engine.ensure_initialized()
        metrics = agent_engine.get_metrics()
        return await metrics.get_run(run_id)
    
    return async_to_sync(_get_data)()

@api_view(["GET"])
def my_api_view(request, run_id):
    """Sync view that calls async functions via async_to_sync."""
    data = _get_data_impl(run_id)
    if data is None:
        return Response({"error": "Not found"}, status=404)
    return Response({"data": data})
```

**Do NOT use `async def` with `@api_view`** - it will return a coroutine instead of a Response.

### Web Views (Non-DRF)

Regular Django web views can be async:

```python
async def my_web_view(request):
    await agent_engine.ensure_initialized()
    data = await get_async_data()
    return render(request, "pages/my_page.html", {"data": data})
```

### ORM Calls in Stores and Task Code

Wrap ORM calls reached from goal execution (stores, task actions) with
`@sync_to_async(thread_sensitive=False)`, never bare `@sync_to_async`. Goals keep
running after the request that started them returns; a thread-sensitive call is
routed to that request's finished `CurrentThreadExecutor` and fails with
"CurrentThreadExecutor already quit or is broken" (#123).
`tests/unit/test_store_thread_sensitivity.py` guards the `*_store.py` modules.

## Querying the Database Directly

You can query the Oracle database directly from a script for debugging and investigation. Use the environment variables from `.env` and Django's ORM via a standalone script:

```bash
cd /home/opc/projects/zebra/zebra-agent-web && \
  ORACLE_USERNAME=ZEBRA \
  ORACLE_PASSWORD=<from .env> \
  ORACLE_DSN='<from .env>' \
  DJANGO_SETTINGS_MODULE=zebra_agent_web.settings \
  uv run python -c "
import django
django.setup()
from zebra_agent_web.api.models import (
    ProcessInstanceModel,
    TaskInstanceModel,
    FlowOfExecutionModel,
    WorkflowRunModel,
    TaskExecutionModel,
)
import json

# Example: find all READY tasks
for t in TaskInstanceModel.objects.filter(state='READY').order_by('-updated_at')[:10]:
    print(t.id, t.task_definition_id, t.process_id, t.state)
"
```

**Key model names** (all in `zebra_agent_web/api/models.py`):

| Model | Table purpose | Useful fields |
|-------|--------------|---------------|
| `ProcessInstanceModel` | Workflow process instances | `id`, `definition_id`, `state`, `properties` (JSON string), `updated_at` |
| `TaskInstanceModel` | Task instances within a process | `id`, `task_definition_id`, `process_id`, `state`, `result` (JSON), `error`, `updated_at` |
| `FlowOfExecutionModel` | Flow-of-execution tokens | `id`, `process_id` |
| `WorkflowRunModel` | Agent-level run records (metrics) | `id`, `goal`, `workflow_name`, `success`, `started_at`, `completed_at`, `output`, `error` |
| `TaskExecutionModel` | Per-task execution records within a run | `id`, `run` (FK), `task_definition_id`, `task_name`, `state`, `output`, `error` |

**Notes:**
- `properties` and `result` fields are JSON strings — use `json.loads()` to parse them
- Process states: `running`, `complete`, `failed`
- Task states: `READY`, `running`, `failed` (note READY is uppercase in the DB)
- The `.env` file is at the project root (`/home/opc/projects/zebra/.env`) — read it to get credentials

## Debugging

Prefer the Python debugger (`pdb`) over adding debug logging statements. Insert a breakpoint directly in the code under investigation:

```python
import pdb; pdb.set_trace()
```

Or use the built-in shorthand (Python 3.7+):

```python
breakpoint()
```

Then run the server or test in the foreground so the debugger attaches to your terminal. Remove the breakpoint once done — don't leave debug statements in committed code.

## Testing

### Test Environment Setup

Integration tests require a real Oracle database connection. Environment variables are automatically loaded from `.env` via `pytest-dotenv` (configured in root `pyproject.toml`):

```toml
[tool.pytest.ini_options]
env_files = [".env"]
```

**Required `.env` variables:**
- `ORACLE_DSN` - Oracle connection string (using TLS/TCPS protocol)
- `ORACLE_USERNAME` - Database username
- `ORACLE_PASSWORD` - Database password
- `OPENROUTER_API_KEY` - For LLM integration tests

### Test Structure

```python
import pytest
from django.test import TestCase
from rest_framework.test import APIClient

@pytest.mark.django_db
class TestWorkflowAPI:
    def test_get_workflow_status(self, api_client):
        response = api_client.get("/api/workflows/test-id/status/")
        assert response.status_code == 200
        assert "state" in response.json()

@pytest.fixture
def api_client():
    return APIClient()
```

### Running Tests

```bash
# Run all tests (excludes Oracle integration tests by default)
uv run pytest zebra-agent-web/ -v

# Run specific test file
uv run pytest zebra-agent-web/tests/test_diagram.py -v

# Run Oracle integration tests (requires real database)
uv run pytest zebra-agent-web/tests/test_agent_loop_integration.py -v

# Run with Django settings
DJANGO_SETTINGS_MODULE=zebra_agent_web.settings uv run pytest -v
```

Unit settings (`test_settings.py`) strip `LoginRequiredMiddleware` (it also mutates the imported `settings.MIDDLEWARE` list). To prove a page is behind login, set `settings.MIDDLEWARE` to the list read from `settings.py` source, as `_prod_middleware()` in `tests/unit/test_workflow_genealogy.py` does (#274).

`tests/browser/` holds opt-in Playwright tests (#213). They skip unless Playwright and their
`ZEBRA_BROWSER_*` env vars are set, so CI skips them. Run them in the Playwright container against
a local server (never port 8000). Login is passkey-only, so pass a `sessionid` made in
`manage.py shell`. See the module docstring for the command.

#### Django Migrations and Ruff

`python manage.py makemigrations` produces long lines that fail ruff's E501 check. Always run `uv run ruff check --fix . && uv run ruff format .` immediately after generating a migration, before committing. Treat it as one atomic step:

```bash
uv run python manage.py makemigrations
uv run ruff check --fix .
uv run ruff format .
git add zebra_agent_web/api/migrations/
```

#### Async E2E Tests — SQLite Lock Warning

E2E tests that use `AsyncClient` + SQLite are prone to `database table is locked` failures because `AsyncClient` runs requests in an async event loop while `sync_to_async` opens separate SQLite connections. Two rules:

1. **Always use `transaction=True`** on async django_db tests that rely on fixture-created records (e.g., `test_user`):
   ```python
   @pytest.mark.django_db(transaction=True)
   @pytest.mark.asyncio
   async def test_something(authenticated_async_client):
       ...
   ```
   Without `transaction=True`, the async request handler may not see uncommitted fixture data and return `403 Forbidden`.

2. **In CI, use Oracle for e2e tests**. The `e2e` job provisions a **per-pipeline ephemeral Oracle schema** (`scripts/e2e_oracle_schema.py`): a throwaway `E2E_<branch>_<pipeline-id>` user created via the least-privilege `E2E_PROVISIONER` account (creds in the `E2E_PROVISIONER_*` GitLab CI variables), migrated, tested, then dropped in `after_script`. Real prod parity, isolated per run, no shared-schema collisions. Falls back to SQLite only when `E2E_PROVISIONER_*` is unset.

### Integration Tests

The `test_agent_loop_integration.py` tests run the complete agent workflow against a real Oracle database and make actual LLM API calls. These tests:

- Verify end-to-end workflow from goal to completion
- Test real metrics persistence in Oracle
- Test real memory storage in Oracle
- Make actual OpenRouter API calls

**Note:** These tests do NOT clean up after themselves - records persist in Oracle for inspection.

## Key Components

### Engine Initialization (`api/engine.py`)

The engine uses `IoCActionRegistry` from `zebra-agent` for automatic task action
discovery via entry points, replacing the previous ~40 lines of manual
`register_action()` calls:

```python
from zebra_agent.ioc import ZebraContainer, IoCActionRegistry

container = ZebraContainer()
# Register services into container as needed...

registry = IoCActionRegistry(container)
registry.discover_and_register()  # auto-discovers all zebra-tasks entry points

engine = WorkflowEngine(store, registry)
```

This means adding new task actions to `zebra-tasks` (with entry points in its
`pyproject.toml`) automatically makes them available in the web UI without any
code changes in `zebra-agent-web`.

### Budget Daemon (`api/daemon.py` + `asgi.py`)

The daemon auto-starts as a background `asyncio.create_task()` inside the ASGI server on first HTTP/WebSocket request via `DaemonStarterMiddleware` in `asgi.py`. It can also run standalone via `python manage.py run_daemon`.

**Loop:** `reconcile tracked goals → pick_next() → budget_check → start_process (background) → wait until done or parked on a human task → log cost → repeat`. Goals waiting on a human are handed off and reconciled on later ticks (`GoalTracker`, #141).

- `DaemonStarterMiddleware`: ASGI middleware that wraps the Daphne application; on first request, spawns the daemon task. Controlled by `DAEMON_AUTO_START` setting.
- `run_daemon_loop()`: Shared reusable daemon loop in `api/daemon.py`, used by both the middleware and the management command.
- Daphne does **not** support ASGI lifespan protocol, hence the first-request middleware approach.

### Orphaned Process Visibility

When a daemon-executed goal fails before `assess_and_record` runs, no `WorkflowRunModel` is created. The activity view (`web_views.py`) handles this by:

1. Querying the process store for COMPLETE/FAILED processes with a `run_id` property
2. Filtering out those that already have a `WorkflowRunModel`
3. Rendering them in the activity list with `success=False` and task history from `__task_output_*` process properties

The `run_detail` view also has a `_run_detail_pending_fallback()` that searches all 4 process states (CREATED, RUNNING, COMPLETE, FAILED) to render process info from properties instead of returning 404.

### Workflow Diagram (`diagram.py`)

Generates SVG workflow visualizations showing:
- Task nodes with state coloring (pending, running, complete, failed)
- Execution order badges
- Parallel/serial flow edges
- Clickable tasks that scroll to detail panels

**Usage:**

```python
from zebra_agent_web.diagram import generate_workflow_svg

svg = generate_workflow_svg(workflow_definition, task_executions)
```

### Workflow Diagram JavaScript (`static/js/workflow-diagram.js`)

Shared client-side component for live diagram updates:

```javascript
// Initialize all diagrams on page
WorkflowDiagram.initAll();

// Or create manually
const diagram = new WorkflowDiagram(element);
diagram.start();  // Begin auto-refresh
diagram.stop();   // Stop auto-refresh
diagram.refresh(); // Manual refresh
```

### Human Task Forms (`zebra.forms` + Template Tags)

The web UI renders human task forms from JSON Schema definitions stored in `task_def.properties.schema`. It may also be a `"{{reference}}"` to a schema generated at runtime, resolved by `api/task_schema.py` `task_schema()` via `zebra.forms.resolve_task_schema()` (#179). The form system has two layers:

**Server-side form model** (`zebra.forms` in `zebra-py`):
- `schema_to_form(schema)` converts JSON Schema to `FormSchema` (list of `FormField` dataclasses)
- `validate_form_data(schema, data)` validates against JSON Schema constraints (required, minLength, enum, etc.)
- `coerce_form_data(schema, raw_data)` converts HTML form strings to proper Python types

**Django template tag** (`zebra_agent_web/api/templatetags/form_tags.py`):
- `{% load form_tags %}` then `{% render_schema_form form field_errors submitted_values %}` renders the form as Tailwind-styled HTML
- Supports: text, textarea, number, select, checkbox, multiselect, email, url, date inputs
- Shows per-field validation errors, required markers, descriptions, placeholders
- `readOnly` string fields and prior task outputs render markdown server-side via the `|markdown` filter (`markdown_tags.py`), styled by the shared `.md-body` class in `static/css/src/app.css`; read-only panels grow with their content (no inner vertical scroll)
- Schema `default`s resolve `{{key}}`, `{{task_id.output}}` and `{{key.field.subfield}}` (keys of a dict property, any depth, #98) via `zebra.forms.resolve_schema_templates`; a task with `show_prior_outputs: false` hides earlier tasks' outputs (#215)

**Templates:**
- `partials/human_task_form.html` - HTMX form partial (renders form, route buttons, Submit)
- `partials/human_task_complete.html` - Success partial after submission (HTMX swap)
- `pages/human_task.html` - Full page wrapper with breadcrumb
- `pages/tasks_inbox.html` - The `/tasks/` inbox: every task waiting on a human, with Open / Retry / Fail (#217)

### Human Task Completion API

The `POST /api/tasks/<task_id>/complete/` endpoint allows external callers to complete human (manual) tasks. This supports the convention-based `auto: false` pattern where `properties.schema` contains JSON Schema for form rendering.

**Request:**

```json
POST /api/tasks/<task_id>/complete/
{
    "result": {"field1": "value1", "field2": "value2"},
    "next_route": "yes"
}
```

- `result` - Dict of form field values (default: `{}`)
- `next_route` (optional) - Route name for conditional routing after completion

**Response:**

```json
{
    "completed": true,
    "task_id": "<task_id>",
    "result": {"field1": "value1", "field2": "value2"},
    "new_tasks": [{"id": "...", "task_definition_id": "...", "state": "..."}]
}
```

**Workflow:** External callers first use `GET /api/processes/<id>/pending-tasks/` to find pending human tasks (enriched with task definition and form schema), render UI accordingly, then POST to this endpoint with the user's response.

### URL Routes

| URL | View | Purpose |
|-----|------|---------|
| `/` | `dashboard` | Main dashboard (Needs-you strip: first 5 inbox items; running activities panel, budget status card) |
| `/run/` | `run_goal_form` | Goal input form (includes priority/deadline/queue options) |
| `/run/execute/` | `run_goal_execute` | Start goal execution; optional `project_id` (#361) |
| `/run/queue/` | `run_goal_queue` | Queue goal for deferred daemon execution; optional `project_id` (#361) |
| `/projects/`, `/projects/<id>/…` | `project_views.project_*` | Projects: list, create, edit, archive, delete, notes, goals (#361; no nav entry until #366) |
| `/runs/` | `recent_runs` | Legacy: redirects to `/activity/?show_completed=true` |
| `/runs/in-progress/` | `in_progress_runs` | Legacy: redirects to `/activity/` |
| `/runs/<id>/` | `run_detail` | Run details with diagram (includes cost column) |
| `/runs/<id>/context/` | `run_context_partial` | HTMX preview of one of your completed runs for "Extend a previous run" (F116) |
| `/runs/<id>/continue/` | `run_continue` | Continue a finished run with a progress comment; `mode=now\|queue` (POST, HTMX, F134) |
| `/api/runs/<id>/continue/` | `run_continue` | Queue a continuation `{comment, model?, priority?}`; 202 (API, POST, F134) |
| `/workflows/` | `workflow_library` | Workflow library (active + retired workflows with Restore) |
| `/workflows/<name>/genealogy/` | `workflow_genealogy` | Private genealogy: lineage DAG, versions with writer, reason, diff, leak guard; never published (#238) |
| `/workflows/<name>/retire/` | `workflow_retire` | Retire a workflow, optional `reason` (POST, HTMX, #148) |
| `/workflows/<name>/restore/` | `workflow_restore` | Restore a retired workflow; 409 if the name is active (POST, HTMX, #148) |
| `/knowledge/` | `knowledge_list` | Personal knowledge (source badge, confidence; soft-deleted hidden) |
| `/knowledge/<id>/confirm/` | `knowledge_confirm` | Confirm an entry: confidence 1.0, source human (POST, F152) |
| `/tasks/` | `pending_tasks` | Tasks inbox: everything waiting on a human, oldest first (#217) |
| `/nav/needs-you/` | `nav_needs_you` | HTMX nav badge: number of inbox items; empty on error (#160, #217) |
| `/tasks/bulk/answer/` | `bulk_answer` | One form for several tasks asking the same question, `bulk_task_ids`; 409 for a mixed selection (GET, POST, #372) |
| `/tasks/bulk/clear/` | `bulk_clear` | Stop the goals of the selected tasks (POST, HTMX, #372) |
| `/tasks/<id>/` | `human_task_form` | Human task form page |
| `/tasks/<id>/submit/` | `human_task_submit` | Submit human task form (POST) |
| `/api/processes/<id>/pending-tasks/` | `process_pending_tasks` | Get pending human tasks with schema (API) |
| `/api/runs/<id>/diagram/` | `run_diagram` | Get workflow diagram SVG (API) |
| `/api/tasks/<id>/complete/` | `task_complete` | Complete a human/manual task (API) |
| `/tasks/<id>/retry/` | `review_task_retry` | Retry a task flagged for manual review by recovery (POST, HTMX, #130) |
| `/tasks/<id>/fail/` | `review_task_fail` | Fail the run owning a flagged task (POST, HTMX) |
| `/api/review-tasks/` | `review_tasks_list` | Tasks flagged for manual review, `?run_id=` filter (API) |
| `/api/tasks/<id>/retry/` | `task_retry` | Retry a flagged task; 202, re-runs in background (API, POST) |
| `/api/tasks/<id>/fail/` | `task_fail` | Fail a flagged task's process + ancestors, optional `reason` (API, POST) |
| `/api/budget/` | `budget_status` | Get budget status JSON (API) |
| `/profile/taxonomy/` | `values_taxonomy_page` | Values-tag curation: review candidates, promote/reject/demote/merge (#106) |
| `/profile/taxonomy/action/` | `values_taxonomy_action` | Apply one curation action (POST) |
| `/processes/<id>/trace/` | `process_trace` | Step trace of the run containing the process, across subflows; HTMX request returns just the tree (#184) |
| `/runs/<id>/trace/` | `run_trace_redirect` | Redirect to the trace of the run's root process |
| `/processes/<id>/trace/<event_id>/properties/` | `process_trace_properties` | HTMX: process properties after one journalled step |
| `/processes/<id>/replay/` | `process_replay` | Replay a finished process from its recording (`live`, `continue_live` form fields); redirects to the replay's trace (POST, #170) |
| `/journal/` | `postmortem_journal` | Postmortem journal: lessons from failed / timed-out / badly rated runs, newest first, voice line + run link (#175) |
| `/gym/` | `golden_gym` | Golden gym: golden tasks with latest / recent scores, recent gate decisions on Dream Cycle modifications (#171) (`api/gym.py`) |
| `/dreams/` | `dream_cycles` | Recent Dream Cycle runs (all for the Zebra's owner; others see their own, #370): health, changes, retirements, summary, Commons (offers proposed, imports started, skipped, budget; #235); Zebra improvement requests with Review links (#189) and filed GitLab issue or filing error (#194) (`api/dream_history.py`) |
| `/bugs/` | `bug_reports_page` | Recent bug reports (all for the Zebra's owner, who reviews them; others see their own, #370): severity, review state / verdict, Review link, expandable report (#186) |
| `/bugs/report/` | `bug_report_submit` | Record a report from the dialog: starts a *Bug Report* process (POST, HTMX, #186) |
| `/commons/` | `commons_page` | Commons identity: Zebra npub, owner, this device, skill sync status, set-up guide (#246), Public Commons offers seen (with import score, #233) + my offers with attestations and owner-only `offers/<sha>/import/` (#232), Zebras I know with local trust and best path + owner-only `peers/` vouch / withdraw / distrust (#233), devices; owner-only `start/`, `pair/`, `import/`, `devices/<pubkey>/revoke/`, `backup/` (no-store), `restore/` (POST, #228) |
| `/commons/genealogy/` | `commons_genealogy` | Public genealogy: offers linked by parent across Zebras, publishers, adoptions, attestations, who trusts whom, my trust paths; public mirror events only; "Commons is off" state (#247) |
| `/commons/genealogy/<sha>/` | `commons_genealogy_offer` | One public offer's family; 404 while off or unless an offer in the mirror (#247) |
| `/trust/` | `trust_page` | Trust management page (levels, suggestions, history) |
| `/trust/<domain>/set/` | `trust_set_level_form` | Set domain trust level (POST, human-only) |
| `/trust/suggestions/<id>/resolve/` | `trust_suggestion_resolve_form` | Approve/reject suggestion (POST) |
| `/api/trust/` | `trust_levels` | Trust levels per domain (API) |
| `/trust/pause-all/` | `trust_pause_all_form` | Emergency override: revert all to SUPERVISED (POST) |
| `/api/trust/pause-all/` | `trust_pause_all` | Emergency override (API, POST) |
| `/trust/freeing/<action>/` | `trust_freeing_action_form` | Freeing initiate/confirm/cancel (POST) |
| `/api/trust/freeing/` | `trust_freeing_status` | Freeing lifecycle status (API) |
| `/api/trust/freeing/initiate/` | `trust_freeing_initiate` | Begin freeing (API, POST) |
| `/api/trust/freeing/confirm/` | `trust_freeing_confirm` | Finalise freeing (API, POST) |
| `/api/trust/freeing/cancel/` | `trust_freeing_cancel` | Cancel pending freeing (API, POST) |
| `/api/trust/<domain>/` | `trust_set_level` | Set domain trust level (API, POST) |
| `/api/trust/changes/` | `trust_changes` | Trust change history (API) |
| `/api/trust/suggestions/` | `trust_suggestions` | List trust suggestions (API) |
| `/api/trust/suggestions/<id>/resolve/` | `trust_suggestion_resolve` | Approve/reject suggestion (API, POST) |

### WebSocket Routes

| URL | Consumer | Purpose |
|-----|----------|---------|
| `/ws/goal/<run_id>/` | `GoalProgressConsumer` | Real-time goal execution updates; signed-in goal's user only, handshake refused otherwise (#370) |

## Related Documentation

- **[README.md](README.md)** - Package overview
- **[../zebra-agent/AGENTS.md](../zebra-agent/AGENTS.md)** - Agent framework documentation
- **[../zebra-py/AGENTS.md](../zebra-py/AGENTS.md)** - Core engine documentation

# AGENTS.md - Coding Agent Guidelines for Zebra Workflow Engine

This file provides coding agents with essential guidelines for working on the Zebra workflow engine codebase.

## Specification

Documentation is split into two folders. Both have their own `AGENTS.md` index — read the index for the folder you are writing in, and always update it when adding new files.

- [docs/](docs/) — **product-level material only**: requirements, vision, roadmap (e.g. `requirements.md`). See [docs/AGENTS.md](docs/AGENTS.md).
- [specs/](specs/) — **all technical / implementation-level material**: as-is snapshots, data models, protocols, module specs (e.g. `zebra-as-is.md`, `distributed-data-model.md`). See [specs/AGENTS.md](specs/AGENTS.md).

**Note on location**: when adding a new document, decide by audience — product/requirements content goes in `docs/`, anything that describes code, architecture, data structures, or implementation decisions goes in `specs/`. If unsure, default to `specs/`.

**Keep [specs/zebra-as-is.md](specs/zebra-as-is.md) current**: it is the living snapshot of the implementation. As work progresses — new subsystems, changed interfaces, removed capabilities, shifted gaps — update it in the same change that alters the code. A stale as-is is worse than none.

**Complex features get their own sub-file**: do not bloat [specs/zebra-as-is.md](specs/zebra-as-is.md) with deep detail for a large new feature. Create a dedicated file under `specs/` (e.g. `specs/<feature>-design.md`), reference it from `zebra-as-is.md`, and add it to [specs/AGENTS.md](specs/AGENTS.md).

Each feature sub-file should cover, at minimum:

1. **Goal & scope** — what the feature does, what it explicitly does not do, linked GitLab issue(s).
2. **Data model changes** — new/changed tables, store interfaces, process/task property keys, migration notes.
3. **API / interface changes** — new endpoints, task actions, CLI commands, YAML schema additions, or engine hooks.
4. **Control flow** — key state transitions, routing/synchronization, daemon or background-task interactions.
5. **Configuration** — new settings, env vars, defaults.
6. **Open questions / risks** — anything unresolved or deferred.

Keep it terse: a half-page design beats a ten-page one nobody reads.

## External File Loading

CRITICAL: When you encounter a file reference (e.g., @rules/general.md), use your Read tool to load it on a need-to-know basis. They're relevant to the SPECIFIC task at hand.

## MCP 
CRITICAL: When you have MCP available like pycharm use it to discover files, refactor code etc

## Bravery
You are a programmer who fundementally believes in Extreme Programming
- Communication is key - check you understand the goal, and your implementation meets it
- Simplicity - keep it simple, avoid unnecessary complexity
- Feedback - Show and tell, ask for help
- Courage - design and code for today and not for tomorrow, refactor mercilessly
- Respect - quality matters respect your work, keeps tests passing, don't leave a mess for others

## Version Control & CI/CD

The canonical repository is on **GitLab**: https://gitlab.com/gidley/zebra (not GitHub).
CI/CD runs on a self-hosted GitLab shell runner on the single prod host (OCI instance `coding-agent`, user `opc`), which also runs prod under rootless Podman — see [`README-CICD.md`](README-CICD.md).
Do not reference `.github/` workflows or GitHub Actions — they have been removed.

### Workflow: feature branch → GitLab CI → GitHub PR

All feature work happens on a named branch — **never commit directly to `master`**.

**1. Create a branch**
```bash
git checkout master && git pull origin master
git checkout -b fN/short-description   # e.g. f4/ethics-gate
```

**2. Work and commit** — every commit must reference its GitLab issue:
```
feat: add ethics gate action

Part of #4
```
Use `Closes #N` on the final commit, `Part of #N` / `Refs #N` on interim ones.

**3. Push to GitLab and watch CI**
```bash
git push origin fN/short-description
```
Pipeline runs `lint → unit → e2e` (`deploy` is skipped on branches automatically).
Watch via `glab`:
```bash
glab ci list --repo gidley/zebra --per-page 1
glab ci trace --repo gidley/zebra <job-name>   # stream a failing job's log
```
Fix any failures before proceeding.

**4. Push branch to GitHub and open a PR** (once GitLab pipeline is green)
```bash
git push github fN/short-description
gh pr create \
  --repo bgidley/zebra \
  --base master \
  --head fN/short-description \
  --title "F<N>: <short description>" \
  --body "Implements #<N> (GitLab). GitLab pipeline: <pipeline URL>."
```

**5. Merge to master**
```bash
git checkout master
git merge --no-ff fN/short-description -m "Merge fN/short-description — Closes #N"
git push origin master          # triggers deploy on GitLab
git push github master          # closes the GitHub PR
git branch -d fN/short-description
git push origin --delete fN/short-description
```
From a git worktree you can't `git checkout master` (it's checked out in the main checkout);
use the worktree recipe under **Forks, worktrees & background agents** below.

### Linting (MUST before every commit)

Always run both checks before committing — the `lint` CI stage runs these and will fail the pipeline if skipped:

```bash
uv run ruff check --fix .   # fix lint errors
uv run ruff format .        # fix formatting
```

### Outcomes and outcome review (MUST, both ends of every feature)

Every non-trivial feature is reviewed against outcomes agreed at its start (#190). Trivial changes
(docs-only, one-line fixes) skip both steps. Design: [specs/outcome-review-design.md](specs/outcome-review-design.md).

**At the start: agree the outcomes.** Write 3–5 observable outcomes in the OpenSpec proposal's
`## Outcomes` table (`#`, outcome, how we'll know), post them on the issue
(`glab issue note N --repo gidley/zebra -m "<table>"`), and ask Zebra whether they are the right ones:
```bash
bash scripts/zebra-feedback.sh <issue_number> "<feature title>" "<outcomes table>"
```
Feedback is advisory: adjust the outcomes if it finds a real gap. There is no approval gate; the
human sees the outcomes on the issue. If Zebra is unreachable or the goal fails, the script exits 0
with a notice; note `(Zebra outcome feedback skipped — <reason>)` in a commit. Don't work around a
broken script by hand: fix it.

**At the end: outcome review (after the master deploy is green).**
1. Have a fresh Claude subagent with no context review the shipped change against the outcomes:
   give it the outcomes, `git diff <master before merge>..<merge>`, repo access and prod. It writes
   `{"verdicts": [{"id": "O1", "verdict": "met|partial|missed", "evidence": "file:line, test, prod log"}]}`
   to a file. It must not see Zebra's review.
2. Run Zebra's side, which reviews blind (reading its own deployed source) and compares:
   ```bash
   bash scripts/zebra-outcome-review.sh run <N> "<title>" outcomes.md claude.json <base> <merge>
   ```
   - Exit 0: agreed (or ruled). Post the printed table on the issue and file a follow-up issue
     (`Refs #N`) for each outcome listed under "Follow-up issues needed".
   - Exit 2: Zebra and Claude still disagree, and a human ruling task is open at the printed link.
     **Sign-off is blocked.** Tell the user, then poll with
     `bash scripts/zebra-outcome-review.sh status <process_id>` until it exits 0, and act on the ruling.
   - Exit 1: the review could not run. Fix it, or report it; never sign off without a review.

### Forks, worktrees & background agents (MUST merge their own work)

Agents working in a fork, git worktree, or background session **must merge their changes back to
`master` themselves** following the workflow above (branch → GitLab CI green → merge → push both
remotes → verify pipeline). Do not stop at a pushed branch and leave the merge for someone else —
unmerged worktree branches get lost when the session is cleaned up.

If the merge cannot be done (merge conflicts you can't resolve safely, a red pipeline you can't
fix, missing credentials/access, or the change is risky or ambiguous), **stop and ask the user for
input/permission** before proceeding — explain what blocked the merge and what you propose. Never
force-push or discard others' work to get a merge through.

**Merging from a worktree.** Merge on a detached HEAD at the latest master and push it:
```bash
git fetch origin master
git log --oneline fN/short-description..origin/master   # did master move? check for overlap
git checkout --detach origin/master
git merge --no-ff fN/short-description -m "Merge fN/short-description — Closes #N"
# if master moved since the branch pipeline: re-run ruff + unit tests on the merged tree first
git push origin HEAD:master
git push github HEAD:master
git push origin --delete fN/short-description
git push github --delete fN/short-description
```

**After the master pipeline is green, clean up (MUST).** In this order:

1. **Remove your worktree** (leave it first; the main checkout is off-limits from inside a
   worktree). Check it's safe: `git status --porcelain` is empty and
   `git merge-base --is-ancestor HEAD origin/master` succeeds. Then `ExitWorktree` with
   `action: "remove"`. If it warns "N commits will be discarded" but the check above passed, that
   count is against the worktree's original branch name, not master: re-run with
   `discard_changes: true`.
2. **Update the main checkout** so the user's working copy matches what was deployed —
   fast-forward only, and only if it is on `master` with no local changes:
   ```bash
   git fetch origin master
   [ "$(git branch --show-current)" = master ] \
     && [ -z "$(git status --porcelain --untracked-files=no)" ] \
     && git merge --ff-only origin/master
   ```
   If it is on another branch, has local changes, or can't fast-forward, leave it alone and say
   so in your report.
3. **Delete the local branch** once it is in `origin/master`:
   `git merge-base --is-ancestor fN/short-description origin/master && git branch -D fN/short-description`.
4. **Check it's all done and tidy, then say so.** Re-read the ask and confirm every part is
   delivered: merged to `master` on both remotes, master pipeline green, issue closed, OpenSpec
   change archived, outcome review complete (agreed or ruled, posted on the issue, follow-ups
   filed), GitHub security alerts reviewed (none new from this change; the rest fixed, filed or
   dismissed with a reason, see below), no stray worktree, branch, temp file or running local server left behind.
   Then end your final report with this exact line, on its own:
   `I'm done please delete me`
   Only say it when everything is genuinely finished. If anything is outstanding or you are
   blocked, say what instead and do not use the line.

Never remove another session's worktree or branch unless it is clean, already in
`origin/master` (nothing ahead), and idle for over a day; otherwise report it and ask.

### Agent-mode practicalities

- **Worktree guard:** in a worktree-isolated session, run git as plain, separate commands. Chained
  commands, heredocs or scripts that mention git may be refused; put larger edits in a script file
  or use the Edit tool.
- **Never use port 8000** (prod). Run a local server on another port with a throwaway SQLite
  settings module and `ZEBRA_DAEMON_AUTO_START=0` (only one daemon may touch prod Oracle). Build
  the CSS first: `uv run python scripts/build_css.py`.
- **Browser checks:** the host lacks Chromium's system libraries. Use the Playwright container:
  `podman run --rm --network=host -v <dir>:/job:Z mcr.microsoft.com/playwright/python:v1.55.0-noble …`.
  It also has WebKit for Safari / iPad checks (`p.webkit` with `p.devices["iPad (gen 7)"]`).
- **Claude Code settings:** shared project settings live in `.claude/settings.json` (committed);
  personal overrides go in `.claude/settings.local.json` (git-ignored).
- **Async Django tests** that create rows (e.g. users via `sync_to_async`) need
  `@pytest.mark.django_db(transaction=True)`, or the rows leak into later tests.

### Pipeline verification (MUST after every push)

Pipeline stages: `lint → unit → e2e → deploy → smoke` (see [`README-CICD.md`](README-CICD.md)).
Note: the `unit` job runs in the stage named `test` in `.gitlab-ci.yml` — look for `test` in the GitLab UI.
After every push to `master`, you MUST verify the pipeline succeeded. Pick whichever is easier:

- **GitLab MCP**: list recent pipelines for `gidley/zebra`, inspect the latest pipeline for the pushed commit, and read failing job logs directly.
- **On the host** (you are usually already on it): inspect the job workspace under `/home/opc/builds/`, tail `journalctl -u gitlab-runner -f`, and check prod with `systemctl --user status zebra-web zebra-daemon` / `podman logs zebra-web`.

If any stage fails, **fix it before moving on** — do not leave `master` red. Treat pipeline failure
as part of the task: diagnose from the logs, push a fix, and re-verify until green.

### GitHub security alerts (MUST after every merge to master)

The GitHub mirror runs Dependabot, CodeQL and secret scanning; GitLab CI does not. After the master
pipeline is green, review them (#288):
```bash
bash scripts/github-security-alerts.sh <merge sha>
```
It waits (up to 15 min) for CodeQL to analyse the merge commit, then lists every open alert.
The baseline is **zero open alerts**.
- Exit 0: nothing open.
- Exit 2: alerts are open. One your change introduced (a CodeQL finding in code you touched, a
  dependency you added or pinned) is fixed before sign-off, on a new branch through the normal
  flow. Anything else gets a follow-up issue (`Refs #N`, label `security`), or is dismissed on
  GitHub with a reason when it is a false positive
  (`gh api -X PATCH repos/bgidley/zebra/code-scanning/alerts/<n> -f state=dismissed
  -f dismissed_reason="false positive" -f dismissed_comment="<why>"`; Dependabot alerts take
  `dismissed_reason=not_used|tolerable_risk|inaccurate`). Never dismiss a real finding to get to
  zero.
- Exit 1: the check could not run (`gh` not authenticated, API error). Report it; do not skip it.

Dependency alerts are fixed with a targeted `uv lock -P "<package>>=<fixed version>"` (not a
blanket `--upgrade`, which pulls unrelated major versions), then the full test suite. Give the
minimum version: a bare `-P <package>` can keep the old version on a lock forked by platform
markers (autobahn stayed on 26.7.1 for CPython that way).

### Importing a GitHub PR (maintainer, #282)

Contributors' Zebras open PRs on the GitHub mirror. The GitLab runner executes code on the prod
host, so an imported diff is read by a person before any CI runs:
```bash
uv run python scripts/import_github_pr.py prepare <PR>    # verify origin signature, scan, local branch fN/gh<PR>-slug; pushes nothing
# read the whole diff (path printed); CI/deploy/script paths are flagged
uv run python scripts/import_github_pr.py push <PR> --reviewed-sha <sha>   # only now does CI start
uv run python scripts/import_github_pr.py reject <PR> --reason "..."      # close with a comment
```
Then normal flow: pipeline green, `merge --no-ff` (contributor authorship kept), push master to both
remotes; GitHub shows the PR merged. Add OpenSpec/outcomes on the branch if the PR lacks them.
Details: [openspec/changes/maintainer-pr-import](openspec/changes/maintainer-pr-import/design.md).

## Plan Tracking

All feature and bug work is tracked as **GitLab issues** at https://gitlab.com/gidley/zebra/-/issues.

- Issues are labelled with `phase::N-<name>` scoped labels matching the backlog phases (F1–F105).
- When starting work on a feature, reference the corresponding issue number in commit messages and MR descriptions (e.g. `Closes #12`).
- Do **not** create or edit markdown plan files (e.g. `plan/backlog.md`) — GitLab issues are the single source of truth for the backlog.

## OpenSpec Change Workflow

Every non-trivial feature or change MUST be captured as an **OpenSpec change** under
`openspec/changes/<name>/` *before* (or alongside) implementation — not just as a
free-form `specs/` design doc. This is the project's source of truth for in-flight work
and is what the delivery flow archives.

- **Create it first**: run `/openspec-propose` (or `openspec new change "<name>"`) to
  generate `proposal.md`, `design.md`, `specs/<capability>/spec.md`, and `tasks.md`.
  Capabilities map to spec files with `### Requirement:` + `#### Scenario:` (WHEN/THEN).
- **Outcomes**: the proposal's `## Outcomes` table is the contract the change is reviewed against
  after deploy (see **Outcomes and outcome review** above).
- **Validate**: `openspec validate "<name>" --strict` must pass.
- **Implement** against the tasks via `/opsx:apply`, ticking `tasks.md` as you go.
- **Archive at delivery**: `/opsx:archive` (the `cicd-manager` flow expects this) and sync
  `specs/zebra-as-is.md`.
- The `specs/<feature>-design.md` document (see **Specification** above) is complementary
  narrative design — it does **not** replace the OpenSpec change.

## Project Overview

Zebra is a multi-language workflow orchestration system for AI-assisted development with:
- **Python** (primary): Core workflow engine with MCP integration
- **Legacy Java**: Original 2004 implementation (archived, in `legacy/`)
- **UV workspaces**: Monorepo structure with 4 Python packages

## Monorepo Structure

Each package has its own `AGENTS.md` with module-specific guidelines:

| Package | Purpose                                        | AGENTS.md |
|---------|------------------------------------------------|-----------|
| [zebra-py](zebra-py/) | Core workflow engine with MCP integration      | [zebra-py/AGENTS.md](zebra-py/AGENTS.md) |
| [zebra-tasks](zebra-tasks/) | Reusable task actions (LLM, subtasks, compute) | [zebra-tasks/AGENTS.md](zebra-tasks/AGENTS.md) |
| [zebra-agent](zebra-agent/) | Self-improving agent library with cli          | [zebra-agent/AGENTS.md](zebra-agent/AGENTS.md) |
| [zebra-agent-web](zebra-agent-web/) | Web UI for Zebra Agent                         | [zebra-agent-web/AGENTS.md](zebra-agent-web/AGENTS.md) |

## Architecture Overview

The workflow engine follows a layered, interface-driven architecture:

**Workflow Definitions (YAML/JSON)** → **Definition Loaders** → **WorkflowEngine (Core)** → **TaskActions & StateStore**

The engine handles:
- Process lifecycle (create → start → complete)
- Task state transitions (ready → running → complete)
- Routing evaluation (serial vs parallel)
- Synchronization/join points for parallel branches

### Conditional Routing

Tasks can drive branching by returning `TaskResult.ok(output=..., next_route="route_name")`.
The engine matches `next_route` against routing definitions:

```yaml
routings:
  - from: decision_task
    to: branch_a
    condition: route_name
    name: "approved"
  - from: decision_task
    to: branch_b
    condition: route_name
    name: "rejected"
```

Only the matching route is followed. Used for ethics gates, workflow selection, memory checks, etc.

### Synchronized Tasks (Join Points)

When multiple parallel branches must merge before continuing, mark the join task with `synchronized: true`:

```yaml
merge_results:
  name: "Merge Results"
  action: my_merge_action
  synchronized: true
```

The engine waits for all incoming Flow-of-Execution (FOE) tokens before executing a synchronized task.

## Workspace-Level Commands

### Setup & Build

```bash
# Install all Python packages (from project root)
uv sync --all-packages

# Install individual package
cd zebra-py && uv sync
```

### Running Tests

```bash
# Run all Python tests (from project root)
uv run pytest

# Run all tests with coverage
uv run pytest --cov

# Run tests for a specific package
uv run pytest zebra-py/tests/ -v
uv run pytest zebra-tasks/tests/ -v
uv run pytest zebra-agent/tests/ -v

# Run single test file
uv run pytest zebra-py/tests/test_engine.py -v

# Run single test function
uv run pytest zebra-py/tests/test_engine.py::test_simple_workflow -v

# Run tests matching pattern
uv run pytest -k "parallel" -v
```

### Test Environment Configuration

The project uses `pytest-dotenv` to automatically load environment variables from `.env` files before tests run. This is configured in `pyproject.toml`:

```toml
[tool.pytest.ini_options]
env_files = [".env"]
```

This ensures Oracle credentials and API keys are available for integration tests. Do not add manual dotenv loading in conftest files - the plugin handles this automatically.

**Required Environment Variables for Integration Tests:**
- `ORACLE_DSN`, `ORACLE_USERNAME`, `ORACLE_PASSWORD` - Oracle database credentials
- `OPENROUTER_API_KEY` - For LLM integration tests

### MCP

If you are connected to pycharm MCP like pycharm prefer it's tools over other options

### Linting & Formatting

```bash
# Run Ruff linter (from project root)
uv run ruff check .

# Auto-fix linting issues
uv run ruff check --fix .

# Format code
uv run ruff format .

# Check formatting without changes
uv run ruff format --check .
```

## Code Style Guidelines

### Python Style (Ruff Configuration)

**Line Length**: 100 characters  
**Target Python**: 3.11+  
**Linting Rules**: E (errors), F (pyflakes), I (import sorting), UP (upgrade syntax)

### Import Organization

Imports are organized in 4 groups with blank lines between:

```python
# 1. Standard library
import logging
import uuid
from datetime import datetime, timezone

# 2. Third-party packages
from pydantic import BaseModel, Field

# 3. Zebra core modules
from zebra.core.models import ProcessInstance, TaskResult
from zebra.core.exceptions import ExecutionError
from zebra.tasks.base import ExecutionContext, TaskAction

# 4. Current package (if applicable)
from zebra_tasks.llm.base import LLMProvider, Message
```

Use absolute imports only. Avoid relative imports.

### Type Annotations

**Always use type hints** for function signatures:

```python
# Good
async def create_process(
    self,
    definition: ProcessDefinition,
    properties: dict | None = None,
    parent_process_id: str | None = None,
) -> ProcessInstance:
    """Create a new process instance."""
    ...

# Use modern union syntax (Python 3.11+)
def get_value(key: str) -> str | None:
    ...

# Not: Optional[str], Union[str, None]
```

**Use `Any` sparingly** - prefer specific types when possible.

### Naming Conventions

- **Classes**: `PascalCase` (e.g., `WorkflowEngine`, `TaskDefinition`)
- **Functions/Methods**: `snake_case` (e.g., `create_process`, `execute_task`)
- **Constants**: `UPPER_SNAKE_CASE` (e.g., `MAX_RETRIES`)
- **Private members**: Prefix with `_` (e.g., `_task_sync`, `_build_messages`)
- **Module-level private**: Single `_` prefix (e.g., `_utc_now()`)

### Docstrings

Use Google-style docstrings for all public APIs:

```python
async def create_process(
    self,
    definition: ProcessDefinition,
    properties: dict | None = None,
) -> ProcessInstance:
    """Create a new process instance from a definition.

    The process is created in CREATED state and must be started
    with start_process() to begin execution.

    Args:
        definition: The process definition to instantiate
        properties: Initial process properties (merged with definition defaults)

    Returns:
        The created ProcessInstance in CREATED state

    Raises:
        ValidationError: If the definition is invalid
    """
```

Module-level docstrings should explain the module's purpose:

```python
"""Core workflow engine implementation.

This module contains the WorkflowEngine class that controls the execution
of workflow processes. Ported from Java Engine class.
"""
```

### Error Handling

**Use custom exceptions** from `zebra.core.exceptions`:

```python
from zebra.core.exceptions import (
    ProcessNotFoundError,
    TaskExecutionError,
    InvalidStateTransitionError,
)

# Raise specific exceptions
if process is None:
    raise ProcessNotFoundError(f"Process {process_id} not found")

# Return TaskResult for task action errors
if provider is None:
    return TaskResult.fail("No LLM provider available")
```

**Exception hierarchy**:
- `ZebraError` (base for all Zebra exceptions)
  - `DefinitionError` → `DefinitionNotFoundError`, `ValidationError`
  - `StateError` → `ProcessNotFoundError`, `TaskNotFoundError`, `LockError`, `SerializationError`
  - `ExecutionError` → `TaskExecutionError`, `RoutingError`, `ActionError`

### Async/Await

All engine operations are async. Use `async def` and `await`:

```python
# Good
async def start_process(self, process_id: str) -> None:
    process = await self.store.get_process(process_id)
    await self._transition_process(process, ProcessState.RUNNING)

# Always await async calls - don't forget!
result = await provider.complete(messages=messages)
```

### Pydantic Models

Use Pydantic for all data models:

```python
class TaskDefinition(BaseModel):
    """Definition of a task within a workflow."""

    id: str = Field(..., description="Unique identifier")
    name: str = Field(..., description="Human-readable name")
    auto: bool = Field(default=True, description="Auto-execute flag")
    properties: dict[str, Any] = Field(
        default_factory=dict,
        description="Task-specific configuration"
    )

    model_config = {"frozen": True}  # Make immutable
```

### Logging

Use module-level logger:

```python
import logging

logger = logging.getLogger(__name__)

# Use appropriate log levels
logger.debug("Task %s transitioning to %s", task.id, new_state)
logger.info("Process %s completed successfully", process_id)
logger.warning("Retry attempt %d/%d", attempt, max_retries)
logger.error("Failed to execute task: %s", error)
```

## Testing Guidelines

Don't hack tests to make them pass. Only change them if the business logic has changed, if you are not sure ask.

### Test Structure

Use pytest with fixtures:

```python
@pytest.fixture
def store():
    return InMemoryStore()

@pytest.fixture
def registry():
    reg = ActionRegistry()
    reg.register_action("counting", CountingAction)
    return reg

@pytest.fixture
def engine(store, registry):
    return WorkflowEngine(store, registry)
```

### Async Tests

Tests are automatically async with `pytest-asyncio` (asyncio_mode = "auto"):

```python
async def test_simple_workflow(engine, simple_definition):
    process = await engine.create_process(simple_definition)
    await engine.start_process(process.id)
    
    process = await engine.store.get_process(process.id)
    assert process.state == ProcessState.COMPLETE
```

### Async Django Tests with SQLite — Known Lock Issues

Using Django's `AsyncClient` with **SQLite** in pytest-django tests is a known source of `database table is locked` failures. The stack involves:

- `AsyncClient` runs requests in an async event loop
- DRF `SessionAuthentication` queries `auth_user` on every request
- Our async store implementations wrap ORM calls with `sync_to_async`, which spawns thread-pool workers with **separate SQLite connections**
- SQLite's single-writer model causes writer starvation under concurrent access

**Mitigations applied:**
1. **Unit tests**: Use `:memory:` SQLite + remove `SetupRedirectMiddleware` + cache-based sessions + WAL mode for file-based tests. See `zebra_agent_web/test_settings.py` and `e2e_settings.py`.
2. **E2E tests in CI**: Run against a **per-pipeline ephemeral Oracle schema** (real prod parity, fully isolated). The `e2e` job calls `scripts/e2e_oracle_schema.py create` to provision a throwaway Oracle user named `E2E_<branch>_<pipeline-id>` via the least-privilege `E2E_PROVISIONER` account (creds in the `E2E_PROVISIONER_*` GitLab CI variables), migrates into it, runs the suite, and drops it in `after_script`. This avoids both SQLite flakiness and shared-schema collisions between concurrent feature-branch pipelines. If `E2E_PROVISIONER_*` is absent the job falls back to SQLite (`e2e_settings`).
3. **`transaction=True` for async fixtures**: When `AsyncClient` tests rely on fixtures that create DB records (e.g., `test_user`), use `@pytest.mark.django_db(transaction=True)` so fixture data is committed and visible across connections/threads. Without it, the async request handler may not see uncommitted fixture data and return `403 Forbidden`.

### Test Coverage

Coverage is configured to:
- Track branch coverage
- Exclude MCP server and `__main__.py` files
- Show missing lines
- Exclude TYPE_CHECKING blocks, abstract methods, and "pragma: no cover"

## Important Rules

1. **Don't make tests pass by cheating** - Tests must verify real functionality
2. **Always write tests for code** - New features require corresponding tests
3. **Use UV for Python** - This is a UV-based project, not pip/poetry/conda
4. **Maintain backward compatibility** - This is a library; API changes affect users
5. **Follow the state machine** - Process and task states have specific valid transitions
6. **Use ActionRegistry** - All task actions must be registered before use
7. **Handle async properly** - Engine is fully async; don't block the event loop
8. **Properties must be JSON-serializable** - All values in process/task properties must be JSON-serializable (strings, numbers, booleans, lists, dicts, and None). This includes `TaskResult.output`, which is stored into process properties. Non-serializable values are rejected at model construction time and will raise `SerializationError` at the storage layer.

9. **Use `ExecutionContext.extras` for non-serializable dependencies** - Pass services like stores and libraries via `context.extras` (engine-level injection) rather than process properties. This is configured when creating the `WorkflowEngine`:

```python
engine = WorkflowEngine(store, registry, extras={
    "__memory_store__": memory_store,
    "__metrics_store__": metrics_store,
    "__workflow_library__": library,
})

# In task actions, retrieve from context.extras:
memory_store = context.extras.get("__memory_store__")
```

10. **Storage abstraction in task actions** - Every store read of user data names a viewer (`viewer=await process_viewer(context)`) or, with a stated reason, `system=True`; one that names neither raises (#242). Never import database drivers (`aiosqlite`, `psycopg2`, etc.) in task actions. Access data through store interfaces from `context.extras`. Never read or write workflow files on disk directly — use `WorkflowLibrary`; every write goes through `WorkflowLibrary.save()`, which owns the `commons` provenance block (#229). Always degrade gracefully when a store is `None` (log a warning and skip, rather than crashing). See `zebra-agent/AGENTS.md` for full storage rules.

## Creating a New Task Action

When adding a new task action, follow this end-to-end checklist:

1. Create the action class in `zebra-tasks/zebra_tasks/` (appropriate subdirectory), inheriting from `TaskAction`
2. Implement `async def run(self, task, context) -> TaskResult`
3. Add a `description` class attribute and define `inputs`/`outputs` using `ParameterDef` from `zebra.tasks.base`; **always** set `reversibility_hint` on the class (#245; `zebra-tasks/tests/test_launch.py` fails otherwise): `always_reversible` only if its effects stay in the run (reads, LLM calls, pure transforms, gates, audit appends), `always_irreversible` if it unconditionally reaches the outside world, else `context_dependent` (anything writing files, stores, the library or goal queue, running code or starting child workflows; a source scan in `test_launch.py` catches an `always_reversible` action whose module writes a store or starts a process, unless allowlisted in `REVERSIBLE_WRITERS` with a reason) — trust gates assess that at runtime (REQ-TRUST-002) and strict gym mode refuses it
4. **Register as entry point** in `zebra-tasks/pyproject.toml`:
   ```toml
   [project.entry-points."zebra.tasks"]
   my_action = "zebra_tasks.my_module:MyAction"
   ```
5. Run `uv sync --all-packages` to refresh entry points
6. Add tests in `zebra-tasks/tests/`

The `IoCActionRegistry` (in `zebra-agent/ioc/`) auto-discovers entry points at startup — manual `registry.register_action()` is only needed for non-entry-point actions or tests.

For conditional routing, return `TaskResult.ok(output=..., next_route="route_name")` where `next_route` matches a routing's `name` field in the YAML definition.

**Starting a library workflow** from code (an action or an entry point) goes through `zebra_tasks.launch.create_library_process(engine, definition, entry=..., ...)`, never `engine.create_process` directly: it calls `check_launch`, which turns a supervised (imported) workflow's launch into an owner-only pre-run approval (#245, #230). A source-scan test allowlists the few direct calls (built-in system workflows, the gym) with reasons.

## Human Tasks (Convention-Based Pattern)

Human/manual tasks use a convention-based `auto: false` pattern. No special action class is needed. The task definition's `properties.schema` contains a standard JSON Schema that defines the form fields:

```yaml
my_task:
  name: "Get User Input"
  auto: false
  properties:
    schema:
      type: object
      title: "User Information"
      description: "Please provide your details"
      required: [name, email]
      properties:
        name:
          type: string
          title: "Full Name"
          minLength: 2
        email:
          type: string
          title: "Email Address"
          format: email
        notes:
          type: string
          title: "Additional Notes"
          format: multiline
```

Use `readOnly: true` on schema fields to display computed/read-only values. Use `default: "{{template}}"` to pre-populate fields from workflow properties. A whole schema can also be generated at runtime: `schema: "{{followup_form}}"` resolves to a JSON Schema an earlier `llm_call` (`response_format: json`) wrote, giving one field per follow-up question (#179).

**External waits (#98):** an `auto: false` task with `properties.external` (e.g. `external: builder`) parks the process like a human task (no goal timeout) but another system completes it; `zebra.forms.is_human_task()` keeps it out of human-task lists. Use it, not `not task_def.auto`, wherever "needs a person" is meant.

See `zebra-py/AGENTS.md` for JSON Schema widget mapping and form utility functions (`zebra.forms` module).

**Lifecycle:**

1. Engine creates task in READY state (no action runs)
2. `engine.get_pending_tasks(process_id)` returns tasks in READY state
3. External caller reads `task_def.properties["schema"]` to get JSON Schema
4. `schema_to_form(schema)` converts it to renderable form fields
5. User fills form; `coerce_form_data()` + `validate_form_data()` process submission
6. `engine.complete_task(task_id, TaskResult.ok(output=coerced_data))` resumes the workflow
7. Output stored as `__task_output_{task_definition_id}` in process properties
8. Downstream tasks reference via template: `{{task_def_id.output}}`

See `zebra-py/zebra/templates/feature_implementation.yaml` and `bug_fix.yaml` for examples.

## Cost Manager & Budget Daemon Architecture

The system tracks LLM costs and manages a daily dollar-based budget for queued goal execution. Costs accumulate via `__total_cost__` on process properties and propagate from child to parent processes. The goal queue uses process instances in `CREATED` state — no separate table.

### Budget Daemon

The daemon auto-starts as a background `asyncio.create_task()` inside the ASGI server on first request (via `DaemonStarterMiddleware` in `asgi.py`). It can also run standalone via `python manage.py run_daemon`.

Loop: `reconcile tracked goals → pick_next() → budget_check → start_process (background) → wait until done or parked on a human task → log cost → repeat`. A goal waiting on a human task (e.g. an ethics dilemma) is handed off so it never blocks the queue; its outcome is recorded when it terminates (#141).

See `zebra-agent/AGENTS.md` and `zebra-agent-web/AGENTS.md` for cost tracking flow, key files, and orphaned process handling.

### Settings (in `ZEBRA_AGENT_SETTINGS`)

| Setting | Env Var | Default | Purpose |
|---------|---------|---------|---------|
| `DAILY_BUDGET_USD` | `ZEBRA_DAILY_BUDGET_USD` | 50.00 | Daily LLM spend limit |
| `DAEMON_POLL_INTERVAL` | `ZEBRA_DAEMON_POLL_INTERVAL` | 30 | Seconds between queue polls |
| `BUDGET_RESET_HOUR` | `ZEBRA_BUDGET_RESET_HOUR` | 0 | Hour (UTC) when daily budget resets |
| `GOAL_COST_WARNING_USD` | `ZEBRA_GOAL_COST_WARNING_USD` | 5.00 | Per-goal soft warning threshold |
| `GOAL_TIMEOUT_SECONDS` | `ZEBRA_GOAL_TIMEOUT_SECONDS` | 900 | Max seconds a goal's auto tasks may run before it is failed (#142) |
| `DAEMON_AUTO_START` | `ZEBRA_DAEMON_AUTO_START` | true | Auto-start daemon in ASGI server |
| `DATABASES` | `ZEBRA_DB_ENGINE` | Oracle if `ORACLE_DSN`, else SQLite | `oracle` / `postgresql` / `sqlite`; unknown fails start-up. Postgres reads `PGHOST`/`PGPORT`/`PGDATABASE`/`PGUSER`/`PGPASSWORD` (#305) |
| — | `ZEBRA_PG_MIGRATE_USER` / `_PASSWORD` | — | Postgres owner role used only by `manage.py migrate`; everything else connects as `PGUSER` (the DML-only `zebra_app` in the work sandbox). Roles: `deploy/mac-container/pg/roles.sql` (#336) |
| — | `ZEBRA_SKIP_SETUP` / `ZEBRA_LOG_FILES` | 0 / 1 | `ZEBRA_SKIP_SETUP=1`: the image entrypoint skips migrate, embeddings and collectstatic (a one-shot container migrated); `ZEBRA_LOG_FILES=0`: console-only logging (read-only root) (#336) |
| — | `ZEBRA_WORK_*` | — | `deploy/mac-container/zebra-work.sh` (work Zebra sandbox): `ZEBRA_WORK_RUNTIME` (`container` / `podman`), `_PREFIX`, `_PORT` (8100), `_HOME`, `_HEALTH_TIMEOUT`, `_EGRESS_DNS`, `_EMBED_CMD`; see `specs/work-zebra-mac-runbook.md` (#336) |
| — | `ZEBRA_LLM_PROVIDER` | openrouter | LLM provider: `openrouter` / `bedrock`; unknown → openrouter with an error log (#335) |
| — | `ZEBRA_BEDROCK_MODEL_LOW` / `_MEDIUM` / `_HIGH` / `_MAX` | `global.anthropic.claude-haiku-5-5` / `…sonnet-5-5` / `…opus-5-5` / `…opus-5-5` | Bedrock model or inference profile per tier; region from `AWS_REGION` (default `us-east-1`) (#335) |
| — | `ZEBRA_BEDROCK_PRICES` | built-in table | JSON `{"<model id or part>": {"input": usd_per_1M, "output": usd_per_1M}}` over the Bedrock price table; unknown models are charged the highest known rate (#335) |
| — | `ZEBRA_BEDROCK_TOKEN_FILE` | — | Bedrock credentials file (bare API key, `{"token", "expires_at"}`, or `credential_process` JSON), re-read on change; unset = boto3 chain (`AWS_PROFILE`). `ZEBRA_BEDROCK_SSO_PROFILE` names the profile in the expiry message (#335, #340) |
| — | `ZEBRA_LLM_TIMEOUT_SECONDS` | 180 | Per-attempt LLM API timeout in every provider (2 retries), so a stalled call fails inside the goal budget (#183) |
| `LLM_MODEL` | `ZEBRA_LLM_MODEL` | medium | Server default model tier (`low` / `medium` / `high` / `max`, #205) |
| `RECOVERY_MAX_INTERRUPTED_ATTEMPTS` | `ZEBRA_RECOVERY_MAX_INTERRUPTED_ATTEMPTS` | 3 | Recovery fails a process once a task has been interrupted this many times (#130) |
| `COMMONS_ENABLED` | `ZEBRA_COMMONS_ENABLED` | false | Zebra Commons master switch; off means no Commons keys and `/commons/` actions 404 (#228) |
| `COMMONS_OWNER_USERNAME` | `ZEBRA_COMMONS_OWNER_USERNAME` | — | Username that owns the Commons; unset = the first user; set but no such user = logged error, no owner, never the first user (#339) |
| `COMMONS_KEY_DIR` | `ZEBRA_COMMONS_KEY_DIR` | `~/.zebra-agent/commons-keys` | Commons secret keys (Zebra key, device key) in a 0600 file credential store (#228) |
| `SYNC_RELAY` | `ZEBRA_SYNC_RELAY` | — | Private sync relay (`wss://…/relay/sync`); unset = no skill sync, no connection (#246) |
| `COMMONS_RELAYS` | `ZEBRA_COMMONS_RELAYS` | — | Public Commons relays (`wss://…`, canonical first, then mirrors); unset = no offers published, no connection (#231) |
| `COMMONS_RECEIPT_PUBKEY` | `ZEBRA_COMMONS_RECEIPT_PUBKEY` | — | Canonical public relay's operator key trusted for offer receipts (#231) |
| `ONBOARDING_ENABLED` | `ZEBRA_ONBOARDING_ENABLED` | false | Anonymous `/onboarding/` wizard; also needs the owner's switch on `/onboarding/manage/`. Caps and limits: `ZEBRA_ONBOARDING_*` in `specs/onboarding-design.md` (#276) |
| `SYNC_RECEIPT_PUBKEY` | `ZEBRA_SYNC_RECEIPT_PUBKEY` | — | Relay operator key trusted for receipts (revocation by receipt order); the operator secret is only the sidecar's `ZEBRA_SYNC_OPERATOR_SECRET` (#246) |
| — | `ZEBRA_SYNC_PROXY` | `HTTPS_PROXY` | HTTP CONNECT proxy for relay connections (`off` = direct; `NO_PROXY` honoured); through it relay TLS trusts `SSL_CERT_FILE` (#338) |
| — | `ZEBRA_SYNC_DIRECTION` | both | Skill sync direction of this device: `send` / `receive` / `both` / `off` (unknown → `off`); read by `SyncService` (#236) |
| — | `ZEBRA_SYNC_CONFIDENTIAL_PATTERNS` | — | Extra regexes (codenames, domains; one per line or `;;`-separated) that block sending a workflow from this device (#236) |
| `COMMONS_DREAM_ENABLED` | `ZEBRA_COMMONS_DREAM_ENABLED` | true | Dream-cycle Commons step (#235); inert without `ZEBRA_COMMONS_RELAYS` ("Commons off"). Read by `zebra_tasks/commons/dream.py`, like the rest of this group |
| `MAX_OFFERS_PER_CYCLE` / `MAX_IMPORTS_PER_CYCLE` | `ZEBRA_COMMONS_MAX_OFFERS_PER_CYCLE` / `ZEBRA_COMMONS_MAX_IMPORTS_PER_CYCLE` | 1 / 1 | *Commons Offer* / *Commons Import* runs the dream cycle may start per cycle (#235) |
| `DAILY_IMPORT_BUDGET_USD` | `ZEBRA_COMMONS_DAILY_IMPORT_BUDGET_USD` | 0.50 | Spend-ledger cap (UTC day) on dream-started imports (judging + gym); checked before each start (#235) |
| `COMMONS_OFFER_MIN_SUCCESS_RATE` / `COMMONS_OFFER_MIN_RATING` | `ZEBRA_COMMONS_OFFER_MIN_SUCCESS_RATE` / `ZEBRA_COMMONS_OFFER_MIN_RATING` | 0.8 / 4.0 | Stats a learnt workflow needs (with ≥ 5 runs) before the dream cycle proposes offering it; an unrated workflow passes the rating test (#235) |
| `COMMONS_SHARING_PROMOTION_APPROVALS` | `ZEBRA_COMMONS_SHARING_PROMOTION_APPROVALS` | 5 | Owner approvals of sharing proposals in a row, without a note, before Zebra asks (a pending suggestion) for more `sharing` autonomy (#235) |

### LLM Model Tiers and Providers

Zebra asks for a cost **tier**, never a vendor model: `low`, `medium` (default), `high`, `max`.
`ZEBRA_LLM_PROVIDER` picks who serves it (#335):

- **`openrouter`** (default, prod): a tier is sent to `openrouter/auto` with that auto-router
  `cost_tier`, so OpenRouter picks a model per prompt within the price band (#205). An explicit
  `vendor/model` slug (e.g. `moonshotai/kimi-k3`) names an exact model.
- **`bedrock`** (the work Zebra, #334): AWS Bedrock Converse API (`zebra_tasks/llm/bedrock.py`).
  A tier maps to `ZEBRA_BEDROCK_MODEL_<TIER>` (default the Haiku / Sonnet / Opus / Opus `global.`
  inference profiles); an exact Bedrock ID or ARN is sent as given; an OpenRouter slug is read as
  its tier with a warning. Cost is priced from tokens (`ZEBRA_BEDROCK_PRICES` overrides the
  table). Expired AWS credentials fail the call with "AWS session expired — run `aws sso login
  --profile X`" and notify the owner (`zebra_tasks.notifications.owner`). Details:
  [specs/work-zebra-mac-design.md](specs/work-zebra-mac-design.md).

- **Per-request**: `model` in the goal form, API call or `--model` on the CLI
- **Per-workflow-task**: `model` property on any `llm_call` / `llm_agent` task in YAML
- **Server-wide default**: `LLM_MODEL` in `ZEBRA_AGENT_SETTINGS` (`ZEBRA_LLM_MODEL`)

Resolution: task `model` > process `__llm_model__` > server default > `medium`
(`zebra_tasks.llm.client.model_for`). Call LLMs only via `get_llm(model, context)`, which
also records cost. Names stored before #205 (`haiku`, `sonnet`, `opus`, `claude-*`) are read
as their tier by `normalize_model()`; never write them.

### Orphaned Process Visibility

When a daemon-executed goal fails before `assess_and_record` runs, no `WorkflowRunModel` is created. The activity view handles this by querying the process store for COMPLETE/FAILED processes with a `run_id` property but no metrics record, using the engine's `__task_output_*` process properties for task history.

## Related Documentation

- **[DESIGN.md](DESIGN.md)** - Original Java architecture and design patterns
- **[zebra-py/README.md](zebra-py/README.md)** - Python usage guide and YAML definition reference
- **[zebra-py/workflows.md](zebra-py/workflows.md)** - Workflow Control-Flow Patterns (43 patterns mapped)
- **[zebra-tasks/README.md](zebra-tasks/README.md)** - Task actions library documentation
- **[zebra-agent/README.md](zebra-agent/README.md)** - Agent framework overview

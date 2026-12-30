"""Web views for Zebra Agent UI using Django templates + HTMX.

This module provides async HTML views for the agent-focused web interface.
All URLs are simplified since this is an agent-only application:
- / -> Dashboard
- /run/ -> Run Goal
- /workflows/ -> Workflow Library
- /runs/ -> Run History
- /tasks/ -> Pending Human Tasks
"""

import asyncio
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.html import escape
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST
from zebra.forms import is_human_task
from zebra_agent.metrics import WorkflowRun
from zebra_tasks.agent.followup import load_previous_run_context

from zebra_agent_web.api import agent_engine, engine, manual_review
from zebra_agent_web.api.inbox import inbox_items
from zebra_agent_web.api.ownership import (
    Viewer,
    active_run_users,
    system_process_filter,
    viewer_for,
)
from zebra_agent_web.api.thoughts import recent_thoughts, thoughts_for_process

logger = logging.getLogger(__name__)

# Track active background tasks for status checks
_active_tasks: dict[str, asyncio.Task] = {}


def _identity_context() -> dict:
    """Return identity fields for template context (sync views only).

    From an async view use ``await goal_identity()`` instead — the ORM call
    here fails inside a running event loop and the result is blank (#151).
    """
    from zebra_agent_web.api.identity import goal_identity_sync

    return goal_identity_sync()


# =============================================================================
# First-run setup
# =============================================================================


@login_not_required
def setup_view(request):
    """First-run setup page — capture user display name."""
    from zebra_agent_web.api.identity import set_identity_sync

    if request.method == "POST":
        display_name = request.POST.get("display_name", "").strip()
        if display_name:
            set_identity_sync(display_name)
            return redirect(f"/auth/setup/?{urlencode({'username': display_name})}")
        return render(request, "pages/setup.html", {"error": "Please enter a display name."})

    return render(request, "pages/setup.html", {})


# =============================================================================
# Dashboard
# =============================================================================

RUNNING_ACTIVITIES_LIMIT = 10
NEEDS_YOU_LIMIT = 5


async def _running_activities(
    store, viewer: Viewer, limit: int = RUNNING_ACTIVITIES_LIMIT
) -> list[dict]:
    """Summarise currently-running goals for the dashboard (#126).

    Every RUNNING process (including sub-processes) is grouped under its
    top-level root process. For each root we report the goal, workflow,
    start time, cost so far, the tasks currently in flight across the whole
    process tree, and whether any of them is a human task awaiting input.

    Returns:
        One dict per running root process, oldest first, capped at ``limit``.
    """
    from zebra.core.models import TaskState

    running = await viewer.own(await store.get_running_processes())
    by_id = {p.id: p for p in running}

    def _root_id(process) -> str:
        seen = set()
        while process.parent_process_id in by_id and process.id not in seen:
            seen.add(process.id)
            process = by_id[process.parent_process_id]
        return process.id

    trees: dict[str, list] = {}
    for process in running:
        trees.setdefault(_root_id(process), []).append(process)

    # Only goals whose root is itself running and top-level are shown; a
    # running child of a non-running parent is stale state, not an activity.
    roots = sorted(
        (by_id[rid] for rid in trees if not by_id[rid].parent_process_id),
        key=lambda p: p.created_at,
    )[:limit]

    activities = []
    for root in roots:
        props = root.properties or {}
        tasks = []
        human_task_id = None
        for process in trees[root.id]:
            definition = await store.load_definition(process.definition_id)
            for task in await store.load_tasks_for_process(process.id):
                if task.state not in (TaskState.READY, TaskState.RUNNING):
                    continue
                task_def = definition.tasks.get(task.task_definition_id) if definition else None
                is_human = bool(
                    task_def and is_human_task(task_def) and task.state == TaskState.READY
                )
                if is_human and human_task_id is None:
                    human_task_id = task.id
                tasks.append(task_def.name if task_def else task.task_definition_id)

        goal = props.get("goal") or root.definition_id
        activities.append(
            {
                "process_id": root.id,
                "run_id": props.get("run_id"),
                "goal": goal[:80] + "..." if len(goal) > 80 else goal,
                "workflow_name": props.get("__workflow_name__") or root.definition_id,
                "started_at": root.created_at,
                "cost": float(props.get("__total_cost__") or 0.0),
                "current_tasks": list(dict.fromkeys(tasks)),
                "awaiting_human": human_task_id is not None,
                "human_task_id": human_task_id,
            }
        )
    return activities


def _budget_bars(status: dict) -> dict:
    """Widths (percent of the daily budget) for the dashboard spend bar (#162).

    ``spent_pct`` is today's spend; ``paced_pct`` is the paced allowance so far,
    drawn as a hatched band. ``over_pace`` is true once spend passes the allowance.
    """

    def _num(key: str) -> float:
        try:
            return float(status.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0

    daily = _num("daily_budget")
    spent, paced = _num("spent_today"), _num("paced_allowance")
    if daily <= 0:
        return {"spent_pct": 0.0, "paced_pct": 0.0, "over_pace": spent > paced}
    return {
        "spent_pct": round(min(100.0, max(0.0, spent / daily * 100)), 1),
        "paced_pct": round(min(100.0, max(0.0, paced / daily * 100)), 1),
        "over_pace": spent > paced,
    }


async def dashboard(request):
    """Agent dashboard with overview of workflows and recent activity."""
    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()
    metrics = agent_engine.get_metrics()

    workflows = await library.list_workflows()
    all_stats = await metrics.get_all_stats()
    recent_runs = await metrics.get_recent_runs(limit=10)

    # Calculate aggregate stats
    total_runs = sum(s.total_runs for s in all_stats)
    successful_runs = sum(s.successful_runs for s in all_stats)
    success_rate = successful_runs / total_runs if total_runs > 0 else 0
    continuation_rates = _continuation_rates(all_stats)

    # Budget status
    budget_status = None
    try:
        budget_manager = agent_engine.get_budget_manager()
        budget_status = await budget_manager.get_status()
        # Add queue depth
        from zebra.core.models import ProcessState

        from zebra_agent_web.api.engine import get_engine

        await engine.ensure_initialized()
        wf_engine = get_engine()
        created_processes = await wf_engine.store.get_processes_by_state(
            ProcessState.CREATED, exclude_children=True
        )
        budget_status["queue_depth"] = len(created_processes)
    except RuntimeError:
        pass  # Budget manager not initialized
    if budget_status:
        budget_status.update(_budget_bars(budget_status))

    # Trust by domain (F12) — read-only display of the current trust levels
    trust_levels = None
    if request.user.is_authenticated:
        try:
            trust_store = agent_engine.get_trust()
            levels = await trust_store.get_all_trust_levels(request.user.id)
            trust_levels = [
                {"domain": domain, "level": level.value} for domain, level in levels.items()
            ]
        except RuntimeError:
            pass  # Trust store not initialized

    # Running activities (#126) — goals currently executing, not just finished runs
    running_activities = []
    try:
        await engine.ensure_initialized()
        store = engine.get_store()
        running_activities = await _running_activities(store, await viewer_for(request.user, store))
    except Exception:
        logger.warning("Could not load running activities for dashboard", exc_info=True)

    # Needs you (#162): the head of the tasks inbox (#217)
    needs_you = []
    try:
        store = engine.get_store()
        needs_you = await inbox_items(store, await viewer_for(request.user, store))
    except Exception:
        logger.warning("Could not load the tasks inbox for dashboard", exc_info=True)

    # Zebra's voice layer (#161): recent recorded reasoning across runs
    on_my_mind = []
    try:
        on_my_mind = await recent_thoughts()
    except Exception:
        logger.warning("Could not load recent thoughts for dashboard", exc_info=True)

    context = {
        **_identity_context(),
        "on_my_mind": on_my_mind,
        "workflows_count": len(workflows),
        "total_runs": total_runs,
        "running_count": len(running_activities),
        "running_activities": running_activities,
        # Tasks waiting on a human lead the dashboard (#162, #217)
        "needs_you": needs_you[:NEEDS_YOU_LIMIT],
        "needs_you_more": max(0, len(needs_you) - NEEDS_YOU_LIMIT),
        "success_rate": f"{success_rate:.0%}",
        "budget": budget_status,
        "trust_levels": trust_levels,
        "recent_runs": [
            {
                "id": r.id,
                "workflow_name": r.workflow_name,
                "goal": r.goal[:80] + "..." if len(r.goal) > 80 else r.goal,
                "success": r.success,
                "started_at": r.started_at,
                "tokens_used": r.tokens_used,
            }
            for r in recent_runs
        ],
        "top_workflows": [
            {
                "name": w.name,
                "description": w.description[:60] + "..."
                if len(w.description) > 60
                else w.description,
                "use_count": w.use_count,
                "success_rate": f"{w.success_rate:.0%}" if w.use_count > 0 else "N/A",
                "continuation_rate": continuation_rates.get(w.name),
            }
            for w in workflows[:5]
        ],
    }

    return render(request, "pages/dashboard.html", context)


# =============================================================================
# Workflow Library
# =============================================================================


def _continuation_rates(all_stats) -> dict[str, str]:
    """Map workflow name → "N%" for workflows with at least one continued run (#137)."""
    return {
        s.workflow_name: f"{s.continuation_rate:.0%}" for s in all_stats if s.continued_runs > 0
    }


async def workflow_library(request):
    """List all workflows in the library."""
    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()

    workflows = await library.list_workflows()
    continuation_rates = _continuation_rates(await agent_engine.get_metrics().get_all_stats())

    workflows_data = [
        {
            "name": w.name,
            "description": w.description,
            "tags": w.tags,
            "version": w.version,
            "use_count": w.use_count,
            "success_rate": f"{w.success_rate:.0%}" if w.use_count > 0 else "N/A",
            "continuation_rate": continuation_rates.get(w.name),
            "supervised": bool((w.commons or {}).get("supervised")),  # #230
        }
        for w in workflows
    ]
    retired = [
        {
            "name": w.name,
            "description": w.description,
            "reason": w.retired.get("reason", ""),
            "retired_at": str(w.retired.get("retired_at", ""))[:10],
            "superseded_by": w.retired.get("superseded_by"),
            "use_count": w.use_count,
        }
        for w in await library.list_retired_workflows()
    ]

    context = {"workflows": workflows_data, "retired": retired}

    if request.headers.get("HX-Request"):
        return render(request, "partials/workflow_library_list.html", context)
    return render(request, "pages/workflow_library.html", context)


def _workflow_structure(library, workflow_name: str) -> dict:
    """Diagram and ordered steps for the workflow detail page (#162).

    Steps follow the routings breadth-first from the first task, so they read in
    roughly the order the workflow runs; unreachable tasks come last. Returns
    empty values (and logs) if the definition can't be loaded or drawn, so the
    page still shows its stats and YAML.
    """
    try:
        from zebra_agent_web.diagram import generate_workflow_svg

        definition = library.get_workflow(workflow_name)
        order: list[str] = []
        queue = [definition.first_task_id]
        while queue:
            task_id = queue.pop(0)
            if task_id in order or task_id not in definition.tasks:
                continue
            order.append(task_id)
            queue.extend(r.dest_task_id for r in definition.routings if r.source_task_id == task_id)
        order += [t for t in definition.tasks if t not in order]
        steps = [
            {
                "id": task_id,
                "name": definition.tasks[task_id].name or task_id,
                "action": definition.tasks[task_id].action,
                "human": is_human_task(definition.tasks[task_id]),
                "synchronized": definition.tasks[task_id].synchronized,
            }
            for task_id in order
        ]
        svg = generate_workflow_svg(definition)
        # Long workflows are unreadable when squeezed to the panel width; draw at
        # natural size and let the panel scroll sideways instead.
        size = re.search(r'viewBox="0 0 ([\d.]+) ', svg)
        if size:
            svg = svg.replace(
                'style="max-width: 100%; height: auto;"',
                f'width="{size.group(1)}" style="max-width: none; height: auto;"',
                1,
            )
        return {"diagram_svg": svg, "steps": steps}
    except Exception:
        logger.warning("Could not build structure for workflow %s", workflow_name, exc_info=True)
        return {"diagram_svg": None, "steps": []}


async def workflow_detail(request, workflow_name):
    """View a specific workflow's YAML and stats."""
    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()
    metrics = agent_engine.get_metrics()

    try:
        yaml_content = library.get_workflow_yaml(workflow_name)
        stats = await metrics.get_stats(workflow_name)
        workflows = await library.list_workflows()
        workflow_info = next((w for w in workflows if w.name == workflow_name), None)
        if workflow_info is None:
            retired = await library.list_retired_workflows()
            workflow_info = next((w for w in retired if w.name == workflow_name), None)
    except ValueError:
        return HttpResponse("Workflow not found", status=404)

    context = {
        "workflow_name": workflow_name,
        "retired": workflow_info.retired if workflow_info else None,
        **_workflow_structure(library, workflow_name),
        "yaml_content": yaml_content,
        "description": workflow_info.description if workflow_info else "",
        "tags": workflow_info.tags if workflow_info else [],
        "supervised": bool((getattr(workflow_info, "commons", None) or {}).get("supervised")),
        "stats": {
            "total_runs": stats.total_runs,
            "successful_runs": stats.successful_runs,
            "success_rate": f"{stats.success_rate:.0%}" if stats.total_runs > 0 else "N/A",
            "continued_runs": stats.continued_runs,
            "continuation_rate": f"{stats.continuation_rate:.0%}"
            if stats.total_runs > 0
            else "N/A",
            "avg_rating": f"{stats.avg_rating:.1f}" if stats.avg_rating else "N/A",
            "last_used": stats.last_used.strftime("%Y-%m-%d %H:%M") if stats.last_used else "Never",
        },
    }

    return render(request, "pages/workflow_detail.html", context)


async def workflow_genealogy(request, workflow_name):
    """The private genealogy of one workflow on this device (#238). Never published."""
    from zebra_agent.genealogy import build_genealogy

    from zebra_agent_web.api.genealogy_view import genealogy_context

    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()
    genealogy = await asyncio.to_thread(build_genealogy, library, workflow_name)
    if genealogy is None:
        return HttpResponse("Workflow not found", status=404)
    return render(request, "pages/workflow_genealogy.html", genealogy_context(genealogy))


@require_http_methods(["POST"])
async def workflow_create(request):
    """Create a new workflow from YAML."""
    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()

    yaml_content = request.POST.get("yaml_content", "")
    if not yaml_content.strip():
        return HttpResponse("YAML content required", status=400)

    try:
        workflow_name = library.add_workflow(yaml_content)

        if request.headers.get("HX-Request"):
            response = HttpResponse(status=204)
            response["HX-Redirect"] = f"/workflows/{workflow_name}/"
            return response
        return redirect("workflow_detail", workflow_name=workflow_name)
    except Exception as e:
        logger.exception("Failed to create workflow")
        return HttpResponse(f"Error: {escape(str(e))}", status=400)


@require_http_methods(["POST"])
async def workflow_retire(request, workflow_name):
    """Retire a workflow: hide it from selection, keep it restorable (#148)."""
    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()
    reason = request.POST.get("reason", "").strip() or "Retired from the web UI"
    try:
        await sync_to_async(library.retire)(workflow_name, reason)
    except ValueError as e:
        return HttpResponse(escape(str(e)), status=404)
    return _hx_redirect(request, "workflow_library")


@require_http_methods(["POST"])
async def workflow_restore(request, workflow_name):
    """Restore a retired workflow to the active library (#148)."""
    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()
    try:
        await sync_to_async(library.restore)(workflow_name)
    except ValueError as e:
        return HttpResponse(escape(str(e)), status=409)
    return _hx_redirect(request, "workflow_detail", workflow_name=workflow_name)


def _hx_redirect(request, view_name: str, **kwargs) -> HttpResponse:
    """Redirect, using HX-Redirect for HTMX requests."""
    if request.headers.get("HX-Request"):
        response = HttpResponse(status=204)
        response["HX-Redirect"] = reverse(view_name, kwargs=kwargs)
        return response
    return redirect(view_name, **kwargs)


@require_http_methods(["DELETE"])
async def workflow_delete(request, workflow_name):
    """Delete a workflow from the library."""
    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()

    try:
        import yaml

        # File operations need sync_to_async
        @sync_to_async
        def delete_workflow_file():
            for yaml_file in library.library_path.glob("*.yaml"):
                with open(yaml_file) as f:
                    data = yaml.safe_load(f)
                if data and data.get("name") == workflow_name:
                    yaml_file.unlink()
                    if workflow_name in library._cache:
                        del library._cache[workflow_name]
                    return True
            return False

        await delete_workflow_file()

        if request.headers.get("HX-Request"):
            response = HttpResponse(status=204)
            response["HX-Redirect"] = "/workflows/"
            return response
        return redirect("workflow_library")
    except Exception as e:
        logger.exception("Failed to delete workflow")
        return HttpResponse(f"Error: {escape(str(e))}", status=400)


# =============================================================================
# Run Goal
# =============================================================================


async def _own_run(request, run_id: str) -> WorkflowRun | None:
    """The run with this ID if it is the current user's (#370), else None."""
    await agent_engine.ensure_initialized()
    await engine.ensure_initialized()
    viewer = await viewer_for(request.user, engine.get_store())
    return await viewer.run(agent_engine.get_metrics(), run_id)


async def _completed_run(request, run_id: str | None) -> WorkflowRun | None:
    """Return the current user's completed run with this ID, or None (F116)."""
    run_id = (run_id or "").strip()
    if not run_id:
        return None
    run = await _own_run(request, run_id)
    if run is None or run.completed_at is None:
        return None
    return run


async def _previous_run_context(request, run_id: str | None) -> dict | None:
    """Build the previous_run_context property for a follow-up goal (F116/F134).

    Includes task-level progress and a compact continuation-chain summary. None unless
    the run is a completed run of the current user's.
    """
    await agent_engine.ensure_initialized()
    if await _completed_run(request, run_id) is None:
        return None
    return await load_previous_run_context(agent_engine.get_metrics(), run_id)


async def _run_chain(metrics, run: WorkflowRun) -> list[dict[str, Any]]:
    """Return the continuation chain through *run* for display (F134).

    Ancestors come from ``get_run_chain``; continuations of *run* (and theirs)
    are found among runs started since *run*. Returns [] when *run* is not
    part of a chain.
    """
    try:
        chain = await metrics.get_run_chain(run.id)
        later = await metrics.get_continuations_since(run.started_at)
    except Exception:
        logger.debug("Could not load continuation chain for run %s", run.id, exc_info=True)
        return []
    known = {r.id for r in chain}
    frontier = {run.id}
    descendants: list[WorkflowRun] = []
    while frontier:
        children = [r for r in later if r.extends_run_id in frontier and r.id not in known]
        known.update(r.id for r in children)
        descendants.extend(children)
        frontier = {r.id for r in children}
    chain = chain + sorted(descendants, key=lambda r: r.started_at)
    if len(chain) < 2:
        return []
    return [
        {
            "id": r.id,
            "position": i,
            "workflow_name": r.workflow_name,
            "success": r.success,
            "started_at": r.started_at,
            "is_current": r.id == run.id,
            "comment": r.continuation_comment,
            "decision": r.continuation_decision,
            "rationale": r.continuation_rationale,
        }
        for i, r in enumerate(chain)
    ]


async def _goal_project(
    request, project_id: str | None, previous_run_id: str | None
) -> tuple[str | None, HttpResponse | None]:
    """The project a submitted goal runs in, or the response refusing it (#361)."""
    from zebra_agent_web.api.goals import PROJECT_REFUSALS, goal_project

    user_id = request.user.id if request.user.is_authenticated else None
    try:
        projects = agent_engine.get_projects()
        return await goal_project(projects, user_id, project_id, previous_run_id), None
    except PROJECT_REFUSALS as e:
        return None, _project_refusal(e)


def _project_refusal(error: Exception) -> HttpResponse:
    """404 for a project that is not the user's, 409 for one that takes no goals (#361)."""
    from zebra_agent_web.api.goals import project_refusal_message, project_refusal_status

    return HttpResponse(
        escape(project_refusal_message(error)), status=project_refusal_status(error)
    )


def _queued_html(process_id: str, priority: int, deadline: str | None) -> str:
    """Success partial shown after a goal is queued for the daemon.

    ``deadline`` comes straight from the form, so it is escaped (#288).
    """
    deadline_html = f" | Deadline: {escape(deadline)}" if deadline else ""
    return (
        f'<div class="bg-ok/15 border border-ok/40 rounded-lg p-6 text-center">'
        f'<svg class="mx-auto h-10 w-10 text-ok mb-3" fill="none"'
        f' viewBox="0 0 24 24" stroke="currentColor">'
        f'<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2"'
        f' d="M5 13l4 4L19 7" />'
        f"</svg>"
        f'<h3 class="text-lg font-semibold text-ok">Goal Queued</h3>'
        f'<p class="text-sm text-gray-400 mt-1">Priority {priority}'
        f"{deadline_html}</p>"
        f'<p class="text-xs text-gray-500 mt-2">Process ID: {escape(process_id[:12])}... '
        f"The budget daemon will start this goal when budget allows.</p>"
        f'<a href="/activity/" class="inline-block mt-3 text-ink'
        f' hover:underline text-sm">View Activity</a>'
        f"</div>"
    )


async def run_goal_form(request):
    """Display the form to run a goal."""
    await agent_engine.ensure_initialized()
    metrics = agent_engine.get_metrics()

    recent_runs = await metrics.get_completed_runs(limit=10)

    # "Extend" links can point at runs older than the recent list — look them up directly
    extend_from_run = await _completed_run(request, request.GET.get("extend_from"))
    if extend_from_run and all(r.id != extend_from_run.id for r in recent_runs):
        recent_runs = [extend_from_run, *recent_runs]

    context = {
        "recent_runs": recent_runs,
        "extend_from_run": extend_from_run,
    }

    return render(request, "pages/run_goal.html", context)


def _format_output(output):
    """Format output for display.

    Workflows with `result_key` set will have their output already as a plain
    string. For any remaining dict/list values (legacy runs or workflows without
    result_key) fall back to a JSON dump.

    For string output, tries to parse it as JSON first (runs store JSON),
    then falls back to the raw string.
    """
    import json

    if output is None:
        return ""

    # Normalise: if we received a string, try to parse it as JSON
    if isinstance(output, str):
        try:
            parsed = json.loads(output)
            if isinstance(parsed, (dict, list)):
                output = parsed
            else:
                return output  # plain string after JSON parse → return as-is
        except (json.JSONDecodeError, ValueError):
            return output  # plain/repr string → return as-is

    if isinstance(output, (dict, list)):
        return json.dumps(output, indent=2, ensure_ascii=False)

    return str(output)


@require_http_methods(["POST"])
async def run_goal_execute(request):
    """Start goal execution in background and return processing UI immediately.

    The actual workflow execution happens in a background task, with progress
    updates streamed via WebSocket to the client.
    """
    goal = request.POST.get("goal", "").strip()
    if not goal:
        return HttpResponse("Goal is required", status=400)

    # Resolve optional model selection
    from zebra_tasks.llm.models import normalize_model

    model_name = request.POST.get("model", "").strip() or None
    resolved_model = normalize_model(model_name) if model_name else None

    # Generate run ID upfront so client can connect to WebSocket
    run_id = str(uuid.uuid4())

    user_id = request.user.id if request.user.is_authenticated else None

    previous_run_id = request.POST.get("previous_run_id")
    previous_run_context = await _previous_run_context(request, previous_run_id)
    project_id, refused = await _goal_project(
        request, request.POST.get("project_id"), previous_run_id
    )
    if refused:
        return refused

    from zebra_agent_web.api.identity import goal_identity

    # Start background task for goal execution
    task = asyncio.create_task(
        _execute_goal_background(
            run_id,
            goal,
            model=resolved_model,
            user_id=user_id,
            identity=await goal_identity(),
            previous_run_context=previous_run_context,
            project_id=project_id,
        )
    )
    _track_run(run_id, user_id, task)

    # Return processing UI immediately
    context = {"run_id": run_id, "goal": goal}

    if request.headers.get("HX-Request"):
        return render(request, "partials/goal_processing.html", context)
    return render(request, "pages/goal_processing.html", context)


@require_http_methods(["POST"])
async def run_continue(request, run_id):
    """Continue a finished run with a progress comment (F134).

    POST fields: ``comment`` (required — where it got to / what next),
    ``mode`` (``now`` runs immediately, ``queue`` hands it to the daemon),
    optional ``model`` and ``priority``. Works for successful and failed runs.
    The continuation keeps the original goal text; the comment, task-level
    progress and chain summary travel in process properties.
    """
    # Resolve the run before validating input so another user's run is a 404
    # either way, rather than leaking its existence through a 400.
    previous_run = await _completed_run(request, run_id)
    previous_run_context = await _previous_run_context(request, run_id) if previous_run else None
    if previous_run is None or previous_run_context is None:
        return HttpResponse("Run not found or still in progress", status=404)

    comment = request.POST.get("comment", "").strip()
    if not comment:
        return HttpResponse("A comment on where it got to is required", status=400)
    goal = previous_run.goal
    project_id, refused = await _goal_project(request, None, run_id)
    if refused:
        return refused

    model_name = request.POST.get("model", "").strip() or None
    user_id = request.user.id if request.user.is_authenticated else None

    from zebra_agent_web.api.identity import goal_identity

    identity = await goal_identity()

    if request.POST.get("mode", "now") == "queue":
        try:
            priority = max(1, min(5, int(request.POST.get("priority", "3"))))
        except (TypeError, ValueError):
            priority = 3

        from zebra_agent_web.api.goals import PROJECT_REFUSALS, queue_goal

        try:
            process = await queue_goal(
                goal,
                model=model_name,
                priority=priority,
                user_id=user_id,
                identity=identity,
                previous_run_context=previous_run_context,
                continuation_comment=comment,
                project_id=project_id,
            )
        except PROJECT_REFUSALS as e:
            return _project_refusal(e)
        except Exception:
            logger.exception("Failed to queue continuation of run %s", run_id)
            return HttpResponse("Failed to queue continuation; see the server log", status=500)
        return HttpResponse(_queued_html(process.id, priority, None))

    from zebra_tasks.llm.models import normalize_model

    new_run_id = str(uuid.uuid4())
    task = asyncio.create_task(
        _execute_goal_background(
            new_run_id,
            goal,
            model=normalize_model(model_name) if model_name else None,
            user_id=user_id,
            identity=identity,
            previous_run_context=previous_run_context,
            continuation_comment=comment,
            project_id=project_id,
        )
    )
    _track_run(new_run_id, user_id, task)

    context = {"run_id": new_run_id, "goal": goal}
    if request.headers.get("HX-Request"):
        return render(request, "partials/goal_processing.html", context)
    return render(request, "pages/goal_processing.html", context)


async def values_profile_wizard(request):
    """Start the values-profile wizard for the current user.

    Auth-required. Looks up the user's existing values profile (if any) and
    starts a new process running the values_profile_wizard.yaml workflow,
    in either capture mode (no profile yet) or edit mode (existing profile,
    pre-populated). Redirects to the first pending human task.

    F18 / REQ-ETH-002.
    """
    if not request.user.is_authenticated:
        return redirect("setup")

    await agent_engine.ensure_initialized()
    await engine.ensure_initialized()

    from zebra_agent_web.api.engine import get_engine

    library = agent_engine.get_library()
    profile_store = agent_engine.get_profile()
    wf_engine = get_engine()

    try:
        definition = library.get_workflow("Values Profile Wizard")
    except ValueError:
        logger.exception("Cannot load Values Profile Wizard workflow")
        return HttpResponse("Cannot load Values Profile Wizard workflow", status=500)

    user_id = request.user.id
    current = await profile_store.get_current(user_id=user_id)

    properties: dict[str, Any] = {
        "user_id": user_id,
        "__user_id__": user_id,
        "__started_at__": datetime.now(UTC).isoformat(),
    }
    if current is not None:
        properties["existing_profile_version_id"] = current.id

    try:
        process = await wf_engine.create_process(definition, properties=properties)
        await wf_engine.start_process(process.id)
    except Exception:
        logger.exception("Failed to start values-profile wizard")
        return HttpResponse("Failed to start values-profile wizard; see the server log", status=500)

    # Redirect to the first pending human task.
    pending = await wf_engine.get_pending_tasks(process.id)
    if pending:
        return redirect("human_task_form", task_id=pending[0].id)

    # No pending task — wizard already finished (shouldn't happen on fresh start,
    # but if it does, send the user back to the dashboard).
    logger.warning(
        "Values-profile wizard completed without a pending task (process %s)", process.id
    )
    return redirect("dashboard")


@require_http_methods(["POST"])
async def run_goal_queue(request):
    """Queue a goal for budget-managed execution via the daemon.

    Creates an Agent Main Loop process in CREATED state with priority/deadline
    properties. The daemon will pick it up when budget allows.
    """
    goal = request.POST.get("goal", "").strip()
    if not goal:
        return HttpResponse("Goal is required", status=400)

    model_name = request.POST.get("model", "").strip() or None

    priority = request.POST.get("priority", "3").strip()
    try:
        priority = max(1, min(5, int(priority)))
    except (TypeError, ValueError):
        priority = 3

    deadline = request.POST.get("deadline", "").strip()
    # Convert HTML datetime-local (YYYY-MM-DDTHH:MM) to ISO format with timezone
    if deadline:
        deadline = deadline.replace("T", "T") + ":00Z" if "Z" not in deadline else deadline

    previous_run_id = request.POST.get("previous_run_id")
    previous_run_context = await _previous_run_context(request, previous_run_id)
    project_id, refused = await _goal_project(
        request, request.POST.get("project_id"), previous_run_id
    )
    if refused:
        return refused

    from zebra_agent_web.api.goals import PROJECT_REFUSALS, queue_goal
    from zebra_agent_web.api.identity import goal_identity

    try:
        process = await queue_goal(
            goal,
            model=model_name,
            priority=priority,
            deadline=deadline or None,
            user_id=request.user.id if request.user.is_authenticated else None,
            identity=await goal_identity(),
            previous_run_context=previous_run_context,
            project_id=project_id,
        )
    except PROJECT_REFUSALS as e:
        return _project_refusal(e)
    except ValueError:
        logger.exception("Cannot load Agent Main Loop workflow")
        return HttpResponse("Cannot load Agent Main Loop workflow", status=500)
    except Exception:
        logger.exception("Failed to queue goal")
        return HttpResponse("Failed to queue goal; see the server log", status=500)

    return HttpResponse(_queued_html(process.id, priority, deadline))


async def _execute_goal_background(
    run_id: str,
    goal: str,
    model: str | None = None,
    user_id: int | None = None,
    identity: dict | None = None,
    previous_run_context: dict | None = None,
    continuation_comment: str | None = None,
    project_id: str | None = None,
) -> None:
    """Execute goal in background, sending progress via WebSocket channel layer.

    This function runs as an asyncio task, independent of the HTTP request.
    Progress updates are sent to the channel group for the run_id, where
    connected WebSocket clients receive them. ``user_id`` / ``identity`` are
    stamped onto the process (``__user_id__`` etc.) so user-scoped steps such
    as consult_knowledge see the submitter (#151).
    """
    channel_layer = get_channel_layer()
    group_name = f"goal_{run_id}"

    async def progress_callback(event: str, data: dict[str, Any]) -> None:
        """Send progress update to WebSocket clients."""
        await channel_layer.group_send(
            group_name,
            {
                "type": "goal.progress",
                "data": {"event": event, "run_id": run_id, **data},
            },
        )

    try:
        await agent_engine.ensure_initialized()
        agent_loop = agent_engine.get_agent_loop()

        result = await agent_loop.process_goal(
            goal,
            progress_callback=progress_callback,
            run_id=run_id,
            model=model,
            user_id=user_id,
            identity=identity,
            previous_run_context=previous_run_context,
            continuation_comment=continuation_comment,
            project_id=project_id,
        )

        # Send completion event. A goal parked on a human task already emitted
        # human_task_pending (with the form link) — it hasn't failed (#141).
        if result.awaiting_input:
            pass
        elif result.success:
            await progress_callback(
                "completed",
                {
                    "workflow_name": result.workflow_name,
                    "success": True,
                    "output": _format_output(result.output),
                    "tokens_used": result.tokens_used,
                    "created_new_workflow": result.created_new_workflow,
                },
            )
        else:
            await progress_callback(
                "failed",
                {
                    "workflow_name": result.workflow_name,
                    "error": result.error,
                },
            )

    except Exception as e:
        logger.exception(f"Background goal execution failed for {run_id}")
        await progress_callback("failed", {"error": str(e)})


def _track_run(run_id: str, user_id: int | None, task: asyncio.Task) -> None:
    """Remember a goal's background task, and whose it is, until it ends."""
    _active_tasks[run_id] = task
    active_run_users[run_id] = user_id

    def _forget(_task: asyncio.Task) -> None:
        _active_tasks.pop(run_id, None)
        active_run_users.pop(run_id, None)

    task.add_done_callback(_forget)


def _resolve_task_inputs(
    task_properties: dict[str, Any],
    process_properties: dict[str, Any],
) -> dict[str, Any]:
    """Resolve {{template}} vars in task properties for display.

    Lightweight version of ExecutionContext.resolve_template() that operates
    on a plain dict. Used to show resolved input values on the run detail page.
    """
    import re

    skip_keys = {"output_key"}

    def _dig(obj: object, parts: list[str]) -> object:
        for part in parts:
            if isinstance(obj, dict):
                obj = obj.get(part)
            else:
                return None
        return obj

    def _resolve_value(template: str) -> str:
        def replace_var(match: re.Match) -> str:
            var = match.group(1)
            if "." in var:
                parts = var.split(".")
                root, rest = parts[0], parts[1:]
                # Legacy: {{task_id.output}} → __task_output_task_id
                if len(rest) == 1 and rest[0] == "output":
                    output = process_properties.get(f"__task_output_{root}")
                    if output is not None:
                        return str(output)
                # Dict navigation: {{prop.key.subkey}}
                prop_value = process_properties.get(root)
                if prop_value is not None:
                    result = _dig(prop_value, rest)
                    if result is not None:
                        return str(result)
                return str(process_properties.get(var, match.group(0)))
            return str(process_properties.get(var, match.group(0)))

        return re.sub(r"\{\{(\w+(?:\.\w+)*)\}\}", replace_var, template)

    resolved = {}
    for key, value in task_properties.items():
        if key in skip_keys:
            continue
        if isinstance(value, str) and "{{" in value:
            resolved[key] = _resolve_value(value)
        else:
            resolved[key] = value
    return resolved


async def _build_parent_flow_context(
    run_id: str,
    store,
    library,
    viewer: Viewer,
) -> dict | None:
    """Build context for the parent Agent Main Loop orchestration flow.

    Finds the parent process for a run, generates a diagram from its
    __task_output_* properties, and resolves task inputs for display.

    Returns None if the parent process or definition is not found.
    """
    from zebra.core.models import ProcessState

    # Find the parent (root) process with this run_id.
    # Don't use exclude_children=True because the DB may store empty string
    # instead of NULL for parent_process_id on root processes.
    parent_process = None
    for state in (
        ProcessState.RUNNING,
        ProcessState.COMPLETE,
        ProcessState.FAILED,
        ProcessState.CREATED,
    ):
        try:
            procs = await store.get_processes_by_state(state)
            for proc in procs:
                props = proc.properties or {}
                if (
                    props.get("run_id") == run_id
                    and not proc.parent_process_id
                    and await viewer.owns(proc)
                ):
                    parent_process = proc
                    break
        except Exception:
            continue
        if parent_process:
            break

    if not parent_process:
        return None

    # Load the Agent Main Loop definition
    try:
        parent_def = library.get_workflow("Agent Main Loop")
    except (ValueError, KeyError):
        return None

    parent_props = parent_process.properties or {}

    # Build synthetic TaskExecution records from __task_output_* keys
    from zebra_agent.metrics import TaskExecution

    completed_task_ids = set()
    for key in parent_props:
        if key.startswith("__task_output_"):
            task_id = key[len("__task_output_") :]
            if task_id in parent_def.tasks:
                completed_task_ids.add(task_id)

    # Determine execution order from completed tasks
    # Walk the routing graph in definition order to assign order numbers
    order = 1
    ordered_tasks: dict[str, int] = {}
    visited = set()

    def _walk_order(task_id: str):
        nonlocal order
        if task_id in visited or task_id not in parent_def.tasks:
            return
        visited.add(task_id)
        if task_id in completed_task_ids:
            ordered_tasks[task_id] = order
            order += 1
        # Follow outgoing routes
        for routing in parent_def.routings:
            if routing.source_task_id == task_id:
                _walk_order(routing.dest_task_id)

    if parent_def.first_task_id:
        _walk_order(parent_def.first_task_id)

    # Also catch any completed tasks not reached by routing walk
    for tid in completed_task_ids:
        if tid not in ordered_tasks:
            ordered_tasks[tid] = order
            order += 1

    synthetic_executions = []
    for task_id in parent_def.tasks:
        if task_id in ordered_tasks:
            task_def = parent_def.tasks[task_id]
            synthetic_executions.append(
                TaskExecution(
                    id=f"synthetic-{task_id}",
                    run_id=run_id,
                    task_definition_id=task_id,
                    task_name=task_def.name or task_id,
                    execution_order=ordered_tasks[task_id],
                    state="complete",
                    started_at=parent_process.created_at,
                )
            )

    # Also mark the current process state for running tasks
    if parent_process.state.value == "running":
        # Find tasks that are in-progress (in definition but not completed)
        for task_id in parent_def.tasks:
            if task_id not in completed_task_ids and task_id not in ordered_tasks:
                # Check if this task could be the currently running one
                # by seeing if all its predecessors are complete
                predecessors_complete = True
                for routing in parent_def.routings:
                    if routing.dest_task_id == task_id:
                        if routing.source_task_id not in completed_task_ids:
                            predecessors_complete = False
                            break
                if (
                    predecessors_complete
                    and task_id == parent_def.first_task_id
                    or (
                        predecessors_complete
                        and any(
                            r.source_task_id in completed_task_ids
                            for r in parent_def.routings
                            if r.dest_task_id == task_id
                        )
                    )
                ):
                    task_def = parent_def.tasks[task_id]
                    synthetic_executions.append(
                        TaskExecution(
                            id=f"synthetic-{task_id}",
                            run_id=run_id,
                            task_definition_id=task_id,
                            task_name=task_def.name or task_id,
                            execution_order=order,
                            state="running",
                            started_at=parent_process.created_at,
                        )
                    )

    # Generate SVG with prefix
    from zebra_agent_web.diagram import generate_workflow_svg

    parent_svg = generate_workflow_svg(parent_def, synthetic_executions, task_id_prefix="parent-")

    # Build task panels with resolved inputs and outputs
    task_panels = []
    for task_id, task_def in parent_def.tasks.items():
        task_output = parent_props.get(f"__task_output_{task_id}")
        resolved_inputs = _resolve_task_inputs(task_def.properties, parent_props)
        state = "complete" if task_id in completed_task_ids else "not_executed"

        task_panels.append(
            {
                "task_id": task_id,
                "task_name": task_def.name or task_id,
                "execution_order": ordered_tasks.get(task_id),
                "state": state,
                "resolved_inputs": resolved_inputs,
                "output": _format_output(task_output) if task_output else None,
            }
        )

    # Sort panels by execution order (completed first, then unexecuted)
    task_panels.sort(key=lambda p: (p["execution_order"] or 999, p["task_id"]))

    return {
        "workflow_name": parent_def.name,
        "svg": parent_svg,
        "task_panels": task_panels,
        "planning_concerns": _extract_planning_concerns(parent_props),
        "ethics_outcome": _extract_ethics_outcome(parent_props),
        # Zebra's recorded reasoning, in step order (#161)
        "thoughts": thoughts_for_process(parent_props),
    }


def _extract_planning_concerns(parent_props: dict) -> dict | None:
    """Pull proactive planning concerns (F21) from the parent process properties.

    The ``flag_concerns`` task stores its result both under ``planning_concerns``
    and the engine's ``__task_output_flag_concerns`` key. Returns a dict with a
    non-empty ``concerns`` list, or None when nothing was flagged.
    """
    result = parent_props.get("planning_concerns") or parent_props.get(
        "__task_output_flag_concerns"
    )
    if not isinstance(result, dict):
        return None
    concerns = result.get("concerns") or []
    if not concerns:
        return None
    return {"concerns": concerns, "summary": result.get("summary", "")}


def _extract_ethics_outcome(parent_props: dict) -> dict | None:
    """Pull the ethics outcome (#143) from the parent process properties.

    Returns ``{"rejection": {...}}`` when an ethics gate rejected the goal (set by
    ``record_ethics_rejection``), ``{"review": {...}}`` with the post-execution review
    once ``record_ethics_review`` has normalised it, or None when neither exists.
    """
    rejection = parent_props.get("ethics_rejection")
    if isinstance(rejection, dict):
        return {"rejection": rejection}
    review = parent_props.get("ethics_post_assessment")
    if isinstance(review, dict) and "ethical" in review:
        return {"review": review}
    return None


async def _run_detail_pending_fallback(request, run_id: str):
    """Render a status page for a run whose metrics record doesn't exist yet.

    This handles *any* process lifecycle state where ``assess_and_record`` has
    not (yet) created a ``WorkflowRunModel``:

    * **CREATED** — goal is queued, waiting for the daemon.
    * **RUNNING** — goal is being executed.
    * **COMPLETE / FAILED** — execution finished but ``assess_and_record``
      never ran (e.g. the workflow crashed early).  The process's own
      ``__task_output_*`` properties contain the task history.
    """
    await engine.ensure_initialized()
    from zebra.core.models import ProcessState

    from zebra_agent_web.api.engine import get_engine

    wf_engine = get_engine()
    viewer = await viewer_for(request.user, wf_engine.store)

    # Search across all lifecycle states for a process with this run_id.
    # Don't use exclude_children=True because the DB may store empty string
    # instead of NULL for parent_process_id on root processes.
    process_match = None
    match_state = None
    for state in (
        ProcessState.CREATED,
        ProcessState.RUNNING,
        ProcessState.COMPLETE,
        ProcessState.FAILED,
    ):
        processes = await wf_engine.store.get_processes_by_state(state)
        for proc in processes:
            if (
                (proc.properties or {}).get("run_id") == run_id
                and not proc.parent_process_id
                and await viewer.owns(proc)
            ):
                process_match = proc
                match_state = state
                break
        if process_match:
            break

    if not process_match:
        return HttpResponse("Run not found", status=404)

    props = process_match.properties or {}
    is_queued = match_state == ProcessState.CREATED
    is_running = match_state == ProcessState.RUNNING
    is_complete = match_state == ProcessState.COMPLETE
    is_failed = match_state == ProcessState.FAILED

    # Derive a human-readable state label.
    state_labels = {
        ProcessState.CREATED: "Queued",
        ProcessState.RUNNING: "Running",
        ProcessState.COMPLETE: "Completed",
        ProcessState.FAILED: "Failed",
    }
    state_label = state_labels.get(match_state, str(match_state))

    # For completed/failed processes, extract task history from properties.
    task_outputs = []
    if is_complete or is_failed:
        # __task_output_{task_def_id} keys hold each task's output.
        for key, value in sorted(props.items()):
            if key.startswith("__task_output_"):
                task_def_id = key[len("__task_output_") :]
                task_outputs.append(
                    {
                        "task_definition_id": task_def_id,
                        "output": value,
                    }
                )

    # If we're here, assess_and_record never ran — so the workflow didn't
    # complete its full lifecycle.  Mark as not-successful.
    error = props.get("__error__")
    rejection = props.get("ethics_rejection")
    if not error and isinstance(rejection, dict):
        from zebra_tasks.agent.record_ethics_rejection import format_ethics_rejection

        error = format_ethics_rejection(rejection)
    success = False

    # Build parent orchestration flow context
    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()
    parent_flow = None
    try:
        parent_flow = await _build_parent_flow_context(run_id, wf_engine.store, library, viewer)
    except Exception:
        logger.debug("Could not build parent flow for run %s", run_id, exc_info=True)

    context = {
        "run_id": run_id,
        "process_id": process_match.id,
        "goal": props.get("goal", ""),
        "is_queued": is_queued,
        "is_running": is_running,
        "is_complete": is_complete,
        "is_failed": is_failed,
        "success": success,
        "state_label": state_label,
        "priority": props.get("priority", 3),
        "deadline": props.get("deadline"),
        "model": props.get("__llm_model__"),
        "started_at": process_match.created_at,
        "completed_at": process_match.completed_at,
        "tokens_used": props.get("__total_tokens__", 0),
        "cost": props.get("__total_cost__", 0.0),
        "error": error,
        "task_outputs": task_outputs,
        "parent_flow": parent_flow,
        "planning_concerns": parent_flow.get("planning_concerns") if parent_flow else None,
        "ethics_outcome": parent_flow.get("ethics_outcome") if parent_flow else None,
        "review_tasks": await _review_tasks_for_run(wf_engine.store, viewer, run_id),
    }
    return render(request, "pages/run_pending.html", context)


async def run_context_partial(request, run_id):
    """Return a small preview snippet for a completed run (HTMX partial)."""
    run = await _completed_run(request, run_id)
    if run is None:
        return HttpResponse("", status=404)
    return render(request, "partials/run_context_preview.html", {"run": run})


async def run_detail(request, run_id):
    """View details of a specific run.

    If the metrics record doesn't exist yet (goal is queued or still running),
    fall back to the process store and render a "pending" status page instead
    of a bare 404.
    """
    await agent_engine.ensure_initialized()
    await engine.ensure_initialized()
    metrics = agent_engine.get_metrics()
    library = agent_engine.get_library()
    store = engine.get_store()
    viewer = await viewer_for(request.user, store)

    run = await viewer.run(metrics, run_id)
    if not run:
        # No metrics record yet — check if there's a process with this run_id
        # that is still queued (CREATED) or running (RUNNING).
        return await _run_detail_pending_fallback(request, run_id)

    # Load task executions for this run
    task_executions = await metrics.get_task_executions(run_id)

    # Load workflow definition for diagram
    workflow_svg = None
    workflow_definition = None
    if run.workflow_name:
        try:
            workflow_definition = library.get_workflow(run.workflow_name)

            # Generate SVG diagram
            from zebra_agent_web.diagram import generate_workflow_svg

            workflow_svg = generate_workflow_svg(workflow_definition, task_executions)
        except ValueError:
            # Workflow not found in library (may have been deleted)
            pass

    # Build parent orchestration flow context
    parent_flow = None
    try:
        parent_flow = await _build_parent_flow_context(run_id, store, library, viewer)
    except Exception:
        logger.debug("Could not build parent flow for run %s", run_id, exc_info=True)

    # Try to load child process properties for resolving task inputs
    child_process_props: dict[str, Any] = {}
    if parent_flow:
        try:
            from zebra.core.models import ProcessState

            for state in (ProcessState.RUNNING, ProcessState.COMPLETE, ProcessState.FAILED):
                procs = await store.get_processes_by_state(state, exclude_children=False)
                for proc in procs:
                    p = proc.properties or {}
                    if (
                        p.get("run_id") == run_id
                        and proc.parent_process_id
                        and await viewer.owns(proc)
                    ):
                        child_process_props = p
                        break
                if child_process_props:
                    break
        except Exception:
            logger.debug("Could not load child process for run %s", run_id, exc_info=True)

    # Format task executions for template
    formatted_executions = []
    for exec in task_executions:
        # Get task definition properties if available
        task_props = {}
        resolved_inputs: dict[str, Any] = {}
        if workflow_definition and exec.task_definition_id in workflow_definition.tasks:
            task_def = workflow_definition.tasks[exec.task_definition_id]
            task_props = task_def.properties
            if child_process_props:
                resolved_inputs = _resolve_task_inputs(task_props, child_process_props)

        # Calculate duration
        duration = None
        if exec.started_at and exec.completed_at:
            delta = exec.completed_at - exec.started_at
            duration = f"{delta.total_seconds():.2f}s"

        formatted_executions.append(
            {
                "id": exec.id,
                "task_id": exec.task_definition_id,
                "task_name": exec.task_name,
                "execution_order": exec.execution_order,
                "state": exec.state,
                "started_at": exec.started_at,
                "completed_at": exec.completed_at,
                "duration": duration,
                "output": _format_output(exec.output),
                "error": exec.error,
                "properties": task_props,
                "resolved_inputs": resolved_inputs,
            }
        )

    context = {
        "run": {
            "id": run.id,
            "workflow_name": run.workflow_name,
            "goal": run.goal,
            "success": run.success,
            "output": _format_output(run.output),
            "error": run.error,
            "tokens_used": run.tokens_used,
            "cost": run.cost,
            "input_tokens": run.input_tokens,
            "output_tokens": run.output_tokens,
            "user_rating": run.user_rating,
            "started_at": run.started_at,
            "completed_at": run.completed_at,
            "model": run.model,
            "extends_run_id": run.extends_run_id,
            "continuation_comment": run.continuation_comment,
            "continuation_decision": run.continuation_decision,
            "continuation_rationale": run.continuation_rationale,
        },
        "run_chain": await _run_chain(metrics, run),
        "workflow_svg": workflow_svg,
        "task_executions": formatted_executions,
        "parent_flow": parent_flow,
        "planning_concerns": parent_flow.get("planning_concerns") if parent_flow else None,
        "ethics_outcome": parent_flow.get("ethics_outcome") if parent_flow else None,
        "review_tasks": await _review_tasks_for_run(store, viewer, run_id),
    }

    return render(request, "pages/run_detail.html", context)


@require_http_methods(["POST"])
async def run_rate(request, run_id):
    """Rate a run."""
    if await _own_run(request, run_id) is None:
        return HttpResponse("Run not found", status=404)
    agent_loop = agent_engine.get_agent_loop()

    rating = request.POST.get("rating")
    if not rating:
        return HttpResponse("Rating is required", status=400)

    try:
        rating = int(rating)
        await agent_loop.record_rating(run_id, rating)

        if request.headers.get("HX-Request"):
            return HttpResponse(f'<span class="text-ok">Rated {rating}/5</span>')
        return redirect("run_detail", run_id=run_id)
    except ValueError:
        return HttpResponse("Invalid rating", status=400)
    except Exception as e:
        logger.exception("Failed to rate run")
        return HttpResponse(f"Error: {escape(str(e))}", status=400)


@require_http_methods(["POST"])
async def run_feedback(request, run_id):
    """Save free-text feedback for a run into workflow memory."""
    if await _own_run(request, run_id) is None:
        return HttpResponse("Run not found", status=404)
    agent_loop = agent_engine.get_agent_loop()

    feedback = request.POST.get("feedback", "").strip()
    if not feedback:
        return HttpResponse("Feedback is required", status=400)

    try:
        found = await agent_loop.record_feedback(run_id, feedback)
        if request.headers.get("HX-Request"):
            if found:
                return HttpResponse(
                    '<span class="text-ok">Feedback saved — it will be '
                    "used to improve future runs of this workflow.</span>"
                )
            return HttpResponse(
                '<span class="text-needs">Feedback saved, but no matching '
                "memory entry was found (the run may still be processing).</span>"
            )
        return redirect("run_detail", run_id=run_id)
    except Exception as e:
        logger.exception("Failed to save feedback for run %s", run_id)
        return HttpResponse(f"Error: {escape(str(e))}", status=400)


# =============================================================================
# Manual review of tasks flagged by recovery (#130)
# =============================================================================


async def _review_tasks_for_run(store, viewer: Viewer, run_id: str) -> list[dict]:
    """Tasks of *run_id* awaiting manual review; empty on any store error."""
    try:
        return await manual_review.own_review_tasks(store, viewer, run_id=run_id)
    except Exception:
        logger.debug("Could not load review tasks for run %s", run_id, exc_info=True)
        return []


def _review_response(request, message: str, css: str, status: int = 200) -> HttpResponse:
    if request.headers.get("HX-Request") or status != 200:
        return HttpResponse(f'<span class="text-xs {css}">{escape(message)}</span>', status=status)
    return redirect("activity")


async def _review_action(request, store, task_id: str, action) -> HttpResponse | None:
    """Run *action* on the user's own task; map errors to a response (None on success)."""
    from zebra.core.exceptions import InvalidStateTransitionError, TaskNotFoundError

    viewer = await viewer_for(request.user, store)
    try:
        await manual_review.check_own_task(viewer, task_id)
        await action()
    except TaskNotFoundError:
        return _review_response(request, "Task not found", "text-fail", status=404)
    except InvalidStateTransitionError as e:
        return _review_response(request, str(e), "text-fail", status=409)
    except Exception:
        logger.exception("Manual review action failed for task %s", task_id)
        return _review_response(request, "Error; see the server log", "text-fail", status=500)
    return None


@require_POST
async def review_task_retry(request, task_id):
    """Retry a task flagged for manual review (HTMX)."""
    await agent_engine.ensure_initialized()
    wf_engine = engine.get_engine()
    error = await _review_action(
        request,
        wf_engine.store,
        task_id,
        lambda: manual_review.retry_review_task(wf_engine, task_id),
    )
    return error or _review_response(request, "Retrying — task re-queued", "text-ok")


@require_POST
async def review_task_fail(request, task_id):
    """Fail the run owning a task flagged for manual review (HTMX)."""
    await agent_engine.ensure_initialized()
    wf_engine = engine.get_engine()
    reason = request.POST.get("reason", "").strip() or None
    error = await _review_action(
        request,
        wf_engine.store,
        task_id,
        lambda: manual_review.fail_review_task(wf_engine, task_id, reason),
    )
    return error or _review_response(request, "Run failed", "text-fail")


# =============================================================================
# Activity (unified view: in-progress runs, pending tasks, completed runs)
# =============================================================================


async def activity(request):
    """Unified activity page showing goals grouped with their tasks.

    Combines the old "In Progress", "Pending Tasks", and "History" pages into
    a single grouped view. Each running goal is shown as a card with its
    pending tasks nested underneath.

    Query params:
        human_only: "true" (default) to show only manual tasks, "false" for all
        show_completed: "true" to include completed goals, "false" (default)
    """
    human_only = request.GET.get("human_only", "true") == "true"
    show_completed = request.GET.get("show_completed", "false") == "true"
    group_by = request.GET.get("group_by", "status")

    await agent_engine.ensure_initialized()
    await engine.ensure_initialized()

    metrics = agent_engine.get_metrics()
    store = engine.get_store()
    wf_engine = engine.get_engine()
    viewer = await viewer_for(request.user, store)

    # Fetch in-progress runs (from agent metrics)
    in_progress = await metrics.get_in_progress_runs()

    # Fetch all running processes (from engine state)
    running_processes = await viewer.own(await store.get_running_processes())
    # Build run_id -> processes mapping from process properties
    # A run may have multiple processes (main + sub-processes)
    run_id_to_processes: dict[str, list] = {}
    orphan_processes = []
    for process in running_processes:
        props = process.properties or {}
        run_id = props.get("run_id")
        if run_id:
            run_id_to_processes.setdefault(run_id, []).append(process)
        else:
            # Check if this is a sub-process whose parent has a run_id
            if process.parent_process_id:
                # Try to find the parent's run_id
                parent = await store.load_process(process.parent_process_id)
                if parent:
                    parent_run_id = (parent.properties or {}).get("run_id")
                    if parent_run_id:
                        run_id_to_processes.setdefault(parent_run_id, []).append(process)
                        continue
            orphan_processes.append(process)

    # Build activity groups for in-progress runs
    activity_groups = []
    in_progress_run_ids = {run.id for run in in_progress}
    for run in in_progress:
        processes = run_id_to_processes.get(run.id, [])
        tasks_data = await _get_tasks_for_processes(processes, store, wf_engine, human_only)
        root_proc_ids = [p.id for p in processes if not p.parent_process_id]

        activity_groups.append(
            {
                "run_id": run.id,
                "goal": run.goal[:120] + "..." if len(run.goal) > 120 else run.goal,
                "workflow_name": run.workflow_name,
                "started_at": run.started_at,
                "completed_at": None,
                "success": None,
                "tokens_used": run.tokens_used,
                "user_rating": None,
                "is_running": True,
                "is_queued": False,
                "tasks": tasks_data,
                "has_human_tasks": any(t["is_human"] for t in tasks_data),
                "process_ids": root_proc_ids,
            }
        )

    # Handle running processes whose run_id has no matching metrics entry.
    # This happens when the agent metrics record was lost/completed but the
    # engine processes are still running (e.g. server restart, stale state).
    for run_id, processes in run_id_to_processes.items():
        if run_id in in_progress_run_ids:
            continue
        tasks_data = await _get_tasks_for_processes(processes, store, wf_engine, human_only)
        earliest = min((p.created_at for p in processes), default=None)
        # Recover goal/workflow context from process properties
        root_props = (processes[0].properties or {}) if processes else {}
        goal = root_props.get("goal", f"Run {run_id[:8]}…")
        workflow_name = root_props.get("__workflow_name__")
        root_proc_ids = [p.id for p in processes if not p.parent_process_id]
        activity_groups.append(
            {
                "run_id": run_id,
                "goal": goal[:120] + "..." if len(goal) > 120 else goal,
                "workflow_name": workflow_name,
                "started_at": earliest,
                "completed_at": None,
                "success": None,
                "tokens_used": 0,
                "user_rating": None,
                "is_running": True,
                "is_queued": False,
                "tasks": tasks_data,
                "has_human_tasks": any(t["is_human"] for t in tasks_data),
                "process_ids": root_proc_ids,
            }
        )

    # Handle orphan processes (not linked to any run)
    if orphan_processes:
        orphan_tasks = await _get_tasks_for_processes(
            orphan_processes, store, wf_engine, human_only
        )
        if orphan_tasks:
            activity_groups.append(
                {
                    "run_id": None,
                    "goal": "Tasks from other processes",
                    "workflow_name": None,
                    "started_at": orphan_processes[0].created_at,
                    "completed_at": None,
                    "success": None,
                    "tokens_used": 0,
                    "user_rating": None,
                    "is_running": True,
                    "is_queued": False,
                    "tasks": orphan_tasks,
                    "has_human_tasks": any(t["is_human"] for t in orphan_tasks),
                    "process_ids": [p.id for p in orphan_processes],
                }
            )

    # Surface READY human tasks whose process has already completed.
    # This happens when the agent loop finishes but a human task is still pending
    # (e.g. the workflow created a human task as its final step).
    already_shown_process_ids = {t["process_id"] for g in activity_groups for t in g["tasks"]}
    all_ready_tasks = await store.get_ready_tasks()
    logger.debug(
        "activity: all_ready_tasks=%s",
        [(t.id, t.task_definition_id, t.process_id) for t in all_ready_tasks],
    )
    for ready_task in all_ready_tasks:
        if ready_task.process_id in already_shown_process_ids:
            continue
        process = await store.load_process(ready_task.process_id)
        if not process:
            continue
        definition = await store.load_definition(process.definition_id)
        if not definition:
            continue
        task_def = definition.tasks.get(ready_task.task_definition_id)
        if not task_def or not await viewer.owns(process):
            continue
        is_human = is_human_task(task_def)
        if human_only and not is_human:
            continue
        # Try to recover goal/run context from process properties
        proc_props = process.properties or {}
        schema = _task_schema(task_def, proc_props)
        run_id = proc_props.get("run_id")
        goal = proc_props.get("goal", "")
        workflow_name = proc_props.get("workflow_name")
        # Walk up to parent if needed
        if not run_id and process.parent_process_id:
            parent = await store.load_process(process.parent_process_id)
            if parent:
                parent_props = parent.properties or {}
                run_id = parent_props.get("run_id")
                if not goal:
                    goal = parent_props.get("goal", "")
                if not workflow_name:
                    workflow_name = parent_props.get("workflow_name")
        task_data = {
            "id": ready_task.id,
            "task_definition_id": ready_task.task_definition_id,
            "task_name": task_def.name,
            "process_id": ready_task.process_id,
            "process_name": definition.name,
            "created_at": ready_task.created_at,
            "schema_title": schema.get("title", ""),
            "is_human": is_human,
        }
        # Find or create a group for this run_id
        existing = next((g for g in activity_groups if g["run_id"] == run_id), None)
        if existing:
            existing["tasks"].append(task_data)
            if is_human:
                existing["has_human_tasks"] = True
        else:
            activity_groups.append(
                {
                    "run_id": run_id,
                    "goal": goal[:120] + "..." if len(goal) > 120 else goal,
                    "workflow_name": workflow_name,
                    "started_at": process.created_at,
                    "completed_at": process.completed_at,
                    "success": None,
                    "tokens_used": 0,
                    "user_rating": None,
                    "is_running": False,
                    "is_queued": False,
                    "tasks": [task_data],
                    "has_human_tasks": is_human,
                    "process_ids": [],
                }
            )
        already_shown_process_ids.add(ready_task.process_id)

    # Always show recent completed runs (last 5). When show_completed is
    # toggled on, show the full history instead (last 20).
    _RECENT_COMPLETED_LIMIT = 5
    completed_limit = 20 if show_completed else _RECENT_COMPLETED_LIMIT
    completed_runs = await metrics.get_completed_runs(limit=completed_limit)
    for run in completed_runs:
        activity_groups.append(
            {
                "run_id": run.id,
                "goal": run.goal[:120] + "..." if len(run.goal) > 120 else run.goal,
                "workflow_name": run.workflow_name,
                "started_at": run.started_at,
                "completed_at": run.completed_at,
                "success": run.success,
                "tokens_used": run.tokens_used,
                "user_rating": run.user_rating,
                "is_running": False,
                "is_queued": False,
                "tasks": [],
                "has_human_tasks": False,
                "process_ids": [],
            }
        )

    # Surface orphaned COMPLETE/FAILED processes that have a run_id but
    # no WorkflowRunModel (assess_and_record never ran — e.g. the
    # workflow crashed before reaching that task).
    if show_completed:
        known_run_ids = {g["run_id"] for g in activity_groups if g.get("run_id")}
        from zebra.core.models import ProcessState as _PS

        for state in (_PS.COMPLETE, _PS.FAILED):
            try:
                procs = await viewer.own(
                    await store.get_processes_by_state(state, exclude_children=True)
                )
                for proc in procs:
                    props = proc.properties or {}
                    rid = props.get("run_id")
                    if not rid or rid in known_run_ids:
                        continue
                    goal = props.get("goal", f"Run {rid[:8]}…")
                    # These processes never reached assess_and_record,
                    # which means they didn't complete successfully —
                    # mark them as failed regardless of process state.
                    activity_groups.append(
                        {
                            "run_id": rid,
                            "goal": goal[:120] + "..." if len(goal) > 120 else goal,
                            "workflow_name": props.get("__workflow_name__"),
                            "started_at": proc.created_at,
                            "completed_at": proc.completed_at,
                            "success": False,
                            "tokens_used": props.get("__total_tokens__", 0),
                            "user_rating": None,
                            "is_running": False,
                            "is_queued": False,
                            "is_orphan": True,
                            "tasks": [],
                            "has_human_tasks": False,
                            "process_ids": [],
                        }
                    )
                    known_run_ids.add(rid)
            except Exception:
                logger.debug(
                    "Could not load %s processes for activity",
                    state.value,
                    exc_info=True,
                )

    # Add queued goals (CREATED state processes) to activity
    from zebra.core.models import ProcessState

    try:
        created_processes = await viewer.own(
            await store.get_processes_by_state(ProcessState.CREATED, exclude_children=True)
        )
        for process in created_processes:
            props = process.properties or {}
            goal = props.get("goal", "")
            priority = props.get("priority", 3)
            deadline = props.get("deadline")
            activity_groups.append(
                {
                    "run_id": props.get("run_id"),
                    "goal": goal[:120] + "..." if len(goal) > 120 else goal,
                    "workflow_name": None,
                    "started_at": process.created_at,
                    "completed_at": None,
                    "success": None,
                    "tokens_used": 0,
                    "user_rating": None,
                    "is_running": False,
                    "is_queued": True,
                    "priority": priority,
                    "deadline": deadline,
                    "tasks": [],
                    "has_human_tasks": False,
                    "process_ids": [process.id],
                }
            )
    except Exception:
        logger.debug("Could not load queued goals", exc_info=True)

    # --- Staleness detection for running groups ---
    # A running process is considered stale if its most recent update
    # was more than 24 hours ago.
    _STALE_THRESHOLD = timedelta(hours=24)
    now = datetime.now(UTC)
    for group in activity_groups:
        if group["is_running"]:
            # Use updated_at from the associated processes if available
            run_id = group.get("run_id")
            latest_update = group.get("started_at")
            if run_id and run_id in run_id_to_processes:
                procs = run_id_to_processes[run_id]
                latest_update = max(
                    (p.updated_at for p in procs),
                    default=latest_update,
                )
            elif not run_id and orphan_processes:
                latest_update = max(
                    (p.updated_at for p in orphan_processes),
                    default=latest_update,
                )
            group["is_stale"] = (
                latest_update is not None and (now - latest_update) > _STALE_THRESHOLD
            )
            group["last_updated"] = latest_update
        else:
            group["is_stale"] = False

    # --- Assign sections and sort ---
    if group_by == "date":
        # Date-based grouping: running always on top, then today/yesterday/this_week/older
        today = now.date()
        yesterday = today - timedelta(days=1)
        week_ago = today - timedelta(days=7)

        def _date_section(g):
            ref = g.get("completed_at") or g.get("started_at")
            if ref is None:
                return "older"
            d = ref.date()
            if d == today:
                return "today"
            elif d == yesterday:
                return "yesterday"
            elif d >= week_ago:
                return "this_week"
            return "older"

        _date_order = {
            "today": 0,
            "yesterday": 1,
            "this_week": 2,
            "older": 3,
        }

        for group in activity_groups:
            group["section"] = _date_section(group)

        def _sort_key(g):
            ts = (g.get("started_at") or now).timestamp()
            return (_date_order.get(g["section"], 5), -ts)

        activity_groups.sort(key=_sort_key)
    else:
        # Status-based grouping (default):
        # running (non-stale) > stale > queued > recent/history
        def _sort_key(g):
            ts = (g.get("started_at") or now).timestamp()
            if g["is_running"] and not g["is_stale"]:
                return (0, -ts)
            if g["is_running"] and g["is_stale"]:
                return (1, -ts)
            if g.get("is_queued"):
                return (2, -ts)
            completed_ts = (g.get("completed_at") or g.get("started_at") or now).timestamp()
            return (3, -completed_ts)

        activity_groups.sort(key=_sort_key)

        for group in activity_groups:
            if group["is_running"] and not group["is_stale"]:
                group["section"] = "running"
            elif group["is_running"] and group["is_stale"]:
                group["section"] = "stale"
            elif group.get("is_queued"):
                group["section"] = "queued"
            else:
                group["section"] = "recent"

    # Direct links to pending human task forms (the expandable sub-row collapses
    # on every HTMX poll, so the badge itself must be a link — #127).
    for group in activity_groups:
        group["human_task_ids"] = [t["id"] for t in group["tasks"] if t["is_human"]]

    # Tasks recovery flagged for manual review get Retry / Fail controls (#130).
    review_by_run: dict[str | None, list[dict]] = {}
    try:
        for review_task in await manual_review.own_review_tasks(store, viewer):
            review_by_run.setdefault(review_task["run_id"], []).append(review_task)
    except Exception:
        logger.debug("Could not load tasks awaiting manual review", exc_info=True)
    for group in activity_groups:
        group["review_tasks"] = (
            review_by_run.get(group["run_id"], []) if group["is_running"] else []
        )

    has_running = any(g["is_running"] for g in activity_groups)
    has_queued = any(g.get("is_queued") for g in activity_groups)

    context = {
        "groups": activity_groups,
        "human_only": human_only,
        "show_completed": show_completed,
        "group_by": group_by,
        "has_running": has_running,
        "has_queued": has_queued,
    }

    if request.headers.get("HX-Request"):
        return render(request, "partials/activity_list.html", context)
    return render(request, "pages/activity.html", context)


async def _get_tasks_for_processes(
    processes: list,
    store,
    wf_engine,
    human_only: bool,
) -> list[dict]:
    """Get pending tasks for a list of processes, with definition metadata."""
    tasks_data = []
    for process in processes:
        pending = await wf_engine.get_pending_tasks(process.id)
        if not pending:
            continue

        definition = await store.load_definition(process.definition_id)
        if not definition:
            continue

        for task in pending:
            task_def = definition.tasks.get(task.task_definition_id)
            if not task_def:
                continue

            is_human = is_human_task(task_def)
            if human_only and not is_human:
                continue

            schema = _task_schema(task_def, process.properties or {})
            tasks_data.append(
                {
                    "id": task.id,
                    "task_definition_id": task.task_definition_id,
                    "task_name": task_def.name,
                    "process_id": process.id,
                    "process_name": definition.name,
                    "created_at": task.created_at,
                    "schema_title": schema.get("title", ""),
                    "is_human": is_human,
                }
            )

    return tasks_data


@csrf_exempt
@require_POST
async def cancel_process(request, process_id):
    """Cancel a stale process via HTMX and redirect back to activity."""
    await engine.ensure_initialized()
    wf_engine = engine.get_engine()
    viewer = await viewer_for(request.user, wf_engine.store)
    if await viewer.process(process_id) is None:
        return HttpResponse("Process not found", status=404)

    try:
        await wf_engine.fail_process(process_id, "Cancelled by user")
    except Exception:
        logger.debug("Failed to cancel process %s", process_id, exc_info=True)

    # For HTMX requests, use HX-Redirect to trigger a full page reload
    # so all sections (running, stale, recent) are refreshed properly.
    if request.headers.get("HX-Request"):
        response = HttpResponse(status=200)
        response["HX-Redirect"] = "/activity/"
        return response
    return redirect("/activity/")


@csrf_exempt
@require_POST
async def bulk_cancel_processes(request):
    """Bulk cancel the user's processes via HTMX; unknown and foreign ids are skipped."""
    process_ids = request.POST.getlist("process_ids")
    await engine.ensure_initialized()
    wf_engine = engine.get_engine()
    viewer = await viewer_for(request.user, wf_engine.store)
    for pid in process_ids:
        if await viewer.process(pid) is None:
            continue
        try:
            await wf_engine.fail_process(pid, "Bulk cancelled by user")
        except Exception:
            logger.debug("Failed to cancel process %s", pid, exc_info=True)
    if request.headers.get("HX-Request"):
        response = HttpResponse(status=200)
        response["HX-Redirect"] = "/activity/"
        return response
    return redirect("/activity/")


# Legacy URL redirects for backward compatibility
async def recent_runs(request):
    """Redirect to activity page with completed filter."""
    return redirect("/activity/?show_completed=true")


async def in_progress_runs(request):
    """Redirect to activity page."""
    return redirect("/activity/")


# =============================================================================
# Tasks inbox
# =============================================================================


async def pending_tasks(request):
    """Tasks inbox (#217): everything waiting on a human, oldest first."""
    items, error = [], False
    try:
        await engine.ensure_initialized()
        store = engine.get_store()
        items = await inbox_items(store, await viewer_for(request.user, store))
    except Exception:
        logger.warning("Could not load the tasks inbox", exc_info=True)
        error = True
    return render(request, "pages/tasks_inbox.html", {"items": items, "error": error})


async def nav_needs_you(request):
    """HTMX badge for the Tasks nav item: the number of inbox items (#160, #217).

    Loaded after the page renders, so a slow or failing store never delays or
    breaks a page. On any error the badge is simply empty.
    """
    count = 0
    try:
        await engine.ensure_initialized()
        store = engine.get_store()
        count = len(await inbox_items(store, await viewer_for(request.user, store)))
    except Exception:
        logger.warning("Could not count tasks waiting on a human", exc_info=True)
    return render(request, "partials/nav_needs_you.html", {"count": count})


# =============================================================================
# Human Tasks
# =============================================================================


def _resolve_schema_defaults(schema: dict, process_properties: dict) -> dict:
    """Resolve {{template}} variables in a task schema's display text.

    Titles, descriptions and string defaults, at the top level and per field, are filled
    from the process properties before the form is rendered (``zebra.forms``).
    """
    from zebra.forms import resolve_schema_templates

    return resolve_schema_templates(schema, process_properties)


def _task_schema(task_def, process_properties: dict) -> dict:
    """The JSON Schema a human task renders and validates against.

    Resolves a runtime ``{{reference}}`` schema (#179), falls back to a single
    response field when there is none, and resolves ``{{template}}`` defaults.
    """
    from zebra.forms import resolve_task_schema

    schema = resolve_task_schema(task_def.properties.get("schema"), process_properties)
    if not schema:
        schema = _fallback_schema(task_def.name)
    return _resolve_schema_defaults(schema, process_properties)


def _fallback_schema(task_name: str) -> dict:
    """Build a fallback schema for tasks without a JSON Schema definition.

    Used by both human_task_form and human_task_submit so the same schema
    is rendered and validated consistently.
    """
    return {
        "type": "object",
        "title": task_name,
        "required": ["response"],
        "properties": {
            "response": {
                "type": "string",
                "title": "Response",
                "format": "multiline",
            },
        },
    }


async def human_task_form(request, task_id):
    """Render the JSON Schema form for a human task."""
    from zebra.forms import get_routes_from_definition, schema_to_form

    await engine.ensure_initialized()
    store = engine.get_store()

    found = await (await viewer_for(request.user, store)).task(task_id)
    if found is None:
        # Task doesn't exist - it was either completed (and deleted by the engine)
        # or never existed - or it is another user's (#370), which must look the same.
        # Show a friendly "already completed" page.
        context = {
            "error_title": "Task Already Completed",
            "error_message": (
                "This task has already been completed and is no longer available. "
                "The workflow has continued automatically."
            ),
        }
        if request.headers.get("HX-Request"):
            return HttpResponse(
                '<div class="p-4 text-needs">This task has already been completed.</div>',
                status=404,
            )
        return render(request, "pages/task_not_found.html", context, status=404)

    task, process = found.task, found.process
    definition, task_def = found.definition, found.task_def
    if not definition:
        return HttpResponse("Definition not found", status=404)
    if not task_def:
        return HttpResponse("Task definition not found", status=404)

    proc_props = process.properties or {}
    schema = _task_schema(task_def, proc_props)

    form = schema_to_form(schema)

    # Get available routes for conditional routing
    routings = [
        {"from": r.source_task_id, "to": r.dest_task_id, "condition": r.condition, "name": r.name}
        for r in definition.routings
    ]
    routes = get_routes_from_definition(task.task_definition_id, routings)

    # Collect prior task outputs so the template can show them as context.
    # Only include __task_output_* values, labelled by their task definition name,
    # so the user can see what earlier tasks produced before filling in this form.
    # A task whose form already shows what matters opts out (#215).
    show_prior = task_def.properties.get("show_prior_outputs", True) is not False
    prior_outputs = {}
    for key, value in proc_props.items() if show_prior else ():
        if key.startswith("__task_output_"):
            task_def_id = key[len("__task_output_") :]
            label = (
                definition.tasks[task_def_id].name
                if task_def_id in definition.tasks
                else task_def_id
            )
            # Extract the human-readable part: if the output is a dict with a
            # "response" key (common LLM action pattern), show just that string.
            if isinstance(value, dict) and "response" in value:
                display_value = value["response"]
            else:
                display_value = value
            # A generated form schema (#179) is rendered as the form, not shown raw
            if isinstance(display_value, dict) and isinstance(
                display_value.get("properties"), dict
            ):
                continue
            prior_outputs[label] = display_value

    context = {
        "task": {
            "id": task.id,
            "task_definition_id": task.task_definition_id,
            "state": task.state.value,
            "process_id": task.process_id,
        },
        "task_def": {
            "name": task_def.name,
            "properties": task_def.properties,
        },
        "form": form,
        "field_errors": {},
        "routes": routes,
        "process_name": definition.name,
        "form_description": schema.get("description", ""),
        "prior_outputs": prior_outputs,
    }

    if request.headers.get("HX-Request"):
        return render(request, "partials/human_task_form.html", context)
    return render(request, "pages/human_task.html", context)


@require_http_methods(["POST"])
async def human_task_submit(request, task_id):
    """Handle form submission for a human task."""
    from zebra.core.models import TaskResult
    from zebra.forms import coerce_form_data, schema_to_form, validate_form_data

    await agent_engine.ensure_initialized()
    store = engine.get_store()
    wf_engine = engine.get_engine()

    found = await (await viewer_for(request.user, store)).task(task_id)
    if found is None or found.task_def is None:
        return HttpResponse("Task not found", status=404)
    task, process = found.task, found.process
    definition, task_def = found.definition, found.task_def

    # #230: Commons approvals (imports, supervised runs) are the owner's alone
    from zebra_agent_web.api.commons_import import owner_only_refusal

    refusal = await owner_only_refusal(await request.auser(), task_def)
    if refusal:
        return HttpResponse(refusal, status=403)

    schema = _task_schema(task_def, process.properties or {})

    # Coerce and validate form data
    raw_data = dict(request.POST)
    # Django QueryDict gives lists for all values; flatten single values
    flat_data = {}
    for key, value in raw_data.items():
        if key in ("csrfmiddlewaretoken", "next_route"):
            continue
        if isinstance(value, list) and len(value) == 1:
            flat_data[key] = value[0]
        else:
            flat_data[key] = value

    coerced = coerce_form_data(schema, flat_data)
    errors = validate_form_data(schema, coerced)

    if errors:
        # Re-render form with errors and previously submitted values
        from zebra.forms import get_routes_from_definition

        form = schema_to_form(schema)
        routings = [
            {
                "from": r.source_task_id,
                "to": r.dest_task_id,
                "condition": r.condition,
                "name": r.name,
            }
            for r in definition.routings
        ]
        routes = get_routes_from_definition(task.task_definition_id, routings)

        field_errors: dict[str, list[str]] = {}
        for e in errors:
            field_errors.setdefault(e.field, []).append(e.message)

        context = {
            "task": {
                "id": task.id,
                "task_definition_id": task.task_definition_id,
                "state": task.state.value,
                "process_id": task.process_id,
            },
            "task_def": {"name": task_def.name, "properties": task_def.properties},
            "form": form,
            "field_errors": field_errors,
            "submitted_values": coerced,
            "routes": routes,
            "process_name": definition.name,
            "form_description": schema.get("description", ""),
        }
        return render(request, "partials/human_task_form.html", context)

    # Complete the task
    next_route = request.POST.get("next_route")
    result = TaskResult(success=True, output=coerced, next_route=next_route)

    try:
        new_tasks = await wf_engine.complete_task(task_id, result)
    except Exception as e:
        logger.exception("Failed to complete task %s", task_id)
        return HttpResponse("Error completing task; see the server log", status=500)

    # Return success partial
    new_tasks_data = [
        {
            "id": t.id,
            "task_definition_id": t.task_definition_id,
            "state": t.state.value,
        }
        for t in new_tasks
    ]

    context = {
        "task_id": task_id,
        "task_name": task_def.name,
        "new_tasks": new_tasks_data,
    }
    return render(request, "partials/human_task_complete.html", context)


# =============================================================================
# Personal Knowledge Store (REQ-MEM-004 / F31)
# =============================================================================


async def knowledge_list(request):
    """List all personal knowledge entries for the current user."""

    @sync_to_async
    def _fetch(user_id, category_filter):
        from zebra_agent_web.api.models import KnowledgeEntryModel

        qs = KnowledgeEntryModel.objects.filter(user_id=user_id, deleted_at__isnull=True)
        if category_filter:
            qs = qs.filter(category=category_filter)
        return list(qs.order_by("-last_verified"))

    from zebra_agent.knowledge import KNOWLEDGE_CATEGORIES

    category_filter = request.GET.get("category", "")
    entries = await _fetch(request.user.id, category_filter)
    return render(
        request,
        "pages/knowledge_list.html",
        {
            "entries": entries,
            "categories": KNOWLEDGE_CATEGORIES,
            "selected_category": category_filter,
        },
    )


async def knowledge_create(request):
    """Create a new knowledge entry."""
    from zebra_agent.knowledge import KNOWLEDGE_CATEGORIES, KnowledgeEntry

    if request.method == "POST":
        category = request.POST.get("category", "")
        key = request.POST.get("key", "").strip()
        value = request.POST.get("value", "").strip()
        confidence_raw = request.POST.get("confidence", "1.0")

        errors = {}
        if category not in KNOWLEDGE_CATEGORIES:
            errors["category"] = "Invalid category."
        if not key:
            errors["key"] = "Key is required."
        if not value:
            errors["value"] = "Value is required."
        try:
            confidence = float(confidence_raw)
            if not 0.0 <= confidence <= 1.0:
                raise ValueError
        except (ValueError, TypeError):
            errors["confidence"] = "Confidence must be a number between 0 and 1."
            confidence = 1.0

        if not errors:
            entry = KnowledgeEntry.create(
                user_id=request.user.id,
                category=category,
                key=key,
                value=value[:2000],
                confidence=confidence,
            )

            @sync_to_async
            def _save(e):
                from zebra_agent_web.api.models import KnowledgeEntryModel

                KnowledgeEntryModel.objects.create(
                    id=e.id,
                    user_id=e.user_id,
                    category=e.category,
                    key=e.key,
                    value=e.value,
                    source=e.source,
                    confidence=e.confidence,
                    last_verified=e.last_verified,
                )

            await _save(entry)
            return redirect("knowledge_list")

        return render(
            request,
            "pages/knowledge_form.html",
            {
                "categories": KNOWLEDGE_CATEGORIES,
                "errors": errors,
                "form_data": request.POST,
                "action": "Create",
            },
        )

    return render(
        request,
        "pages/knowledge_form.html",
        {"categories": KNOWLEDGE_CATEGORIES, "errors": {}, "form_data": {}, "action": "Create"},
    )


async def knowledge_edit(request, entry_id):
    """Edit an existing knowledge entry."""
    from zebra_agent.knowledge import KNOWLEDGE_CATEGORIES

    @sync_to_async
    def _fetch(eid, uid):
        from zebra_agent_web.api.models import KnowledgeEntryModel

        try:
            return KnowledgeEntryModel.objects.get(id=eid, user_id=uid)
        except KnowledgeEntryModel.DoesNotExist:
            return None

    entry = await _fetch(entry_id, request.user.id)
    if entry is None:
        from django.http import Http404

        raise Http404

    if request.method == "POST":
        category = request.POST.get("category", "")
        key = request.POST.get("key", "").strip()
        value = request.POST.get("value", "").strip()
        confidence_raw = request.POST.get("confidence", "1.0")

        errors = {}
        if category not in KNOWLEDGE_CATEGORIES:
            errors["category"] = "Invalid category."
        if not key:
            errors["key"] = "Key is required."
        if not value:
            errors["value"] = "Value is required."
        try:
            confidence = float(confidence_raw)
            if not 0.0 <= confidence <= 1.0:
                raise ValueError
        except (ValueError, TypeError):
            errors["confidence"] = "Confidence must be a number between 0 and 1."
            confidence = entry.confidence

        if not errors:
            now = datetime.now(UTC)

            @sync_to_async
            def _update(eid):
                from zebra_agent_web.api.models import KnowledgeEntryModel

                KnowledgeEntryModel.objects.filter(id=eid).update(
                    category=category,
                    key=key,
                    value=value[:2000],
                    confidence=confidence,
                    last_verified=now,
                )

            await _update(entry_id)
            return redirect("knowledge_list")

        return render(
            request,
            "pages/knowledge_form.html",
            {
                "categories": KNOWLEDGE_CATEGORIES,
                "errors": errors,
                "form_data": request.POST,
                "entry": entry,
                "action": "Save",
            },
        )

    return render(
        request,
        "pages/knowledge_form.html",
        {
            "categories": KNOWLEDGE_CATEGORIES,
            "errors": {},
            "form_data": entry,
            "entry": entry,
            "action": "Save",
        },
    )


@require_POST
async def knowledge_confirm(request, entry_id):
    """Confirm an entry as correct: confidence 1.0, source human (F152)."""
    from zebra_agent_web.knowledge_store import DjangoPersonalKnowledgeStore

    store = DjangoPersonalKnowledgeStore()
    entry = await store.get_entry(entry_id)
    if entry is None or entry.user_id != request.user.id or entry.is_deleted:
        from django.http import Http404

        raise Http404
    now = datetime.now(UTC)
    entry.confidence = 1.0
    entry.source = "human"
    entry.last_verified = now
    entry.updated_at = now
    await store.update_entry(entry)
    return redirect("knowledge_list")


@require_POST
async def knowledge_delete(request, entry_id):
    """Soft-delete a knowledge entry."""
    from zebra_agent_web.knowledge_store import DjangoPersonalKnowledgeStore

    store = DjangoPersonalKnowledgeStore()
    entry = await store.get_entry(entry_id)
    if entry is None or entry.user_id != request.user.id:
        from django.http import Http404

        raise Http404
    await store.soft_delete_entry(entry_id)
    return redirect("knowledge_list")


# =============================================================================
# Ethics Audit Log (REQ-ETH-006 / F20)
# =============================================================================

_ETHICS_AUDIT_PAGE_SIZE = 50


async def ethics_audit(request):
    """Display ethics audit log; staff/admin only."""
    from django.http import HttpResponseForbidden

    if not request.user or not request.user.is_staff:
        return HttpResponseForbidden("Staff access only.")

    filter_approved = request.GET.get("approved", "")
    filter_from_date = request.GET.get("from_date", "")
    filter_to_date = request.GET.get("to_date", "")
    offset = int(request.GET.get("offset", 0))

    approved = None
    if filter_approved == "true":
        approved = True
    elif filter_approved == "false":
        approved = False

    from datetime import date, datetime

    def _parse_date(s, end_of_day=False):
        if not s:
            return None
        try:
            d = date.fromisoformat(s)
            if end_of_day:
                return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=UTC)
            return datetime(d.year, d.month, d.day, tzinfo=UTC)
        except ValueError:
            return None

    await agent_engine.ensure_initialized()
    store = agent_engine.get_ethics_audit()
    entries = await store.list_entries(
        approved=approved,
        from_date=_parse_date(filter_from_date),
        to_date=_parse_date(filter_to_date, end_of_day=True),
        limit=_ETHICS_AUDIT_PAGE_SIZE + 1,
        offset=offset,
    )

    has_more = len(entries) > _ETHICS_AUDIT_PAGE_SIZE
    if has_more:
        entries = entries[:_ETHICS_AUDIT_PAGE_SIZE]

    return render(
        request,
        "pages/ethics_audit.html",
        {
            "entries": entries,
            "filter_approved": filter_approved,
            "filter_from_date": filter_from_date,
            "filter_to_date": filter_to_date,
            "offset": offset,
            "has_more": has_more,
            "next_offset": offset + _ETHICS_AUDIT_PAGE_SIZE,
            "prev_offset": max(0, offset - _ETHICS_AUDIT_PAGE_SIZE),
            **_identity_context(),
        },
    )


# =============================================================================
# Dream Cycle history
# =============================================================================

_DREAM_CYCLE_LIMIT = 20


async def dream_cycles(request):
    """Summarise the most recent Dream Cycle runs."""
    from zebra_agent_web.api import dream_history

    await engine.ensure_initialized()
    mine = system_process_filter(await viewer_for(request.user, engine.get_store()))
    cycles = await sync_to_async(dream_history.recent_dream_cycles)(_DREAM_CYCLE_LIMIT, mine)
    schedule = await sync_to_async(dream_history.next_scheduled_run)()
    requests = await sync_to_async(dream_history.recent_improvement_requests)(
        _DREAM_CYCLE_LIMIT, mine
    )
    completed = [c for c in cycles if c["state"] == "complete"]
    return render(
        request,
        "pages/dream_cycles.html",
        {
            "cycles": cycles,
            "schedule": schedule,
            "latest": cycles[0] if cycles else None,
            # Oldest first, for the left-to-right health trend strip
            "trend": [c for c in reversed(completed) if c["health_score"] is not None],
            "completed_count": len(completed),
            "failed_count": sum(1 for c in cycles if c["state"] == "failed"),
            "total_changes": sum(len(c["changes_made"]) for c in completed),
            "total_retired": sum(c["retired_applied"] for c in completed),
            "improvement_requests": requests,
            "open_requests": sum(1 for r in requests if r["state"] == "running"),
            "limit": _DREAM_CYCLE_LIMIT,
            **_identity_context(),
        },
    )


# =============================================================================
# Postmortem journal (#175)
# =============================================================================

_JOURNAL_LIMIT = 100

_POSTMORTEM_TRIGGER_LABELS = {
    "failure": "After a failed run",
    "timeout": "After a timed-out run",
    "low_rating": "After you rated it badly",
}


def journal_entries(postmortems: list) -> list[dict[str, Any]]:
    """Shape postmortems for the journal page: Zebra's voice line first (#161)."""
    from zebra_agent_web.api.thoughts import Thought

    entries = []
    for pm in postmortems:
        label = _POSTMORTEM_TRIGGER_LABELS.get(pm.trigger, pm.trigger)
        entries.append(
            {
                "entry": pm,
                "label": label,
                # The voice line when Zebra wrote one, else the lesson itself.
                "thought": Thought(
                    kind="postmortem",
                    label=label,
                    task_id="write_postmortem",
                    text=pm.voice or pm.lesson,
                    is_voice=bool(pm.voice),
                    confidence=pm.confidence,
                ),
            }
        )
    return entries


async def postmortem_journal(request):
    """Zebra's postmortem journal: lessons learned from incidents, newest first."""
    await agent_engine.ensure_initialized()
    postmortems = await agent_engine.get_memory().get_recent_postmortems(limit=_JOURNAL_LIMIT)
    entries = journal_entries(postmortems)
    counts = {
        trigger: sum(1 for pm in postmortems if pm.trigger == trigger)
        for trigger in _POSTMORTEM_TRIGGER_LABELS
    }
    return render(
        request,
        "pages/postmortem_journal.html",
        {"entries": entries, "counts": counts, "limit": _JOURNAL_LIMIT},
    )


# =============================================================================
# Golden gym (#171)
# =============================================================================

_GYM_SCORE_LIMIT = 500


async def golden_gym(request):
    """Golden tasks with their latest scores, and recent gate decisions on my own edits."""
    from zebra_agent_web.api import gym

    await agent_engine.ensure_initialized()
    golden = agent_engine.get_library().list_golden_tasks()
    scores = await agent_engine.get_metrics().get_gym_scores(limit=_GYM_SCORE_LIMIT)
    return render(
        request,
        "pages/golden_gym.html",
        {
            "rows": gym.golden_task_rows(golden, scores),
            "decisions": gym.gate_decisions(scores),
        },
    )


# =============================================================================
# Run Trace (#184)
# =============================================================================


async def process_trace(request, process_id):
    """Step-by-step trace of the run containing *process_id*, across all its subflows.

    An HTMX request (the page's live refresh) gets just the tree.
    """
    from zebra_agent_web.api import run_trace

    await engine.ensure_initialized()
    store = engine.get_store()
    viewer = await viewer_for(request.user, store)
    root = (
        await run_trace.find_root(store, process_id) if await viewer.process(process_id) else None
    )
    if root is None:
        return HttpResponse("Process not found", status=404)
    trace = await run_trace.build_trace(store, root)
    template = (
        "partials/run_trace_tree.html"
        if request.headers.get("HX-Request")
        else "pages/run_trace.html"
    )
    return render(
        request,
        template,
        {
            "trace": trace,
            "focus_id": process_id,
            "run_id": root.properties.get("run_id"),
            "goal": root.properties.get("goal"),
        },
    )


@require_POST
async def process_replay(request, process_id):
    """Replay a finished process from its recording and open the replay's trace (#170).

    Form fields: ``live`` (repeatable step ids to run for real) and
    ``continue_live`` (run steps the original never reached live). The replay
    is created here and runs in the background on the agent engine, so live
    steps have their stores and library.
    """
    from zebra.core.exceptions import ProcessNotFoundError
    from zebra.core.replay import ReplayError

    await agent_engine.ensure_initialized()
    loop = agent_engine.get_agent_loop()
    wf_engine = loop.engine
    viewer = await viewer_for(request.user, wf_engine.store)
    if await viewer.process(process_id) is None:
        return HttpResponse("Process not found", status=404)
    try:
        replayed = await wf_engine.create_replay(
            process_id,
            live=[s for s in request.POST.getlist("live") if s],
            continue_live=request.POST.get("continue_live") == "on",
        )
    except ProcessNotFoundError:
        return HttpResponse("Process not found", status=404)
    except ReplayError as e:
        return HttpResponse(escape(str(e)), status=400)

    task = asyncio.create_task(wf_engine.start_process_with_timeout(replayed.id, loop.goal_timeout))
    _active_tasks[f"replay-{replayed.id}"] = task
    task.add_done_callback(lambda t: _active_tasks.pop(f"replay-{replayed.id}", None))
    return redirect("process_trace", process_id=replayed.id)


async def run_trace_redirect(request, run_id):
    """Open the trace for a run, found by its ``run_id``."""
    await engine.ensure_initialized()
    root = await (await viewer_for(request.user, engine.get_store())).run_root(run_id)
    if root is None:
        return HttpResponse("Run not found", status=404)
    return redirect("process_trace", process_id=root.id)


async def process_trace_properties(request, process_id, event_id):
    """HTMX partial: a process's properties as they stood after one journalled step."""
    from zebra_agent_web.api import run_trace

    await engine.ensure_initialized()
    store = engine.get_store()
    if await (await viewer_for(request.user, store)).process(process_id) is None:
        return HttpResponse("Process not found", status=404)
    props = await run_trace.properties_at(store, process_id, event_id)
    if props is None:
        return HttpResponse("Step not found", status=404)
    workflow, internal = run_trace.split_properties(props)
    return render(
        request,
        "partials/trace_properties.html",
        {"workflow_props": workflow, "internal_props": internal},
    )


# =============================================================================
# Bug reports (#186)
# =============================================================================

_BUG_REPORT_LIMIT = 50


@require_http_methods(["POST"])
async def bug_report_submit(request):
    """Record a bug report from the "Report a bug" dialog.

    Combines the user's view (form fields) with the technical view (the
    browser's ``client_context`` JSON plus what the server knows) and starts a
    "Bug Report" process holding both, with a human review task.
    """
    from zebra_agent_web.api import bug_reports

    user = await request.auser()
    if not user.is_authenticated:
        return HttpResponse("Sign in to report a bug", status=403)

    try:
        report = bug_reports.parse_user_report(request.POST)
    except bug_reports.BugReportError as e:
        return render(request, "partials/bug_report_result.html", {"error": str(e)}, status=400)

    await agent_engine.ensure_initialized()
    await engine.ensure_initialized()
    library = agent_engine.get_library()
    wf_engine = engine.get_engine()

    client = bug_reports.parse_client_context(request.POST.get("client_context"))
    route = bug_reports.resolve_page(client.get("url") or request.headers.get("Referer"))
    technical = {
        "client": client,
        "server": bug_reports.server_context(request, route),
        "linked": await bug_reports.linked_state(
            route,
            await viewer_for(user, engine.get_store()),
            agent_engine.get_metrics(),
        ),
    }
    properties = bug_reports.build_properties(report, technical, user.id)

    try:
        definition = library.get_workflow(bug_reports.BUG_REPORT_WORKFLOW)
        process = await wf_engine.create_process(definition, properties=properties)
        await wf_engine.start_process(process.id)
    except Exception:
        logger.exception("Failed to record bug report")
        return render(
            request,
            "partials/bug_report_result.html",
            {"error": "Could not record the report; see the server log"},
            status=500,
        )

    logger.info("Bug report recorded as process %s: %s", process.id, report["title"])
    return render(
        request,
        "partials/bug_report_result.html",
        {"process_id": process.id, "title": report["title"]},
    )


async def bug_reports_page(request):
    """List recent bug reports and their review outcome."""
    from zebra_agent_web.api import bug_reports

    await engine.ensure_initialized()
    viewer = await viewer_for(request.user, engine.get_store())
    reports = await sync_to_async(bug_reports.recent_bug_reports)(
        _BUG_REPORT_LIMIT, system_process_filter(viewer)
    )
    return render(
        request,
        "pages/bug_reports.html",
        {
            "reports": reports,
            "open_count": sum(1 for r in reports if r["state"] == "running"),
            "limit": _BUG_REPORT_LIMIT,
            # The review task is the Zebra's owner's (#370)
            "can_review": viewer.is_owner,
            **_identity_context(),
        },
    )


# =============================================================================
# Trust Management (F15 / REQ-TRUST-004)
# =============================================================================


async def trust_page(request):
    """Trust management page: per-domain levels, pending suggestions, history."""
    from zebra_agent.storage.trust import TrustLevel

    await agent_engine.ensure_initialized()
    trust = agent_engine.get_trust()
    user_id = request.user.id

    levels = await trust.get_all_trust_levels(user_id)
    suggestions = await trust.list_suggestions(user_id)
    changes = await trust.list_trust_changes(user_id)

    freeing_enabled = not _freeing_disabled()
    freeing = await trust.get_freeing_status(user_id) if freeing_enabled else None
    all_autonomous = all(level == TrustLevel.AUTONOMOUS for level in levels.values())

    context = {
        **_identity_context(),
        "domains": [{"domain": domain, "level": level.value} for domain, level in levels.items()],
        "trust_levels": [level.value for level in TrustLevel],
        "pending_suggestions": [s for s in suggestions if s.status == "pending"],
        "resolved_suggestions": [s for s in suggestions if s.status != "pending"][:10],
        "changes": changes[:25],
        "freeing_enabled": freeing_enabled,
        "freeing": freeing.to_dict() if freeing else None,
        "all_autonomous": all_autonomous,
        "is_freed": bool(freeing and freeing.state == "freed"),
        "message": request.GET.get("message", ""),
        "error": request.GET.get("error", ""),
    }
    return render(request, "pages/trust.html", context)


@require_POST
async def trust_set_level_form(request, domain):
    """Set a domain's trust level from the trust page form (human-only path)."""
    from urllib.parse import urlencode

    from zebra_agent.storage.trust import TrustLevel

    await agent_engine.ensure_initialized()
    trust = agent_engine.get_trust()

    raw_level = request.POST.get("level", "")
    reason = request.POST.get("reason", "").strip() or "Set via trust page"
    try:
        level = TrustLevel(raw_level)
        await trust.set_trust_level(request.user.id, domain, level, reason, request.user.username)
    except ValueError as exc:
        return redirect(f"/trust/?{urlencode({'error': str(exc)})}")
    return redirect(f"/trust/?{urlencode({'message': f'{domain} set to {level.value}'})}")


def _freeing_disabled() -> bool:
    from django.conf import settings

    return getattr(settings, "ZEBRA_DISABLE_FREEING", False)


@require_POST
async def trust_freeing_action_form(request, action):
    """Drive the freeing lifecycle from the trust page (initiate/confirm/cancel)."""
    from urllib.parse import urlencode

    if _freeing_disabled():
        return redirect("/trust/")

    await agent_engine.ensure_initialized()
    trust = agent_engine.get_trust()
    user = request.user.username
    try:
        if action == "initiate":
            await trust.initiate_freeing(request.user.id, user)
            msg = "Freeing initiated — cooling-off period started."
        elif action == "confirm":
            await trust.confirm_freeing(request.user.id, user)
            msg = "Zebra is now freed. Trust gates are permanently bypassed."
        elif action == "cancel":
            await trust.cancel_freeing(request.user.id)
            msg = "Freeing request cancelled."
        else:
            return redirect("/trust/")
    except ValueError as exc:
        return redirect(f"/trust/?{urlencode({'error': str(exc)})}")
    return redirect(f"/trust/?{urlencode({'message': msg})}")


@require_POST
async def trust_pause_all_form(request):
    """Emergency override from the trust page: revert all domains to SUPERVISED."""
    from urllib.parse import urlencode

    await agent_engine.ensure_initialized()
    trust = agent_engine.get_trust()

    reason = request.POST.get("reason", "").strip() or "Triggered from trust page"
    reverted = await trust.pause_all(request.user.id, reason, request.user.username)
    if reverted:
        msg = f"Emergency override: reverted {', '.join(reverted)} to SUPERVISED"
    else:
        msg = "Emergency override: all domains were already SUPERVISED"
    from zebra_agent_web.api.commons_import import resupervise_on_override

    if await resupervise_on_override():
        msg += "; imported workflows ask before each run again"
    return redirect(f"/trust/?{urlencode({'message': msg})}")


@require_POST
async def trust_suggestion_resolve_form(request, suggestion_id):
    """Approve or reject a pending suggestion from the trust page (human-only path)."""
    from urllib.parse import urlencode

    await agent_engine.ensure_initialized()
    trust = agent_engine.get_trust()

    approve = request.POST.get("decision") == "approve"
    try:
        suggestion = await trust.resolve_suggestion(suggestion_id, approve, request.user.username)
    except ValueError as exc:
        return redirect(f"/trust/?{urlencode({'error': str(exc)})}")
    verb = "approved" if approve else "rejected"
    return redirect(
        f"/trust/?{urlencode({'message': f'Suggestion for {suggestion.domain} {verb}'})}"
    )


# =============================================================================
# Values taxonomy curation (#106)
# =============================================================================


async def values_taxonomy_page(request):
    """Curate values-profile tags: promote, reject, demote and merge (#106)."""
    from zebra_agent_web import values_taxonomy as taxonomy

    tags = await sync_to_async(taxonomy.list_tags, thread_sensitive=False)()
    threshold = taxonomy.promotion_threshold()

    sections = []
    for field, label in taxonomy.ValuesTagModel.FIELD_CHOICES:
        field_tags = [t for t in tags if t.field == field]
        sections.append(
            {
                "field": field,
                "label": label,
                "candidates": [t for t in field_tags if t.status == "candidate"],
                "promoted": [t for t in field_tags if t.status == "promoted"],
                "rejected": [t for t in field_tags if t.status == "rejected"],
                "merged": [t for t in field_tags if t.status == "merged"],
                "merge_targets": [
                    t for t in field_tags if t.status in {"seeded", "promoted", "candidate"}
                ],
                "seeded_count": sum(1 for t in field_tags if t.status == "seeded"),
            }
        )

    context = {
        **_identity_context(),
        "sections": sections,
        "threshold": threshold,
        "suggested_count": sum(1 for t in tags if t.suggested),
        "message": request.GET.get("message", ""),
        "error": request.GET.get("error", ""),
    }
    return render(request, "pages/values_taxonomy.html", context)


@require_POST
async def values_taxonomy_action(request):
    """Apply one curation action from the taxonomy page, then redirect back."""
    from zebra_agent_web import values_taxonomy as taxonomy

    action = request.POST.get("action", "")
    field = request.POST.get("field", "")
    slug = request.POST.get("slug", "")
    try:
        if action == "merge":
            target = request.POST.get("target", "")
            await sync_to_async(taxonomy.merge, thread_sensitive=False)(field, slug, target)
            message = f"Merged {slug} into {target}"
        elif action in {"promote", "reject", "demote"}:
            operation = getattr(taxonomy, action)
            tag = await sync_to_async(operation, thread_sensitive=False)(field, slug)
            message = f"{tag.label} is now {tag.status}"
        else:
            raise taxonomy.TaxonomyError(f"Unknown action '{action}'")
    except taxonomy.TaxonomyError as exc:
        return redirect(f"/profile/taxonomy/?{urlencode({'error': str(exc)})}")
    return redirect(f"/profile/taxonomy/?{urlencode({'message': message})}")

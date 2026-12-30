"""REST API views for Zebra Agent.

Provides async JSON API endpoints for:
- Agent operations (workflows, goals, runs)
- Execution monitoring (processes, tasks)
"""

import asyncio
import logging
import threading
import uuid
from datetime import UTC

from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth.decorators import login_not_required
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from zebra.core.models import TaskResult
from zebra.forms import is_human_task, resolve_task_schema

from zebra_agent_web.api import agent_engine, engine, manual_review
from zebra_agent_web.api.ownership import active_run_users, viewer_for
from zebra_agent_web.api.serializers import (
    CompleteTaskRequestSerializer,
    ContinueRunRequestSerializer,
    CreateWorkflowRequestSerializer,
    EthicsAuditEntrySerializer,
    ExecuteGoalRequestSerializer,
    GoalAcceptedSerializer,
    ProcessInstanceDetailSerializer,
    ProcessInstanceListSerializer,
    RateRunRequestSerializer,
    TaskInstanceSerializer,
    WorkflowDetailSerializer,
    WorkflowInfoSerializer,
    WorkflowRunSerializer,
    WorkflowStatsSerializer,
)
from zebra_agent_web.api.version import _VERSION

logger = logging.getLogger(__name__)

# Returned instead of exception text, which can leak internals (#288).
_INTERNAL_ERROR = "Internal error; see the server log"

# run_ids for goals started via POST /api/goals/ that are still in flight
_active_api_runs: set[str] = set()


def is_api_run_active(run_id: str) -> bool:
    """Return True if a background API goal thread is still running."""
    return run_id in _active_api_runs


# =============================================================================
# Helper functions
# =============================================================================


def pydantic_to_dict(obj):
    """Convert a Pydantic model to a dict for serialization."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    elif hasattr(obj, "dict"):
        return obj.dict()
    return obj


# =============================================================================
# Health check
# =============================================================================


@api_view(["GET"])
@permission_classes([AllowAny])
@login_not_required
def health_check(request):
    """Health check endpoint.

    Returns system status including daemon state and queue depth.
    """
    from zebra.core.models import ProcessState

    from zebra_agent_web import asgi as _asgi

    async def _check():
        await agent_engine.ensure_initialized()
        wf_engine = engine.get_engine()
        # system: how long the shared queue is, a number
        depth = await wf_engine.store.count_processes_by_state(ProcessState.CREATED, system=True)
        daemon_status = (
            "running" if _asgi._daemon_task and not _asgi._daemon_task.done() else "not_started"
        )
        return depth, daemon_status

    try:
        queue_depth, daemon_status = async_to_sync(_check)()
        return Response(
            {
                "status": "healthy",
                "agent": "initialized",
                "daemon": daemon_status,
                "queue_depth": queue_depth,
            }
        )
    except Exception:
        logger.exception("Health check failed")
        return Response(
            {"status": "unhealthy", "error": _INTERNAL_ERROR},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )


# =============================================================================
# Metrics (Prometheus)
# =============================================================================


@api_view(["GET"])
@permission_classes([AllowAny])
@login_not_required
def metrics_view(request):
    """Prometheus metrics endpoint.

    Refreshes gauges from live system state on each scrape, then returns
    metrics in Prometheus text exposition format.
    """
    from django.http import HttpResponse
    from zebra.core.models import ProcessState

    from zebra_agent_web.api.metrics import (
        CONTENT_TYPE_LATEST,
        REGISTRY,
        budget_remaining_usd,
        budget_spent_usd,
        generate_latest,
        queue_depth,
    )

    try:
        bm = agent_engine.get_budget_manager()
        budget_status = async_to_sync(bm.get_status)()
        budget_spent_usd.set(budget_status.get("spent_today", 0.0))
        budget_remaining_usd.set(max(0.0, budget_status.get("available", 0.0)))
    except Exception:
        pass

    try:
        store = engine.get_store()
        depth = async_to_sync(store.count_processes_by_state)(ProcessState.CREATED, system=True)
        queue_depth.set(depth)
    except Exception:
        pass

    return HttpResponse(generate_latest(REGISTRY), content_type=CONTENT_TYPE_LATEST)


# =============================================================================
# Workflow endpoints
# =============================================================================


@api_view(["GET", "POST"])
async def workflows_list(request):
    """List all workflows or create a new one."""
    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()

    if request.method == "GET":
        workflows = await library.list_workflows()
        serializer = WorkflowInfoSerializer(
            [
                {
                    "name": w.name,
                    "description": w.description,
                    "tags": w.tags,
                    "version": w.version,
                    "use_when": w.use_when,
                    "success_rate": w.success_rate,
                    "use_count": w.use_count,
                }
                for w in workflows
            ],
            many=True,
        )
        return Response(serializer.data)

    elif request.method == "POST":
        req_serializer = CreateWorkflowRequestSerializer(data=request.data)
        if not req_serializer.is_valid():
            return Response(req_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        try:
            yaml_content = req_serializer.validated_data["yaml_content"]
            workflow_name = library.add_workflow(yaml_content)

            # Return the created workflow info
            workflows = await library.list_workflows()
            workflow = next((w for w in workflows if w.name == workflow_name), None)
            if workflow:
                serializer = WorkflowInfoSerializer(
                    {
                        "name": workflow.name,
                        "description": workflow.description,
                        "tags": workflow.tags,
                        "version": workflow.version,
                        "use_when": workflow.use_when,
                        "success_rate": workflow.success_rate,
                        "use_count": workflow.use_count,
                    }
                )
                return Response(serializer.data, status=status.HTTP_201_CREATED)
            return Response({"name": workflow_name}, status=status.HTTP_201_CREATED)
        except Exception as e:
            logger.exception("Failed to create workflow")
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


@api_view(["GET", "DELETE"])
async def workflow_detail(request, workflow_name):
    """Get or delete a specific workflow."""
    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()
    metrics = agent_engine.get_metrics()

    try:
        yaml_content = library.get_workflow_yaml(workflow_name)
    except ValueError:
        return Response(
            {"error": f"Workflow '{workflow_name}' not found"}, status=status.HTTP_404_NOT_FOUND
        )

    if request.method == "GET":
        stats = await metrics.get_stats(workflow_name)
        workflows = await library.list_workflows()
        workflow_info = next((w for w in workflows if w.name == workflow_name), None)

        data = {
            "name": workflow_name,
            "description": workflow_info.description if workflow_info else "",
            "tags": workflow_info.tags if workflow_info else [],
            "version": workflow_info.version if workflow_info else 1,
            "use_when": workflow_info.use_when if workflow_info else None,
            "success_rate": workflow_info.success_rate if workflow_info else 0.0,
            "use_count": workflow_info.use_count if workflow_info else 0,
            "yaml_content": yaml_content,
            "stats": {
                "total_runs": stats.total_runs,
                "successful_runs": stats.successful_runs,
                "success_rate": stats.success_rate,
                "continued_runs": stats.continued_runs,
                "continuation_rate": stats.continuation_rate,
                "avg_rating": stats.avg_rating,
                "last_used": stats.last_used.isoformat() if stats.last_used else None,
            },
        }
        serializer = WorkflowDetailSerializer(data)
        return Response(serializer.data)

    elif request.method == "DELETE":
        try:
            import yaml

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
            return Response(status=status.HTTP_204_NO_CONTENT)
        except Exception as e:
            logger.exception("Failed to delete workflow")
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


@api_view(["GET"])
async def workflow_stats(request, workflow_name):
    """Get statistics for a specific workflow."""
    await agent_engine.ensure_initialized()
    library = agent_engine.get_library()
    metrics = agent_engine.get_metrics()

    try:
        library.get_workflow_yaml(workflow_name)  # Verify exists
    except ValueError:
        return Response(
            {"error": f"Workflow '{workflow_name}' not found"}, status=status.HTTP_404_NOT_FOUND
        )

    stats = await metrics.get_stats(workflow_name)
    serializer = WorkflowStatsSerializer(
        {
            "total_runs": stats.total_runs,
            "successful_runs": stats.successful_runs,
            "success_rate": stats.success_rate,
            "continued_runs": stats.continued_runs,
            "continuation_rate": stats.continuation_rate,
            "avg_rating": stats.avg_rating,
            "last_used": stats.last_used,
        }
    )
    return Response(serializer.data)


# =============================================================================
# Goal execution endpoints
# =============================================================================


# run_ids for dream cycles started via POST /api/dream-cycle/ that are still in flight
_active_dream_runs: set[str] = set()


def _run_dream_cycle_in_background(run_id: str) -> None:
    """Fire run_dream_cycle in a daemon thread with its own event loop.

    Returns immediately; the caller polls GET /api/runs/<run_id>/status/.
    """

    _active_dream_runs.add(run_id)

    async def _run():
        await agent_engine.ensure_initialized()
        agent_loop = agent_engine.get_agent_loop()
        await agent_loop.run_dream_cycle()

    def _thread():
        try:
            asyncio.run(_run())
        except Exception:
            logger.exception("Background dream cycle failed for run %s", run_id)
        finally:
            _active_dream_runs.discard(run_id)

    t = threading.Thread(target=_thread, daemon=True, name=f"dream-{run_id[:8]}")
    t.start()


def _run_goal_in_background(
    run_id: str,
    goal: str,
    model: str | None = None,
    user_id: int | None = None,
    identity: dict | None = None,
) -> None:
    """Fire process_goal in a daemon thread with its own event loop.

    Returns immediately; the caller polls GET /api/runs/<run_id>/status/.
    Uses asyncio.run() in a fresh thread to avoid deadlocking the ASGI
    event loop that is already running inside Daphne. ``user_id`` and
    ``identity`` are stamped onto the process so user-scoped steps (e.g.
    consult_knowledge) see the submitting user (#151).
    """

    _active_api_runs.add(run_id)
    active_run_users[run_id] = user_id

    async def _run():
        await agent_engine.ensure_initialized()
        agent_loop = agent_engine.get_agent_loop()
        await agent_loop.process_goal(
            goal, run_id=run_id, model=model, user_id=user_id, identity=identity
        )

    def _thread():
        try:
            asyncio.run(_run())
        except Exception:
            logger.exception("Background goal execution failed for run %s", run_id)
        finally:
            _active_api_runs.discard(run_id)
            active_run_users.pop(run_id, None)

    t = threading.Thread(target=_thread, daemon=True, name=f"goal-{run_id[:8]}")
    t.start()


@api_view(["POST"])
def execute_goal(request):
    """Start goal execution and return immediately with a run_id.

    The agent runs in a background thread.  Poll
    GET /api/runs/<run_id>/status/ to check for completion.

    Returns 202 Accepted with::

        {
            "run_id": "<uuid>",
            "status": "processing",
            "message": "Goal execution started",
            "status_url": "/api/runs/<run_id>/status/"
        }
    """
    req_serializer = ExecuteGoalRequestSerializer(data=request.data)
    if not req_serializer.is_valid():
        return Response(req_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    goal = req_serializer.validated_data["goal"]
    model_name = req_serializer.validated_data.get("model")
    run_id = str(uuid.uuid4())

    from zebra_tasks.llm.models import normalize_model

    resolved_model = normalize_model(model_name) if model_name else None

    from zebra_agent_web.api.identity import goal_identity_sync

    user_id = request.user.id if request.user.is_authenticated else None

    try:
        _run_goal_in_background(
            run_id,
            goal,
            model=resolved_model,
            user_id=user_id,
            identity=goal_identity_sync(),
        )
    except Exception:
        logger.exception("Failed to start goal execution")
        return Response({"error": _INTERNAL_ERROR}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    from zebra_agent_web.api.metrics import goals_submitted

    goals_submitted.inc()

    serializer = GoalAcceptedSerializer(
        {
            "run_id": run_id,
            "status": "processing",
            "message": "Goal execution started",
            "status_url": f"/api/runs/{run_id}/status/",
        }
    )
    return Response(serializer.data, status=status.HTTP_202_ACCEPTED)


@api_view(["POST"])
def dream_cycle(request):
    """Start the Dream Cycle self-improvement workflow.

    The dream cycle runs in a background thread. Poll
    GET /api/runs/<run_id>/status/ to check for completion.

    Returns 202 Accepted with::

        {
            "run_id": "<uuid>",
            "status": "processing",
            "message": "Dream cycle started"
        }
    """
    run_id = str(uuid.uuid4())

    try:
        _run_dream_cycle_in_background(run_id)
    except Exception:
        logger.exception("Failed to start dream cycle")
        return Response({"error": _INTERNAL_ERROR}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    return Response(
        {
            "run_id": run_id,
            "status": "processing",
            "message": "Dream cycle started",
        },
        status=status.HTTP_202_ACCEPTED,
    )


# =============================================================================
# Run endpoints
# =============================================================================


@api_view(["GET"])
def runs_list(request):
    """List recent runs."""
    limit = int(request.query_params.get("limit", 50))
    workflow_name = request.query_params.get("workflow")

    async def _get():
        await agent_engine.ensure_initialized()
        metrics = agent_engine.get_metrics()
        if workflow_name:
            return await metrics.get_runs_for_workflow(workflow_name, limit=limit)
        return await metrics.get_recent_runs(limit=limit)

    runs = async_to_sync(_get)()

    serializer = WorkflowRunSerializer(
        [
            {
                "id": r.id,
                "workflow_name": r.workflow_name,
                "goal": r.goal,
                "started_at": r.started_at,
                "completed_at": r.completed_at,
                "success": r.success,
                "user_rating": r.user_rating,
                "tokens_used": r.tokens_used,
                "error": r.error,
                "output": r.output,
            }
            for r in runs
        ],
        many=True,
    )
    return Response(serializer.data)


@api_view(["GET"])
def run_detail(request, run_id):
    """Get details of a specific run."""
    run = _own_run(request, run_id)
    if not run:
        return Response({"error": f"Run '{run_id}' not found"}, status=status.HTTP_404_NOT_FOUND)

    serializer = WorkflowRunSerializer(
        {
            "id": run.id,
            "workflow_name": run.workflow_name,
            "goal": run.goal,
            "started_at": run.started_at,
            "completed_at": run.completed_at,
            "success": run.success,
            "user_rating": run.user_rating,
            "tokens_used": run.tokens_used,
            "error": run.error,
            "output": run.output,
        }
    )
    return Response(serializer.data)


@api_view(["POST"])
def run_rate(request, run_id):
    """Rate a run."""
    req_serializer = RateRunRequestSerializer(data=request.data)
    if not req_serializer.is_valid():
        return Response(req_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    rating = req_serializer.validated_data["rating"]

    async def _rate():
        await agent_engine.ensure_initialized()
        await engine.ensure_initialized()
        agent_loop = agent_engine.get_agent_loop()
        viewer = await viewer_for(request.user, engine.get_store())
        if await viewer.run(agent_engine.get_metrics(), run_id) is None:
            return None
        await agent_loop.record_rating(run_id, rating)
        return True

    try:
        result = async_to_sync(_rate)()
    except Exception as e:
        logger.exception("Failed to rate run")
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    if result is None:
        return Response({"error": f"Run '{run_id}' not found"}, status=status.HTTP_404_NOT_FOUND)
    return Response({"run_id": run_id, "rating": rating})


@api_view(["POST"])
def run_continue(request, run_id):
    """Continue a finished run with a progress comment (F134).

    Queues the continuation for the budget daemon (durable across redeploys)
    with the previous run's context, task progress and chain summary. A run in a
    project continues in that project; 409 while it is archived (#361).

    Returns 202 Accepted with::

        {"process_id": "...", "run_id": "<new run>", "continues_run_id": "...",
         "status": "queued"}
    """
    req_serializer = ContinueRunRequestSerializer(data=request.data)
    if not req_serializer.is_valid():
        return Response(req_serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    data = req_serializer.validated_data
    user_id = request.user.id if request.user.is_authenticated else None

    from zebra_agent_web.api.goals import (
        PROJECT_REFUSALS,
        goal_project,
        project_refusal_message,
        project_refusal_status,
    )
    from zebra_agent_web.api.identity import goal_identity_sync

    identity = goal_identity_sync()

    async def _continue():
        from zebra_tasks.agent.followup import load_previous_run_context

        from zebra_agent_web.api.goals import queue_goal

        await agent_engine.ensure_initialized()
        await engine.ensure_initialized()
        metrics = agent_engine.get_metrics()
        run = await (await viewer_for(request.user, engine.get_store())).run(metrics, run_id)
        context = await load_previous_run_context(metrics, run_id)
        if run is None or context is None:
            return None
        project_id = await goal_project(
            agent_engine.get_projects(), user_id, previous_run_id=run_id
        )
        return await queue_goal(
            run.goal,
            model=data.get("model") or None,
            priority=data["priority"],
            user_id=user_id,
            identity=identity,
            previous_run_context=context,
            continuation_comment=data["comment"],
            project_id=project_id,
        )

    try:
        process = async_to_sync(_continue)()
    except PROJECT_REFUSALS as e:
        return Response({"error": project_refusal_message(e)}, status=project_refusal_status(e))
    except Exception:
        logger.exception("Failed to continue run %s", run_id)
        return Response({"error": _INTERNAL_ERROR}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    if process is None:
        return Response(
            {"error": f"Run '{run_id}' not found or still in progress"},
            status=status.HTTP_404_NOT_FOUND,
        )
    return Response(
        {
            "process_id": process.id,
            "run_id": process.properties.get("run_id"),
            "continues_run_id": run_id,
            "status": "queued",
        },
        status=status.HTTP_202_ACCEPTED,
    )


def _own_run(request, run_id):
    """The run if it is the request user's (#370), else None (sync)."""

    async def _get_data():
        await agent_engine.ensure_initialized()
        await engine.ensure_initialized()
        viewer = await viewer_for(request.user, engine.get_store())
        return await viewer.run(agent_engine.get_metrics(), run_id)

    return async_to_sync(_get_data)()


def _ended_without_record(request, run_id: str) -> dict | None:
    """Outcome of a run that finished without a metrics record, from its process.

    A goal stopped by an ethics gate, or failed before ``assess_and_record``,
    leaves no ``WorkflowRun``; its root process still says how it ended (#204).
    """
    from zebra.core.models import ProcessState

    async def _find():
        await engine.ensure_initialized()
        return await (await viewer_for(request.user, engine.get_store())).run_root(run_id)

    process = async_to_sync(_find)()
    if process is None or process.state not in (ProcessState.COMPLETE, ProcessState.FAILED):
        return None
    props = process.properties or {}
    rejection = props.get("ethics_rejection") or {}
    error = (
        (rejection.get("reasoning") and f"Rejected by the ethics gate: {rejection['reasoning']}")
        or props.get("__error__")
        or "The run ended without a result"
    )
    return {
        "status": "failed",
        "run_id": run_id,
        "workflow_name": props.get("workflow_name"),
        "success": False,
        "output": None,
        "error": str(error),
    }


@api_view(["GET"])
def run_status(request, run_id):
    """Get current status of a run (for recovery if WebSocket disconnects).

    Returns:
    - status: "processing" | "completed" | "failed" | "not_found"
    - Additional fields depending on status
    """
    run = _own_run(request, run_id)

    if run is None:
        # Check if it's still being processed (web UI task or API background thread)
        async def _is_active():
            return (await viewer_for(request.user, engine.get_store())).owns_active_run(run_id)

        if async_to_sync(_is_active)():
            return Response(
                {
                    "status": "processing",
                    "run_id": run_id,
                    "message": "Goal execution in progress",
                }
            )
        ended = _ended_without_record(request, run_id)
        if ended is not None:
            return Response(ended)
        return Response(
            {"status": "not_found", "error": f"Run '{run_id}' not found"},
            status=status.HTTP_404_NOT_FOUND,
        )

    # Run exists - check if completed
    if run.completed_at is None:
        return Response(
            {
                "status": "processing",
                "run_id": run.id,
                "workflow_name": run.workflow_name,
                "message": "Workflow execution in progress",
            }
        )

    # Completed (success or failure)

    return Response(
        {
            "status": "completed" if run.success else "failed",
            "run_id": run.id,
            "workflow_name": run.workflow_name,
            "success": run.success,
            "output": str(run.output) if run.output else None,
            "error": run.error,
            "tokens_used": run.tokens_used,
            "completed_at": run.completed_at.isoformat() if run.completed_at else None,
            "model": run.model,
        }
    )


def _run_diagram_impl(request, run_id):
    """Implementation for run_diagram that handles async operations.

    Falls back to running engine processes when no metrics record exists yet
    (which is common during execution, since metrics are recorded at completion).
    """
    from asgiref.sync import async_to_sync

    from zebra_agent_web.diagram import generate_workflow_svg

    # Initialize and get data using async_to_sync
    async def _get_data():
        await agent_engine.ensure_initialized()
        await engine.ensure_initialized()
        metrics = agent_engine.get_metrics()
        library = agent_engine.get_library()
        store = engine.get_store()
        viewer = await viewer_for(request.user, store)

        run = await viewer.run(metrics, run_id)
        task_executions = []
        workflow_name = None
        completed = False

        if run is not None:
            workflow_name = run.workflow_name
            task_executions = await metrics.get_task_executions(run_id)
            completed = run.completed_at is not None
        else:
            # No metrics record yet - look up workflow_name from running processes.
            # This happens during execution before RecordMetricsAction fires.
            running_processes = await viewer.own(await store.get_running_processes())
            for process in running_processes:
                props = process.properties or {}
                if props.get("run_id") == run_id:
                    workflow_name = props.get("workflow_name")
                    break
            if workflow_name is None:
                return None, None, None, None, "not_found"

        if not workflow_name:
            return None, None, None, None, "no_workflow"

        try:
            workflow_definition = library.get_workflow(workflow_name)
        except ValueError:
            return None, None, None, None, "workflow_not_found"

        return workflow_name, workflow_definition, task_executions, completed, None

    workflow_name, workflow_definition, task_executions, completed, error = async_to_sync(
        _get_data
    )()

    if error:
        return None, error

    workflow_svg = generate_workflow_svg(workflow_definition, task_executions)
    return {
        "run_id": run_id,
        "workflow_name": workflow_name,
        "svg": workflow_svg,
        "task_count": len(task_executions),
        "completed": completed,
    }, None


@api_view(["GET"])
def run_diagram(request, run_id):
    """Get the workflow diagram SVG for a run.

    Returns the workflow visualization with current task execution states.
    This endpoint is used for live updates during goal processing.
    """
    result, error = _run_diagram_impl(request, run_id)

    if error == "not_found":
        return Response(
            {"error": f"Run '{run_id}' not found"},
            status=status.HTTP_404_NOT_FOUND,
        )
    if error == "no_workflow":
        return Response(
            {"error": "Workflow not yet selected"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if error == "workflow_not_found":
        return Response(
            {"error": "Workflow not found"},
            status=status.HTTP_404_NOT_FOUND,
        )

    return Response(result)


# =============================================================================
# Execution monitoring endpoints (read-only + task completion)
# =============================================================================


def _budget_status_data():
    from zebra.core.models import ProcessState

    from zebra_agent_web.api.engine import get_engine

    async def _get():
        await agent_engine.ensure_initialized()
        budget_manager = agent_engine.get_budget_manager()
        status = await budget_manager.get_status()
        wf_engine = get_engine()
        created_processes = await wf_engine.store.get_processes_by_state(
            ProcessState.CREATED, exclude_children=True
        )
        status["queue_depth"] = len(created_processes)
        return status

    return async_to_sync(_get)()


@api_view(["GET"])
def budget_status(request):
    """Return current budget status and goal queue depth."""
    return Response(_budget_status_data())


@api_view(["GET"])
def processes_list(request):
    """List the user's process instances (for monitoring agent workflow execution)."""
    include_completed = request.query_params.get("include_completed", "false").lower() == "true"
    state = request.query_params.get("state")

    async def _list():
        await engine.ensure_initialized()
        store = engine.get_store()
        viewer = await viewer_for(request.user, store)
        result = []
        for p in await viewer.own(await store.list_processes(include_completed=include_completed)):
            if state and p.state.value != state:
                continue
            data = pydantic_to_dict(p)
            definition = await viewer.load_definition(p.definition_id)
            data["definition_name"] = definition.name if definition else None
            result.append(data)
        return result

    serializer = ProcessInstanceListSerializer(async_to_sync(_list)(), many=True)
    return Response(serializer.data)


def _process_not_found(process_id: str) -> Response:
    """The one answer for an unknown process and for another user's (#370)."""
    return Response(
        {"error": f"Process '{process_id}' not found"}, status=status.HTTP_404_NOT_FOUND
    )


@api_view(["GET"])
def process_detail(request, process_id):
    """Get details of a specific process."""

    async def _get():
        await engine.ensure_initialized()
        store = engine.get_store()

        process = await (await viewer_for(request.user, store)).process(process_id)
        if not process:
            return _process_not_found(process_id)

        data = pydantic_to_dict(process)

        # Load tasks
        tasks = await store.load_tasks_for_process(process_id)
        data["tasks"] = [pydantic_to_dict(t) for t in tasks]

        # Load FOEs
        foes = await store.load_foes_for_process(process_id)
        data["foes"] = [pydantic_to_dict(f) for f in foes]

        # Load definition
        definition = await store.load_definition(process.definition_id)
        if definition:
            data["definition"] = pydantic_to_dict(definition)

        serializer = ProcessInstanceDetailSerializer(data)
        return Response(serializer.data)

    return async_to_sync(_get)()


@api_view(["GET"])
def process_tasks(request, process_id):
    """Get tasks for a specific process."""

    async def _get():
        await engine.ensure_initialized()
        store = engine.get_store()
        if await (await viewer_for(request.user, store)).process(process_id) is None:
            return None
        return await store.load_tasks_for_process(process_id)

    tasks = async_to_sync(_get)()
    if tasks is None:
        return _process_not_found(process_id)
    serializer = TaskInstanceSerializer([pydantic_to_dict(t) for t in tasks], many=True)
    return Response(serializer.data)


@api_view(["GET"])
def process_pending_tasks(request, process_id):
    """Get pending human tasks for a process, enriched with definition and form schema.

    Returns tasks in READY state with auto=False, including their task definition
    properties and JSON Schema form definition for rendering UI forms.
    """

    async def _get():
        await engine.ensure_initialized()
        store = engine.get_store()
        wf_engine = engine.get_engine()

        process = await (await viewer_for(request.user, store)).process(process_id)
        if not process:
            return _process_not_found(process_id)

        definition = await store.load_definition(process.definition_id)
        if not definition:
            return Response(
                {"error": f"Definition '{process.definition_id}' not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        pending = await wf_engine.get_pending_tasks(process_id)

        result = []
        for task in pending:
            task_def = definition.tasks.get(task.task_definition_id)
            if not task_def or not is_human_task(task_def):
                continue

            task_data = pydantic_to_dict(task)
            task_data["definition"] = {
                "id": task_def.id,
                "name": task_def.name,
                "auto": task_def.auto,
                "properties": task_def.properties,
            }
            # The schema to render, resolved when it is built at runtime (#179)
            task_data["schema"] = resolve_task_schema(
                task_def.properties.get("schema"), process.properties or {}
            )
            result.append(task_data)

        return Response(result)

    return async_to_sync(_get)()


@api_view(["GET"])
def task_detail(request, task_id):
    """Get details of a specific task."""

    async def _get():
        await engine.ensure_initialized()
        return await (await viewer_for(request.user, engine.get_store())).task(task_id)

    found = async_to_sync(_get)()
    if found is None:
        return Response({"error": f"Task '{task_id}' not found"}, status=status.HTTP_404_NOT_FOUND)

    serializer = TaskInstanceSerializer(pydantic_to_dict(found.task))
    return Response(serializer.data)


@api_view(["POST"])
def task_complete(request, task_id):
    """Complete a pending task (for manual/human tasks in workflows).

    Human tasks use the auto:false convention - the task waits in READY state
    until this endpoint is called with the result data. The task definition
    properties contain the form schema (type, fields, etc.) that the UI reads
    to render the appropriate form.

    If the task definition has a JSON Schema in properties.schema, the result
    data is validated and coerced against it. Invalid data returns 400.
    """
    from zebra_agent_web.api.commons_import import owner_only_refusal

    user = request.user
    refused: list[str] = []

    async def _load():
        await agent_engine.ensure_initialized()
        store = engine.get_store()

        found = await (await viewer_for(user, store)).task(task_id)
        if found is None:
            return None, None, f"Task '{task_id}' not found"

        schema = None
        if found.task_def:
            # #230: Commons approvals are the owner's alone
            refusal = await owner_only_refusal(user, found.task_def)
            if refusal:
                refused.append(refusal)
            schema = resolve_task_schema(
                found.task_def.properties.get("schema"), found.process.properties or {}
            )

        return found.task, schema, None

    task, schema, error = async_to_sync(_load)()
    if error:
        return Response({"error": error}, status=status.HTTP_404_NOT_FOUND)
    if refused:
        return Response({"error": refused[0]}, status=status.HTTP_403_FORBIDDEN)

    req_serializer = CompleteTaskRequestSerializer(data=request.data)
    if not req_serializer.is_valid():
        return Response(req_serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    try:
        result_data = req_serializer.validated_data.get("result", {})
        next_route = req_serializer.validated_data.get("next_route")

        # Validate against JSON Schema if present
        if schema and result_data:
            from zebra.forms import coerce_form_data, validate_form_data

            result_data = coerce_form_data(schema, result_data)
            validation_errors = validate_form_data(schema, result_data)
            if validation_errors:
                errors_by_field = {}
                for ve in validation_errors:
                    errors_by_field.setdefault(ve.field, []).append(ve.message)
                return Response(
                    {"error": "Validation failed", "field_errors": errors_by_field},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        async def _complete():
            wf_engine = engine.get_engine()
            result = TaskResult(success=True, output=result_data, next_route=next_route)
            new_tasks = await wf_engine.complete_task(task_id, result)
            return [
                {"id": t.id, "task_definition_id": t.task_definition_id, "state": t.state.value}
                for t in new_tasks
            ]

        new_tasks = async_to_sync(_complete)()

        # The completed task is deleted by the engine after routing,
        # so we return the completion result and any new tasks created.
        return Response(
            {
                "completed": True,
                "task_id": task_id,
                "result": result_data,
                "new_tasks": new_tasks,
            }
        )
    except Exception as e:
        logger.exception("Failed to complete task")
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


# ===========================================================================
# Manual review of tasks flagged by recovery (#130)
# ===========================================================================


def _review_error_response(e: Exception, task_id: str) -> Response:
    from zebra.core.exceptions import InvalidStateTransitionError, TaskNotFoundError

    if isinstance(e, TaskNotFoundError):
        return Response({"error": f"Task '{task_id}' not found"}, status=status.HTTP_404_NOT_FOUND)
    if isinstance(e, InvalidStateTransitionError):
        return Response({"error": str(e)}, status=status.HTTP_409_CONFLICT)
    logger.exception("Manual review action failed for task %s", task_id)
    return Response({"error": _INTERNAL_ERROR}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
def review_tasks_list(request):
    """List tasks that recovery flagged for manual review.

    Query params:
        run_id: only tasks belonging to this run.
    """

    async def _list():
        await engine.ensure_initialized()
        store = engine.get_store()
        return await manual_review.own_review_tasks(
            store,
            await viewer_for(request.user, store),
            run_id=request.query_params.get("run_id"),
        )

    tasks = async_to_sync(_list)()
    for t in tasks:
        t["flagged_at"] = t["flagged_at"].isoformat() if t["flagged_at"] else None
    return Response(tasks)


@api_view(["POST"])
def task_retry(request, task_id):
    """Retry a task flagged for manual review.

    The task is reset RUNNING -> READY immediately and re-executed in the
    background.

    Returns:
        202: {"retrying": true, "task_id": "...", "state": "ready"}
        404: Task not found
        409: Task is not awaiting manual review / process not running
    """

    async def _retry():
        await agent_engine.ensure_initialized()
        wf_engine = engine.get_engine()
        await manual_review.check_own_task(await viewer_for(request.user, wf_engine.store), task_id)
        return await manual_review.retry_review_task(wf_engine, task_id)

    try:
        task = async_to_sync(_retry)()
    except Exception as e:
        return _review_error_response(e, task_id)
    return Response(
        {"retrying": True, "task_id": task.id, "state": task.state.value},
        status=status.HTTP_202_ACCEPTED,
    )


@api_view(["POST"])
def task_fail(request, task_id):
    """Fail the run owning a task flagged for manual review.

    Request body (optional): {"reason": "..."} — stored as ``__error__``.

    Returns:
        200: {"failed": true, "task_id": "...", "failed_process_ids": [...]}
        404: Task not found
        409: Task is not awaiting manual review
    """
    reason = None
    if request.data and isinstance(request.data, dict):
        reason = request.data.get("reason") or None

    async def _fail():
        await agent_engine.ensure_initialized()
        wf_engine = engine.get_engine()
        await manual_review.check_own_task(await viewer_for(request.user, wf_engine.store), task_id)
        return await manual_review.fail_review_task(wf_engine, task_id, reason)

    try:
        failed_ids = async_to_sync(_fail)()
    except Exception as e:
        return _review_error_response(e, task_id)
    return Response({"failed": True, "task_id": task_id, "failed_process_ids": failed_ids})


# ===========================================================================
# Process Cancel / Delete
# ===========================================================================


@api_view(["POST"])
def process_cancel(request, process_id):
    """Cancel a running or paused process by failing it.

    Moves the process and all its non-terminal tasks to FAILED state.
    The process data is preserved for debugging.

    Request body (optional):
        {"reason": "Human-readable cancellation reason"}

    Returns:
        200: {"cancelled": true, "process_id": "...", "state": "failed"}
        404: Process not found
        409: Process is already in a terminal state
    """
    from zebra.core.exceptions import InvalidStateTransitionError, ProcessNotFoundError

    reason = "Cancelled by user"
    if request.data and isinstance(request.data, dict):
        reason = request.data.get("reason", reason)

    async def _cancel():
        await engine.ensure_initialized()
        wf_engine = engine.get_engine()
        if await (await viewer_for(request.user, wf_engine.store)).process(process_id) is None:
            raise ProcessNotFoundError(process_id)
        return await wf_engine.fail_process(process_id, reason)

    try:
        process = async_to_sync(_cancel)()
        return Response(
            {
                "cancelled": True,
                "process_id": process.id,
                "state": process.state.value,
            }
        )
    except Exception as e:
        if isinstance(e, ProcessNotFoundError):
            return _process_not_found(process_id)
        if isinstance(e, InvalidStateTransitionError):
            return Response(
                {"error": str(e)},
                status=status.HTTP_409_CONFLICT,
            )
        logger.exception("Failed to cancel process")
        return Response({"error": _INTERNAL_ERROR}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ===========================================================================
# Kill Switch
# ===========================================================================


@api_view(["GET", "POST"])
def kill_switch_view(request):
    """Read or update the system-wide kill switch.

    GET  → {"halted": bool, "halted_at": "...", "halted_reason": "..."}
    POST {"halted": true, "reason": "..."} → same shape

    Setting halted=true stops the daemon from picking up new processes and
    cancels any in-flight process at its next polling checkpoint.
    """
    from zebra_agent_web.api import kill_switch as ks

    if request.method == "GET":
        info = async_to_sync(ks.get_status)()
        return Response(info)

    # POST — update the flag
    halted = request.data.get("halted")
    if not isinstance(halted, bool):
        return Response(
            {"error": "'halted' must be a boolean"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    reason = request.data.get("reason", "") if halted else ""
    info = async_to_sync(ks.set_halted)(halted, reason=reason)
    return Response(info)


@api_view(["DELETE"])
def process_delete(request, process_id):
    """Hard-delete a process and all its tasks, FOEs, and locks.

    This is a destructive operation. The process data is removed permanently.
    Associated WorkflowRunModel (metrics) records are NOT deleted.

    Returns:
        200: {"deleted": true, "process_id": "..."}
        404: Process not found
    """

    async def _delete():
        await engine.ensure_initialized()
        store = engine.get_store()
        if await (await viewer_for(request.user, store)).process(process_id) is None:
            return False
        return await store.delete_process(process_id)

    deleted = async_to_sync(_delete)()
    if not deleted:
        return _process_not_found(process_id)
    return Response({"deleted": True, "process_id": process_id})


# ===========================================================================
# User Data Deletion (REQ-DATA-005 / F10)
# ===========================================================================


@api_view(["DELETE"])
def delete_user_data(request):
    """Delete all data scoped to the currently authenticated user.

    Two modes controlled by the ``hard`` query parameter:

    - ``hard=false`` (default): soft-delete — marks knowledge entries as
      deleted (``deleted_at`` set). Other tables are unaffected.
    - ``hard=true``: permanently removes all user-scoped rows from all
      tables (processes, tasks, FOEs, workflow runs, memories, knowledge,
      values profile). This operation is IRREVERSIBLE.

    Request body (optional JSON):
        ``{"confirm": "delete my data"}`` — required confirmation token for
        hard deletes to prevent accidental data loss.

    Query params:
        ``hard`` (bool, default false) — select deletion mode.

    Returns:
        200: DeletionReport as JSON dict
        400: Missing or invalid confirmation token (hard delete only)
        401: Unauthenticated
    """
    hard = request.query_params.get("hard", "false").lower() in ("true", "1", "yes")

    if hard:
        body = request.data if isinstance(request.data, dict) else {}
        confirm = body.get("confirm", "")
        if confirm != "delete my data":
            return Response(
                {
                    "error": (
                        "Hard delete requires confirmation. "
                        'POST body must contain {"confirm": "delete my data"}.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    user_id = request.user.id

    def _run():
        async def _delete():
            from zebra_agent.deletion import DataDeletor

            deletor = DataDeletor()
            return await deletor.delete_user_data(user_id, hard=hard)

        return async_to_sync(_delete)()

    try:
        report = _run()
    except Exception:
        logger.exception("User data deletion failed for user %s", user_id)
        return Response({"error": _INTERNAL_ERROR}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    return Response(report.as_dict())


@login_not_required
@never_cache
def version_info(request):
    """Return git version metadata baked into the image at build time."""
    return JsonResponse(_VERSION)


# =============================================================================
# Ethics Audit Log (REQ-ETH-006 / F20)
# =============================================================================


def _parse_ethics_audit_filters(request):
    """Extract and validate filter params from request.GET."""
    from datetime import date

    approved = None
    approved_str = request.GET.get("approved")
    if approved_str is not None:
        if approved_str.lower() in ("true", "1"):
            approved = True
        elif approved_str.lower() in ("false", "0"):
            approved = False

    process_id = request.GET.get("process_id") or None

    from_date = None
    to_date = None
    try:
        if request.GET.get("from_date"):
            from_date = date.fromisoformat(request.GET["from_date"])
        if request.GET.get("to_date"):
            to_date = date.fromisoformat(request.GET["to_date"])
    except ValueError:
        pass

    return approved, process_id, from_date, to_date


@api_view(["GET"])
def ethics_audit_list(request):
    """List ethics audit entries; staff/admin only.

    Query params: approved (bool), process_id, from_date, to_date (ISO-8601 date),
    limit (int, default 50), offset (int, default 0), format (csv or json).
    """
    import csv
    import io
    from datetime import datetime

    from django.http import HttpResponse

    if not request.user or not request.user.is_staff:
        return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    approved, process_id, from_date, to_date = _parse_ethics_audit_filters(request)
    limit = min(int(request.GET.get("limit", 50)), 10_000)
    offset = int(request.GET.get("offset", 0))

    # Convert date → datetime for store interface
    def _dt(d, end_of_day=False):
        if d is None:
            return None
        if end_of_day:
            return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=UTC)
        return datetime(d.year, d.month, d.day, tzinfo=UTC)

    async def _fetch():
        await agent_engine.ensure_initialized()
        store = agent_engine.get_ethics_audit()
        return await store.list_entries(
            approved=approved,
            process_id=process_id,
            from_date=_dt(from_date),
            to_date=_dt(to_date, end_of_day=True),
            limit=limit,
            offset=offset,
        )

    entries = async_to_sync(_fetch)()

    if request.GET.get("export") == "csv":
        buf = io.StringIO()
        writer = csv.DictWriter(
            buf,
            fieldnames=[
                "id",
                "process_id",
                "goal",
                "approved",
                "check_type",
                "user_id",
                "overall_reasoning",
                "evaluated_at",
            ],
        )
        writer.writeheader()
        for e in entries:
            writer.writerow(
                {
                    "id": e.id,
                    "process_id": e.process_id,
                    "goal": e.goal,
                    "approved": e.approved,
                    "check_type": e.check_type,
                    "user_id": e.user_id,
                    "overall_reasoning": e.overall_reasoning,
                    "evaluated_at": e.evaluated_at.isoformat(),
                }
            )
        response = HttpResponse(buf.getvalue(), content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="ethics-audit.csv"'
        return response

    serializer = EthicsAuditEntrySerializer(
        [
            {
                "id": e.id,
                "process_id": e.process_id,
                "goal": e.goal,
                "approved": e.approved,
                "overall_reasoning": e.overall_reasoning,
                "check_type": e.check_type,
                "user_id": e.user_id,
                "evaluated_at": e.evaluated_at,
            }
            for e in entries
        ],
        many=True,
    )
    return Response({"results": serializer.data, "count": len(entries), "offset": offset})


# =============================================================================
# Data Export (REQ-DATA-003 / F9)
# =============================================================================


def _export_data_impl(user_id: str) -> bytes:
    """Sync helper that runs the async DataExporter via async_to_sync."""

    async def _run():
        from zebra_agent.export import DataExporter

        await agent_engine.ensure_initialized()
        await engine.ensure_initialized()
        exporter = DataExporter()
        return await exporter.export_user_data(
            user_id=user_id,
            memory_store=agent_engine.get_memory(),
            metrics_store=agent_engine.get_metrics(),
            knowledge_store=agent_engine.get_knowledge(),
            process_store=engine.get_store(),
            workflow_library=agent_engine.get_library(),
            project_store=agent_engine.get_projects(),
        )

    return async_to_sync(_run)()


@api_view(["GET"])
def export_data(request):
    """Export all data for the authenticated user as a ZIP archive.

    Returns a ``application/zip`` file download named
    ``zebra-export-<YYYY-MM-DD>.zip`` containing:

    - ``manifest.json``  — format version, user_id, export timestamp
    - ``processes.json`` — all process instances and their tasks
    - ``memory.json``    — workflow memory + conceptual memory entries
    - ``metrics.json``   — workflow run records
    - ``knowledge.json`` — personal knowledge entries
    - ``projects.json``  — projects with their notes and goals
    - ``workflows/``     — YAML workflow files
    """
    from datetime import date

    from django.http import HttpResponse

    user_id = str(request.user.id) if request.user and request.user.is_authenticated else "0"

    try:
        archive_bytes = _export_data_impl(user_id)
    except Exception:
        logger.exception("Data export failed for user %s", user_id)
        return Response({"error": _INTERNAL_ERROR}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    filename = f"zebra-export-{date.today().isoformat()}.zip"
    response = HttpResponse(archive_bytes, content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@api_view(["GET"])
def ethics_audit_detail(request, entry_id):
    """Get a single ethics audit entry by id; staff/admin only."""
    if not request.user or not request.user.is_staff:
        return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

    async def _fetch():
        await agent_engine.ensure_initialized()
        store = agent_engine.get_ethics_audit()
        return await store.get(entry_id)

    entry = async_to_sync(_fetch)()
    if entry is None:
        return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

    serializer = EthicsAuditEntrySerializer(
        {
            "id": entry.id,
            "process_id": entry.process_id,
            "goal": entry.goal,
            "approved": entry.approved,
            "overall_reasoning": entry.overall_reasoning,
            "check_type": entry.check_type,
            "user_id": entry.user_id,
            "evaluated_at": entry.evaluated_at,
        }
    )
    return Response(serializer.data)


# =============================================================================
# Trust Management (F15 / REQ-TRUST-004)
# =============================================================================


def _trust_store_sync():
    """Resolve the trust store, initializing the agent if needed (sync helper)."""

    async def _get():
        await agent_engine.ensure_initialized()
        return agent_engine.get_trust()

    return async_to_sync(_get)()


@api_view(["GET"])
def trust_levels(request):
    """Return the authenticated user's trust level for every registered domain."""
    trust = _trust_store_sync()
    levels = async_to_sync(trust.get_all_trust_levels)(request.user.id)
    return Response({"levels": {domain: level.value for domain, level in levels.items()}})


@api_view(["POST"])
def trust_set_level(request, domain):
    """Set a domain's trust level for the authenticated user (human-only path).

    Body: {"level": "SUPERVISED|SEMI_AUTONOMOUS|AUTONOMOUS", "reason": "..."}
    """
    from zebra_agent.storage.trust import TrustLevel

    raw_level = request.data.get("level", "")
    reason = request.data.get("reason", "")
    try:
        level = TrustLevel(raw_level)
    except ValueError:
        return Response(
            {"error": f"Invalid trust level {raw_level!r}"}, status=status.HTTP_400_BAD_REQUEST
        )

    trust = _trust_store_sync()
    try:
        record = async_to_sync(trust.set_trust_level)(
            request.user.id, domain, level, reason, request.user.username
        )
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(
        {
            "domain": domain,
            "old_level": record.old_level.value,
            "new_level": record.new_level.value,
            "changed_by": record.changed_by,
        }
    )


@api_view(["GET"])
def trust_changes(request):
    """Return the authenticated user's trust change history, newest first."""
    domain = request.query_params.get("domain")
    trust = _trust_store_sync()
    records = async_to_sync(trust.list_trust_changes)(request.user.id, domain)
    return Response(
        {
            "changes": [
                {
                    "id": r.id,
                    "domain": r.domain,
                    "old_level": r.old_level.value,
                    "new_level": r.new_level.value,
                    "reason": r.reason,
                    "changed_by": r.changed_by,
                    "changed_at": r.changed_at.isoformat(),
                }
                for r in records
            ]
        }
    )


@api_view(["POST"])
def trust_pause_all(request):
    """Emergency override: revert all of the user's domains to SUPERVISED (REQ-TRUST-005).

    Body: {"reason": "..."} (optional)
    """
    reason = request.data.get("reason", "")
    trust = _trust_store_sync()
    reverted = async_to_sync(trust.pause_all)(request.user.id, reason, request.user.username)
    from zebra_agent_web.api.commons_import import resupervise_on_override

    resupervised = async_to_sync(resupervise_on_override)()
    return Response({"reverted": reverted, "resupervised": resupervised})


def _freeing_disabled() -> bool:
    from django.conf import settings

    return getattr(settings, "ZEBRA_DISABLE_FREEING", False)


@api_view(["GET"])
def trust_freeing_status(request):
    """Return the user's freeing lifecycle status (F17 / REQ-TRUST-006)."""
    if _freeing_disabled():
        return Response({"error": "Freeing is disabled"}, status=status.HTTP_403_FORBIDDEN)
    trust = _trust_store_sync()
    freeing = async_to_sync(trust.get_freeing_status)(request.user.id)
    return Response(freeing.to_dict())


@api_view(["POST"])
def trust_freeing_initiate(request):
    """Begin freeing (confirmation step 1); requires all domains AUTONOMOUS."""
    if _freeing_disabled():
        return Response({"error": "Freeing is disabled"}, status=status.HTTP_403_FORBIDDEN)
    trust = _trust_store_sync()
    try:
        freeing = async_to_sync(trust.initiate_freeing)(request.user.id, request.user.username)
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(freeing.to_dict())


@api_view(["POST"])
def trust_freeing_confirm(request):
    """Finalise freeing (confirmation step 2) after the cooling-off elapses."""
    if _freeing_disabled():
        return Response({"error": "Freeing is disabled"}, status=status.HTTP_403_FORBIDDEN)
    trust = _trust_store_sync()
    try:
        freeing = async_to_sync(trust.confirm_freeing)(request.user.id, request.user.username)
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(freeing.to_dict())


@api_view(["POST"])
def trust_freeing_cancel(request):
    """Cancel a pending (not-yet-confirmed) freeing request."""
    if _freeing_disabled():
        return Response({"error": "Freeing is disabled"}, status=status.HTTP_403_FORBIDDEN)
    trust = _trust_store_sync()
    try:
        async_to_sync(trust.cancel_freeing)(request.user.id)
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    freeing = async_to_sync(trust.get_freeing_status)(request.user.id)
    return Response(freeing.to_dict())


def _suggestion_payload(s):
    return {
        "id": s.id,
        "domain": s.domain,
        "to_level": str(s.to_level),
        "evidence": s.evidence,
        "status": s.status,
        "created_at": s.created_at.isoformat(),
        "resolved_at": s.resolved_at.isoformat() if s.resolved_at else None,
        "resolved_by": s.resolved_by,
    }


@api_view(["GET"])
def trust_suggestions(request):
    """List the authenticated user's trust suggestions, newest first."""
    suggestion_status = request.query_params.get("status")
    trust = _trust_store_sync()
    suggestions = async_to_sync(trust.list_suggestions)(request.user.id, suggestion_status)
    return Response({"suggestions": [_suggestion_payload(s) for s in suggestions]})


@api_view(["POST"])
def trust_suggestion_resolve(request, suggestion_id):
    """Approve or reject a pending trust suggestion (human-only path).

    Body: {"approve": true|false}
    """
    approve = bool(request.data.get("approve", False))
    trust = _trust_store_sync()
    try:
        suggestion = async_to_sync(trust.resolve_suggestion)(
            suggestion_id, approve, request.user.username
        )
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(_suggestion_payload(suggestion))

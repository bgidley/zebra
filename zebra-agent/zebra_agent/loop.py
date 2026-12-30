"""Main agent loop - orchestrates workflow selection, execution, and learning.

This module implements the agent loop as a Zebra workflow. The AgentLoop class
is a thin wrapper that runs the "Agent Main Loop" workflow, which handles:
1. Memory and personal-knowledge consultation
2. Ethics input gate
3. Workflow selection via LLM (creating a workflow or variant if needed)
4. Concern flagging and ethics plan review
5. Workflow execution
6. Assessment, metrics recording and memory updates
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from zebra.core.engine import WorkflowEngine
from zebra.core.models import ProcessState, TaskState
from zebra.storage.viewer import as_viewer
from zebra_tasks.agent.project_context import is_project_run, shareable_feedback
from zebra_tasks.agent.user_context import PROJECT_ID_KEY
from zebra_tasks.compute.sandbox import describe_contract
from zebra_tasks.launch import create_library_process

from zebra_agent.human_tasks import find_pending_human_task
from zebra_agent.library import WorkflowLibrary, list_goal_workflows
from zebra_agent.metrics import record_run_totals
from zebra_agent.postmortem import LOW_RATING_MAX, postmortem_failed_goal, start_postmortem
from zebra_agent.project_goals import create_goal_process
from zebra_agent.storage.interfaces import (
    MemoryStore,
    MetricsStore,
    PersonalKnowledgeStore,
    ProfileStore,
)

logger = logging.getLogger(__name__)

# Default bound (seconds) on one goal's full Agent Main Loop run (#142). The
# goal workflow itself is bounded separately by execute_workflow's ``timeout``.
DEFAULT_GOAL_TIMEOUT = 900.0

# Dream cycles analyse and rewrite workflows, so they get their own bound.
DREAM_CYCLE_TIMEOUT = 600.0

# Type for progress callback: receives event name and data dict
ProgressCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass
class AgentResult:
    """Result of processing a goal."""

    run_id: str
    workflow_name: str
    goal: str
    output: Any
    success: bool
    tokens_used: int = 0
    error: str | None = None
    created_new_workflow: bool = False
    # True when the loop is parked on a human task (e.g. an ethics dilemma form);
    # the goal continues once the task is completed (#141).
    awaiting_input: bool = False
    # Set when an ethics gate rejected the goal: {gate, reasoning, concerns} (#143)
    ethics_rejection: dict[str, Any] | None = None


class AgentLoop:
    """
    Main agent loop: select → run → evaluate → learn.

    This class orchestrates goal processing by running the "Agent Main Loop"
    workflow, which declaratively handles all steps of the agent loop.

    The workflow-based approach ensures:
    - Each step is a composable subworkflow
    - Steps can be individually tested and modified
    - The loop logic is visible and editable as YAML
    - Progress tracking is built into the workflow engine
    """

    def __init__(
        self,
        library: WorkflowLibrary,
        engine: WorkflowEngine,
        metrics: MetricsStore,
        memory: MemoryStore | None = None,
        profile: ProfileStore | None = None,
        knowledge: PersonalKnowledgeStore | None = None,
        model: str | None = None,
        goal_timeout: float = DEFAULT_GOAL_TIMEOUT,
    ):
        """
        Initialize the agent loop.

        Args:
            library: Workflow library for loading/storing workflows
            engine: Zebra workflow engine for execution
            metrics: Metrics store for recording run history
            memory: Agent memory store for context (optional)
            profile: Values-profile store (optional, F18)
            model: Default model tier (low / medium / high / max); None means medium
            goal_timeout: Max seconds a goal's auto-task chain may run before the
                process is failed (#142). Time waiting on a human task is not
                counted against it.
        """
        self.library = library
        self.engine = engine
        self.metrics = metrics
        self.memory = memory
        self.profile = profile
        self.knowledge = knowledge
        self.model = model
        self.goal_timeout = goal_timeout
        # Fire-and-forget work (low-rating postmortems, #175), kept referenced until done.
        self._background_tasks: set[asyncio.Task] = set()

        # Inject stores into engine extras for task actions to use
        # These are non-serializable objects that can't go in process properties
        self.engine.extras["__memory_store__"] = memory
        self.engine.extras["__metrics_store__"] = metrics
        self.engine.extras["__profile_store__"] = profile
        self.engine.extras["__knowledge_store__"] = knowledge
        self.engine.extras["__workflow_library__"] = library
        self.engine.extras["__python_sandbox__"] = describe_contract()

    async def process_goal(
        self,
        goal: str,
        progress_callback: ProgressCallback | None = None,
        run_id: str | None = None,
        model: str | None = None,
        user_id: int | None = None,
        previous_run_context: dict | None = None,
        continuation_comment: str | None = None,
        identity: dict | None = None,
        project_id: str | None = None,
    ) -> AgentResult:
        """
        Process a user goal through the agent loop workflow.

        Runs the "Agent Main Loop" workflow which handles:
        1. Consult memory and the personal knowledge store
        2. Ethics input gate
        3. Select best workflow for the goal using LLM
        4. Create new workflow (or variant) if no good match exists
        5. Flag concerns and run the ethics plan review
        6. Execute the selected/created workflow
        7. Assess, record metrics and update memory

        Args:
            goal: The user's goal/request
            progress_callback: Optional async callback for progress updates.
                Called with (event_name, data_dict) at key points.
            run_id: Optional run ID to use (for tracking from external callers)
            model: Optional LLM model override for this run
            user_id: Optional ID of the user who submitted the goal; stored as
                ``__user_id__`` so user-scoped steps (consult_knowledge,
                profile/ethics context, run ownership) can find it (#151)
            previous_run_context: Optional summary of a previous run this goal
                follows up on (F116), built by build_previous_run_context()
            continuation_comment: Optional user comment on where the previous
                run got to and what to do next (F134); requires
                previous_run_context.
            identity: Optional dict with ``user_display_name`` /
                ``user_identity_id``, stored as ``__user_display_name__`` /
                ``__user_identity_id__`` (same keys the web ``queue_goal``
                helper writes).
            project_id: Optional project the goal runs in (#361); needs *user_id*.

        Returns:
            AgentResult with output, success status, tokens used, etc.

        Raises:
            ValueError: If the "Agent Main Loop" workflow is not found, or *project_id*
                is given without a user or a project store
            ProjectNotFoundError: If the project is missing or someone else's
            ProjectArchivedError: If the project is archived
        """
        run_id = run_id or str(uuid.uuid4())

        async def emit(event: str, data: dict[str, Any] | None = None) -> None:
            """Emit progress event if callback is provided."""
            if progress_callback:
                await progress_callback(event, data or {})

        # Load the main agent loop workflow
        definition = self.library.get_workflow("Agent Main Loop")

        # Prepare available workflows for the selector (excludes system workflows)
        available_workflows = await list_goal_workflows(self.library)

        # Prepare initial properties for the workflow
        # Note: Stores are passed via engine.extras (set in __init__) since they're
        # not JSON-serializable and can't be stored in process properties.
        properties = {
            "goal": goal,
            "run_id": run_id,
            "available_workflows": available_workflows,
            "__llm_model__": model or self.model,
            "__started_at__": datetime.now(UTC).isoformat(),
            "__user_id__": user_id,
        }
        if identity is not None:
            properties["__user_display_name__"] = identity.get("user_display_name", "")
            properties["__user_identity_id__"] = identity.get("user_identity_id", "")
        if project_id is not None:
            properties[PROJECT_ID_KEY] = project_id
        if previous_run_context:
            properties["previous_run_context"] = previous_run_context
            if continuation_comment:
                properties["continuation_comment"] = continuation_comment

        await emit("started", {"run_id": run_id, "goal": goal})

        # Store progress callback in engine extras so task actions can emit events.
        # This is the same pattern used for __memory_store__, __metrics_store__, etc.
        if progress_callback:
            self.engine.extras["__progress_callback__"] = progress_callback

        try:
            execution_result = await self._run_agent_workflow(definition, properties, goal, run_id)
        finally:
            # Clean up callback to avoid stale references between runs
            self.engine.extras.pop("__progress_callback__", None)

        return AgentResult(
            run_id=run_id,
            workflow_name=execution_result.get("workflow_name", "unknown"),
            goal=goal,
            output=execution_result.get("output"),
            success=execution_result.get("success", False),
            tokens_used=execution_result.get("tokens_used", 0),
            error=execution_result.get("error"),
            created_new_workflow=execution_result.get("created_new", False),
            awaiting_input=execution_result.get("awaiting_input", False),
            ethics_rejection=execution_result.get("ethics_rejection"),
        )

    async def _run_agent_workflow(
        self,
        definition: Any,
        properties: dict[str, Any],
        goal: str,
        run_id: str,
    ) -> dict[str, Any]:
        """Run the agent main loop workflow and wait for completion.

        Returns:
            Dict with execution_result and metadata from process properties.
        """
        # Create and run the main loop workflow, through the launch choke point (#245)
        process = await create_goal_process(
            self.engine,
            properties,
            lambda: create_library_process(
                self.engine, definition, entry="agent_loop", properties=properties
            ),
        )
        # start_process runs auto tasks inline, so bound it here; a slow chain is
        # failed at the deadline and surfaces through the FAILED branch below (#142).
        await self.engine.start_process_with_timeout(process.id, self.goal_timeout)

        # The chain has returned: complete, failed, or parked on a human task.
        max_wait = 300  # wait for a human task before reporting a timeout
        waited = 0.0

        while waited < max_wait:
            process = await self.engine.store.load_process(process.id, system=True)

            if process.state == ProcessState.COMPLETE:
                break
            elif process.state == ProcessState.FAILED:
                error = process.properties.get("__error__") or (
                    await self._failed_task_errors(process.id)
                )
                # A timeout or crash skips the loop's own postmortem step (#175).
                await postmortem_failed_goal(self.engine, self.library, process)
                await record_run_totals(self.metrics, self.engine.store, process)
                return {
                    "workflow_name": process.properties.get("workflow_name", "unknown"),
                    "output": None,
                    "success": False,
                    "tokens_used": 0,
                    "error": str(error),
                    "created_new": process.properties.get("created_new", False),
                }

            # start_process runs auto tasks inline, so a still-RUNNING process is
            # usually parked on a human task — report that rather than a timeout.
            pending = await find_pending_human_task(self.engine, process.id)
            if pending is not None:
                human_task, task_name = pending
                callback = self.engine.extras.get("__progress_callback__")
                if callback:
                    await callback(
                        "human_task_pending",
                        {
                            "task_id": human_task.id,
                            "task_name": task_name,
                            "task_definition_id": human_task.task_definition_id,
                        },
                    )
                return {
                    "workflow_name": process.properties.get("workflow_name", "unknown"),
                    "output": None,
                    "success": False,
                    "tokens_used": 0,
                    "error": f"Awaiting human input: {task_name}",
                    "created_new": process.properties.get("created_new", False),
                    "awaiting_input": True,
                }

            await asyncio.sleep(0.5)
            waited += 0.5

        if process.state != ProcessState.COMPLETE:
            return {
                "workflow_name": process.properties.get("workflow_name", "unknown"),
                "output": None,
                "success": False,
                "tokens_used": 0,
                "error": "Agent loop timed out",
            }

        await record_run_totals(self.metrics, self.engine.store, process)

        # Extract results from process properties
        execution_result = process.properties.get("execution_result", {})
        result = {
            "workflow_name": process.properties.get("workflow_name", "unknown"),
            "output": execution_result.get("output"),
            "success": execution_result.get("success", False),
            "tokens_used": execution_result.get("tokens_used", 0),
            "created_new": process.properties.get("created_new", False),
        }
        # An ethics gate rejected the goal — report which gate and why (#143).
        rejection = process.properties.get("ethics_rejection")
        if isinstance(rejection, dict):
            from zebra_tasks.agent.record_ethics_rejection import format_ethics_rejection

            result["ethics_rejection"] = rejection
            result["error"] = format_ethics_rejection(rejection)
        # A task failure ends the process COMPLETE (no active tasks remain) without an
        # execution_result — surface the failed tasks' errors instead of a silent None.
        elif not execution_result:
            result["error"] = await self._failed_task_errors(process.id)
        elif not result["success"]:
            result["error"] = execution_result.get("error")
        return result

    async def _failed_task_errors(self, process_id: str) -> str:
        """Summarise the errors of a process's FAILED tasks, for AgentResult.error."""
        tasks = await self.engine.store.load_tasks_for_process(process_id, system=True)
        errors = [
            f"{t.task_definition_id}: {t.error or 'failed (no error recorded)'}"
            for t in tasks
            if t.state == TaskState.FAILED
        ]
        return "; ".join(errors) or "Workflow failed"

    async def record_rating(self, run_id: str, rating: int, viewer: int | None = None) -> None:
        """Record *viewer*'s rating of their run (the request's user when omitted).

        A rating of 1 or 2 flags a bad outcome: a postmortem is written in the
        background so the rating returns at once (#175).
        """
        await self.metrics.update_rating(run_id, rating, viewer=viewer)
        if rating <= LOW_RATING_MAX and self.memory is not None:
            task = asyncio.create_task(self._low_rating_postmortem(run_id, rating, viewer))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

    async def _low_rating_postmortem(self, run_id: str, rating: int, viewer: int | None) -> None:
        """Write a ``low_rating`` postmortem for a run, with the user's feedback."""
        try:
            run = await self.metrics.get_run(run_id, viewer=viewer)
            if run is None or (
                await self.memory.get_postmortem_by_run_id(run_id, viewer=viewer) is not None
            ):
                return
            memory_entry = await self.memory.get_workflow_memory_by_run_id(run_id, viewer=viewer)
        except Exception as e:  # noqa: BLE001 - advisory
            logger.warning("Low-rating postmortem for %s skipped: %s", run_id, e)
            return
        await start_postmortem(
            self.engine,
            self.library,
            trigger="low_rating",
            goal=run.goal,
            run_id=run_id,
            workflow_name=run.workflow_name,
            error=run.error or "",
            rating=rating,
            user_feedback=memory_entry.user_feedback if memory_entry else "",
            source_properties={
                "__user_id__": run.user_id,
            },
        )

    async def record_feedback(self, run_id: str, feedback: str, viewer: int | None = None) -> bool:
        """Record *viewer*'s feedback on the memory of their run (default: the request's user).

        After persisting the feedback, triggers an async conceptual memory
        refresh so the index immediately reflects the user's correction. Runs in a
        project, or that may be in one, are left out of that index (#361).

        Returns True if a matching memory entry was found and updated.
        """
        if self.memory is None:
            return False
        found = await self.memory.update_user_feedback(run_id, feedback, viewer=viewer)
        if found:
            if await is_project_run(self.engine.extras, run_id):
                logger.info("Run %s is in a project: conceptual memory not refreshed", run_id)
                return found
            entry = await self.memory.get_workflow_memory_by_run_id(run_id, viewer=viewer)
            if entry is not None:
                asyncio.create_task(self._refresh_conceptual_memory(entry, feedback))
        return found

    async def _refresh_conceptual_memory(self, entry: Any, feedback: str) -> None:
        """Re-run conceptual memory update incorporating new user feedback.

        Called fire-and-forget after record_feedback so the HTTP response is
        not delayed.  Failures are logged and swallowed.
        """
        if self.memory is None:
            return
        try:
            from zebra_tasks.llm.base import Message
            from zebra_tasks.llm.client import get_llm

            viewer = as_viewer(entry.user_id)
            wf_memories = await self.memory.get_workflow_memories(
                entry.workflow_name, limit=5, viewer=viewer
            )
            ratings = [m.rating for m in wf_memories if m.rating is not None]
            avg_rating = round(sum(ratings) / len(ratings), 1) if ratings else None
            use_count = len(wf_memories)
            user_feedbacks = await shareable_feedback(wf_memories, self.engine.extras)

            existing_context = await self.memory.get_conceptual_context_for_llm(viewer=viewer)
            existing_entries = await self.memory.get_conceptual_memories(limit=50, viewer=viewer)

            status = "SUCCESS" if entry.success else "FAILURE"
            prompt = (
                f"Recent run:\n"
                f"  Workflow: {entry.workflow_name}\n"
                f"  Goal: {entry.goal}\n"
                f"  Result: {status}\n"
                f"  Notes: {entry.effectiveness_notes or 'None'}\n"
                f"  Use count for this workflow: {use_count}\n"
            )
            if avg_rating:
                prompt += f"  Avg rating: {avg_rating}/5\n"
            if user_feedbacks:
                prompt += "User feedback on recent runs:\n"
                for fb in user_feedbacks:
                    prompt += f"- {fb[:300]}\n"

            if existing_context:
                prompt += f"\nExisting conceptual memory:\n{existing_context}"
            else:
                prompt += "\nNo existing conceptual memory yet — create the first entry."

            system_prompt = (
                "You are an agent that maintains a conceptual memory index for a workflow system.\n"
                "Given information about a recently completed workflow run and the existing\n"
                "conceptual memory, produce an updated index entry that maps this goal pattern\n"
                "to the recommended workflow(s).\n\n"
                "Rules:\n"
                "1. Identify the abstract concept/category that this goal belongs to\n"
                "2. Either update an existing concept entry (if one matches) or create a new one\n"
                "3. Keep fit_notes concise (1-2 sentences per workflow)\n"
                "4. anti_patterns should capture what does NOT work for this concept\n"
                "5. Include avg_rating if available (use null if not)\n\n"
                "Respond with JSON only:\n"
                '{"concept": "short concept label (3-6 words)", '
                '"recommended_workflows": [{"name": "workflow_name", '
                '"fit_notes": "why", "avg_rating": null, "use_count": 1}], '
                '"anti_patterns": "what does not work here"}'
            )

            provider = get_llm(self.model)
            response = await provider.complete(
                messages=[Message.system(system_prompt), Message.user(prompt)],
                temperature=0.3,
                max_tokens=600,
            )
            # No task context here, so add the call to the spend ledger directly (#206).
            try:
                await self.metrics.record_llm_spend(
                    cost=response.usage.cost_usd or 0.0,
                    input_tokens=response.usage.input_tokens,
                    output_tokens=response.usage.output_tokens,
                    model=response.model or "",
                    user_id=entry.user_id,
                )
            except Exception:  # noqa: BLE001 - spend bookkeeping never stops the refresh
                logger.warning("Could not record LLM spend", exc_info=True)

            content = response.content or "{}"
            if "```" in content:
                import re

                match = re.search(r"```(?:json)?\s*(.*?)\s*```", content, re.DOTALL)
                if match:
                    content = match.group(1)

            data = json.loads(content)
            concept_label = data.get("concept", "")
            recommended = data.get("recommended_workflows", [])
            anti_patterns = data.get("anti_patterns", "")

            if not concept_label:
                return

            existing_entry = next(
                (e for e in existing_entries if e.concept.lower() == concept_label.lower()), None
            )

            from zebra_agent.memory import ConceptualMemoryEntry

            if existing_entry is not None:
                existing_names = {wf["name"] for wf in existing_entry.recommended_workflows}
                merged = list(existing_entry.recommended_workflows)
                for wf in recommended:
                    if wf.get("name") not in existing_names:
                        merged.append(wf)
                    else:
                        for existing_wf in merged:
                            if existing_wf["name"] == wf.get("name"):
                                existing_wf["fit_notes"] = wf.get(
                                    "fit_notes", existing_wf.get("fit_notes", "")
                                )
                                existing_wf["use_count"] = existing_wf.get("use_count", 0) + 1
                                if avg_rating:
                                    existing_wf["avg_rating"] = avg_rating
                                break
                updated_entry = ConceptualMemoryEntry(
                    id=existing_entry.id,
                    concept=concept_label,
                    recommended_workflows=merged,
                    anti_patterns=anti_patterns or existing_entry.anti_patterns,
                    last_updated=datetime.now(UTC),
                    tokens=existing_entry.tokens,
                    user_id=existing_entry.user_id,
                )
            else:
                updated_entry = ConceptualMemoryEntry.create(
                    concept=concept_label,
                    recommended_workflows=recommended,
                    anti_patterns=anti_patterns,
                    user_id=entry.user_id,
                )

            await self.memory.save_conceptual_memory(updated_entry)
            logger.info(
                "Post-feedback conceptual memory refresh: updated concept '%s' for run %s",
                concept_label,
                entry.run_id,
            )
        except Exception:
            logger.warning(
                "Post-feedback conceptual memory refresh failed for run %s — skipping",
                entry.run_id,
                exc_info=True,
            )

    async def _propose_shares_after_dream(self) -> None:
        """Skill sync (#236): suggest sharing workflows after the dream cycle.

        Only when this device has a sync service (``extras["__commons_sync__"]``, built
        with the relay in #246); never fails the dream cycle.
        """
        sync = self.engine.extras.get("__commons_sync__")
        if sync is None:
            return
        try:
            await sync.after_dream(self.engine, self.library, self.metrics)
        except Exception as e:  # noqa: BLE001 - sharing is advisory
            logger.warning("Skill sync after the dream cycle failed: %s", e)

    async def _wait_for_commons_imports(self) -> None:
        """Let the Commons imports the dream cycle started (#235) run until they finish or
        park on the owner, so a one-shot run (``manage.py dream_cycle``) does not cancel them.

        Bounded by ``DREAM_CYCLE_TIMEOUT``; never fails the dream cycle.
        """
        from zebra_tasks.commons.dream import wait_for_imports

        try:
            if not await wait_for_imports(DREAM_CYCLE_TIMEOUT):
                logger.warning("Commons imports still running after the dream cycle")
        except Exception as e:  # noqa: BLE001 - the imports record their own outcomes
            logger.warning("Commons imports after the dream cycle did not settle: %s", e)

    async def run_dream_cycle(
        self,
        progress_callback: ProgressCallback | None = None,
    ) -> dict:
        """
        Run the Dream Cycle self-improvement workflow.

        Analyzes recent performance metrics, evaluates workflow effectiveness,
        and optimizes or creates workflows based on the evaluation.

        Unlike ``process_goal()``, this runs the "Dream Cycle" workflow
        directly — it does not go through the goal-selection step.

        Args:
            progress_callback: Optional async callback for progress updates.

        Returns:
            Dict with dream cycle results including dream_summary,
            metrics_analysis, evaluation, and optimization_results.

        Raises:
            ValueError: If the "Dream Cycle" workflow is not found.
        """
        run_id = str(uuid.uuid4())

        async def emit(event: str, data: dict[str, Any] | None = None) -> None:
            if progress_callback:
                await progress_callback(event, data or {})

        definition = self.library.get_workflow("Dream Cycle")

        properties = {
            "__llm_model__": self.model,
            "__started_at__": datetime.now(UTC).isoformat(),
            # The optimizer needs the library path for saving modified workflows
            "__workflow_library_path__": str(self.library.library_path),
        }

        await emit("dream_cycle_started", {"run_id": run_id})

        if progress_callback:
            self.engine.extras["__progress_callback__"] = progress_callback

        try:
            process = await create_library_process(
                self.engine, definition, entry="dream_cycle", properties=properties
            )
            await self.engine.start_process_with_timeout(process.id, DREAM_CYCLE_TIMEOUT)

            # Dream cycles may take longer than regular goals
            max_wait = DREAM_CYCLE_TIMEOUT
            waited = 0.0

            while waited < max_wait:
                process = await self.engine.store.load_process(process.id, system=True)

                if process.state == ProcessState.COMPLETE:
                    break
                elif process.state == ProcessState.FAILED:
                    error = process.properties.get("__error__", "Dream cycle failed")
                    await emit("dream_cycle_failed", {"run_id": run_id, "error": str(error)})
                    return {
                        "success": False,
                        "error": str(error),
                    }

                await asyncio.sleep(1.0)
                waited += 1.0

            if process.state != ProcessState.COMPLETE:
                await emit("dream_cycle_failed", {"run_id": run_id, "error": "Timed out"})
                return {
                    "success": False,
                    "error": "Dream cycle timed out",
                }

            await emit("dream_cycle_completed", {"run_id": run_id})
            await self._propose_shares_after_dream()
            await self._wait_for_commons_imports()

            return {
                "success": True,
                "dream_summary": process.properties.get("dream_summary"),
                "metrics_analysis": process.properties.get("metrics_analysis"),
                "evaluation": process.properties.get("evaluation"),
                "optimization_results": process.properties.get("optimization_results"),
            }

        finally:
            self.engine.extras.pop("__progress_callback__", None)

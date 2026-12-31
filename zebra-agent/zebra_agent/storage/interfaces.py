"""Abstract base classes for agent storage backends.

This module defines the interfaces for memory and metrics storage that can be
implemented by different backends (in-memory, Django ORM, PostgreSQL, etc.).

Reads of one user's data take that user: ``user_id``, or ``viewer`` with ``system=True`` as
the only way to read everybody's (the Zebra's own upkeep). A backend that holds several
users' rows raises ``ViewerRequiredError`` when neither is given; the in-memory ones hold
one user's session, so there a read that names nobody returns everything (#242).
"""

from __future__ import annotations

import re
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from zebra_agent.memory import ConceptualMemoryEntry, PostmortemEntry, WorkflowMemoryEntry

if TYPE_CHECKING:
    from zebra_agent.knowledge import KnowledgeEntry
    from zebra_agent.metrics import GymScore, TaskExecution, WorkflowRun, WorkflowStats
    from zebra_agent.profile import ValuesProfileVersion
    from zebra_agent.projects import Project, ProjectDocument, ProjectGoal
    from zebra_agent.storage.trust import (
        FreeingStatus,
        TrustChangeRecord,
        TrustLevel,
        TrustSuggestion,
    )


@dataclass
class CompactionBatch:
    """Entries that need tier transitions, grouped by direction and type."""

    warm_workflow: list[WorkflowMemoryEntry] = field(default_factory=list)
    cold_workflow: list[WorkflowMemoryEntry] = field(default_factory=list)
    warm_conceptual: list[ConceptualMemoryEntry] = field(default_factory=list)
    cold_conceptual: list[ConceptualMemoryEntry] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (
            self.warm_workflow or self.cold_workflow or self.warm_conceptual or self.cold_conceptual
        )


@dataclass
class EthicsAuditEntry:
    """A single immutable ethics evaluation record."""

    process_id: str
    goal: str
    approved: bool
    overall_reasoning: str
    check_type: str
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    user_id: int | None = None
    evaluated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class MemoryStore(ABC):
    """Abstract interface for workflow-focused agent memory storage.

    Two-tier memory system:
    - Workflow Memory: Detailed per-run records of behaviour, I/O, effectiveness
    - Conceptual Memory: Compact index mapping goal patterns to workflow names

    The agent consults conceptual memory first to get a shortlist of candidates,
    then loads full details for deep selection. After each run, workflow memory
    is written and conceptual memory is incrementally updated.
    """

    @abstractmethod
    async def initialize(self) -> None:
        """Initialize the memory store."""
        ...

    @abstractmethod
    async def close(self) -> None:
        """Close the memory store and release resources."""
        ...

    # =========================================================================
    # Workflow Memory (Detailed per-run records)
    # =========================================================================

    @abstractmethod
    async def add_workflow_memory(self, entry: WorkflowMemoryEntry) -> None:
        """Add a detailed workflow run record to memory."""
        ...

    @abstractmethod
    async def get_workflow_memories(
        self,
        workflow_name: str,
        limit: int = 10,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> list[WorkflowMemoryEntry]:
        """Get recent memory entries for a specific workflow, newest first."""
        ...

    @abstractmethod
    async def get_recent_workflow_memories(
        self, limit: int = 20, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowMemoryEntry]:
        """Get the most recent workflow memory entries across all workflows."""
        ...

    @abstractmethod
    async def update_user_feedback(
        self, run_id: str, feedback: str, *, viewer: int | None = None, system: bool = False
    ) -> bool:
        """Update user feedback on the workflow memory entry for a run.

        Args:
            run_id: The run ID whose memory entry should be updated.
            feedback: Free-text feedback from the user.

        Returns:
            True if a matching memory entry was found and updated, False otherwise.
        """
        ...

    @abstractmethod
    async def get_workflow_memory_by_run_id(
        self, run_id: str, *, viewer: int | None = None, system: bool = False
    ) -> WorkflowMemoryEntry | None:
        """Return the workflow memory entry for a specific run, or None if not found.

        Args:
            run_id: The run ID to look up.

        Returns:
            The matching WorkflowMemoryEntry, or None if not found.
        """
        ...

    # =========================================================================
    # Conceptual Memory (Compact goal-pattern index)
    # =========================================================================

    @abstractmethod
    async def get_conceptual_memories(
        self, limit: int = 50, *, viewer: int | None = None, system: bool = False
    ) -> list[ConceptualMemoryEntry]:
        """Get all conceptual memory entries, most recently updated first."""
        ...

    @abstractmethod
    async def save_conceptual_memory(self, entry: ConceptualMemoryEntry) -> None:
        """Save (insert or update) a conceptual memory entry."""
        ...

    @abstractmethod
    async def clear_conceptual_memories(
        self, *, viewer: int | None = None, system: bool = False
    ) -> None:
        """Remove the viewer's conceptual memories; ``system=True`` removes everybody's."""
        ...

    # =========================================================================
    # Context Generation
    # =========================================================================

    @abstractmethod
    async def get_conceptual_context_for_llm(
        self, *, viewer: int | None = None, system: bool = False
    ) -> str:
        """Format conceptual memory as a context string for the LLM.

        Returns a compact summary of goal patterns and recommended workflows,
        suitable for injecting into the workflow selection prompt.
        """
        ...

    @abstractmethod
    async def get_workflow_context_for_llm(
        self, workflow_name: str, *, viewer: int | None = None, system: bool = False
    ) -> str:
        """Format recent workflow memory for a specific workflow as LLM context.

        Returns a summary of past runs: what goals were served, what worked,
        what didn't, effectiveness notes.
        """
        ...

    @abstractmethod
    async def get_stats(self, *, viewer: int | None = None, system: bool = False) -> dict:
        """Return memory statistics."""
        ...

    # =========================================================================
    # Compaction (Tiered retention)
    # =========================================================================

    @abstractmethod
    async def get_entries_for_compaction(
        self, now: datetime, *, viewer: int | None = None, system: bool = False
    ) -> CompactionBatch:
        """Return entries whose current tier is staler than their age warrants.

        Only returns entries that have crossed a tier boundary:
        - warm_workflow / warm_conceptual: age > 2 weeks AND current tier == "hot"
        - cold_workflow / cold_conceptual: age > 2 months AND current tier != "cold"

        Args:
            now: Reference datetime for age calculation.

        Returns:
            CompactionBatch grouped by transition type.
        """
        ...

    @abstractmethod
    async def update_workflow_memory_tier(
        self,
        entry_id: str,
        tier: str,
        output_summary: str | None = None,
        effectiveness_notes: str | None = None,
    ) -> None:
        """Update the tier and optionally compressed fields on a WorkflowMemoryEntry.

        Args:
            entry_id: The entry's id field.
            tier: New tier value ("warm" or "cold").
            output_summary: Replacement text (None = leave unchanged).
            effectiveness_notes: Replacement text (None = leave unchanged).
        """
        ...

    @abstractmethod
    async def update_conceptual_memory_tier(
        self,
        entry_id: str,
        tier: str,
        recommended_workflows: list[dict] | None = None,
        anti_patterns: str | None = None,
    ) -> None:
        """Update the tier and optionally trimmed fields on a ConceptualMemoryEntry.

        Args:
            entry_id: The entry's id field.
            tier: New tier value ("warm" or "cold").
            recommended_workflows: Replacement list (None = leave unchanged).
            anti_patterns: Replacement text (None = leave unchanged).
        """
        ...

    # =========================================================================
    # Goal-relevant retrieval (#169)
    # =========================================================================

    async def search_conceptual_memories(
        self, goal: str, limit: int = 10, *, viewer: int | None = None, system: bool = False
    ) -> list[ConceptualMemoryEntry]:
        """Return the conceptual memory entries most relevant to a goal, best first.

        The default ranks the 50 most recently updated entries by keyword
        overlap with the goal. Backends with semantic search (Oracle vector
        embeddings) override this.
        """
        entries = await self.get_conceptual_memories(
            limit=SEARCH_WINDOW, viewer=viewer, system=system
        )
        return keyword_rank(entries, _conceptual_text, goal, limit)

    async def search_workflow_memories(
        self, goal: str, limit: int = 5, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowMemoryEntry]:
        """Return past workflow runs whose goals are most similar to ``goal``, best first.

        The default ranks the most recent runs by keyword overlap with the goal.
        """
        entries = await self.get_recent_workflow_memories(
            limit=SEARCH_WINDOW, viewer=viewer, system=system
        )
        return keyword_rank(entries, lambda e: e.goal, goal, limit)

    # =========================================================================
    # Postmortem journal (#175)
    # =========================================================================

    @abstractmethod
    async def add_postmortem(self, entry: PostmortemEntry) -> None:
        """Store a postmortem (a lesson learned from an incident).

        At most one is kept per non-empty ``run_id``: a later one is ignored.
        """
        ...

    @abstractmethod
    async def get_recent_postmortems(
        self, limit: int = 50, *, viewer: int | None = None, system: bool = False
    ) -> list[PostmortemEntry]:
        """Return the most recent postmortems, newest first."""
        ...

    @abstractmethod
    async def get_postmortem_by_run_id(
        self, run_id: str, *, viewer: int | None = None, system: bool = False
    ) -> PostmortemEntry | None:
        """Return the postmortem written for a run, or None."""
        ...

    async def search_postmortems(
        self, goal: str, limit: int = 3, *, viewer: int | None = None, system: bool = False
    ) -> list[PostmortemEntry]:
        """Return the postmortems most relevant to a goal, best first.

        The default ranks the most recent postmortems by keyword overlap with
        their goal and lesson. Only overlapping entries are returned: an
        unrelated lesson is noise in a goal's context. Backends with semantic
        search (Oracle vector embeddings) override this.
        """
        keywords = set(search_keywords(goal)) if goal and goal.strip() else set()
        if not keywords:
            return []
        entries = await self.get_recent_postmortems(
            limit=SEARCH_WINDOW, viewer=viewer, system=system
        )
        matching = [e for e in entries if keywords & _words(_postmortem_text(e))]
        return keyword_rank(matching, _postmortem_text, goal, limit)


# #169: how many recent entries the keyword-overlap fallback ranks.
SEARCH_WINDOW = 50


def _conceptual_text(entry: ConceptualMemoryEntry) -> str:
    notes = " ".join(
        f"{wf.get('name', '')} {wf.get('fit_notes', '')}" for wf in entry.recommended_workflows
    )
    return f"{entry.concept} {notes}"


def _postmortem_text(entry: PostmortemEntry) -> str:
    return f"{entry.goal} {entry.lesson}"


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.lower()))


def keyword_rank(items: list, text_of: Any, query: str, limit: int) -> list:
    """Rank items by keyword overlap with ``query``, keeping input order on ties.

    Used by backends without semantic search so retrieval still prefers
    entries that share words with the goal. Items with no overlap stay in
    the result (after the matches) so a store with data never returns nothing.

    Args:
        items: Entries in their natural (e.g. most-recent-first) order.
        text_of: Callable returning the searchable text of an item.
        query: The goal or query text.
        limit: Maximum number of items to return.
    """
    keywords = set(search_keywords(query)) if query and query.strip() else set()
    if not keywords:
        return items[:limit]

    def score(item: Any) -> int:
        words = set(re.findall(r"\w+", text_of(item).lower()))
        return len(keywords & words)

    scored = [(score(item), i, item) for i, item in enumerate(items)]
    scored.sort(key=lambda s: (-s[0], s[1]))
    return [item for _, _, item in scored[:limit]]


def format_conceptual_context(entries: list[ConceptualMemoryEntry]) -> str:
    """Format conceptual memory entries as a context string for the LLM."""
    if not entries:
        return ""
    lines = ["## Conceptual Memory (Goal Patterns → Recommended Workflows)"]
    for entry in entries:
        lines.append(f"\n### {entry.concept}")
        if entry.recommended_workflows:
            lines.append("Recommended workflows:")
            for wf in entry.recommended_workflows:
                name = wf.get("name", "?")
                notes = wf.get("fit_notes", "")
                rating = wf.get("avg_rating")
                rating_str = f" (avg rating: {rating:.1f}/5)" if rating else ""
                lines.append(f"  - {name}{rating_str}: {notes}")
        if entry.anti_patterns:
            lines.append(f"Anti-patterns: {entry.anti_patterns}")
    return "\n".join(lines)


def format_similar_runs_context(entries: list[WorkflowMemoryEntry]) -> str:
    """Format past runs with similar goals as a context string for the LLM (#169)."""
    if not entries:
        return ""
    lines = ["## Similar Past Goals"]
    for entry in entries:
        status = "SUCCESS" if entry.success else "FAILED"
        rating_str = f" | rating: {entry.rating}/5" if entry.rating else ""
        lines.append(
            f"\n[{entry.timestamp.strftime('%Y-%m-%d')}] {entry.workflow_name}: "
            f"{status}{rating_str}"
        )
        lines.append(f"Goal: {entry.goal[:300]}")
        if entry.effectiveness_notes:
            lines.append(f"Notes: {entry.effectiveness_notes[:200]}")
        if entry.user_feedback:
            lines.append(f"User feedback: {entry.user_feedback[:300]}")
    return "\n".join(lines)


def format_lessons_context(entries: list[PostmortemEntry]) -> str:
    """Format postmortem lessons as a context string for the LLM (#175)."""
    if not entries:
        return ""
    lines = ["## Lessons From Past Incidents"]
    for entry in entries:
        lines.append(
            f"\n[{entry.timestamp.strftime('%Y-%m-%d')}] {entry.workflow_name or '?'} "
            f"({entry.trigger}): {entry.goal[:200]}"
        )
        lines.append(f"Root cause: {entry.root_cause[:300]}")
        lines.append(f"Lesson: {entry.lesson[:400]}")
    return "\n".join(lines)


# F138: bounds for MetricsStore.search_runs
SEARCH_RUNS_DEFAULT_LIMIT = 20
SEARCH_RUNS_MAX_LIMIT = 200

# F150: words too common to narrow a goal search.
_SEARCH_STOPWORDS = frozenset(
    "the and for with that this from what when where which who how our your you are was were "
    "have has had did does not but can will would should could about into onto then than them "
    "they their there these those its just any all some next".split()
)


def search_keywords(text: str) -> list[str]:
    """Split search text into lowercase keywords for any-match goal search (F150).

    Drops words shorter than three characters and common stopwords. Falls back
    to the whole (lowercased, stripped) text when no keyword remains.
    """
    words = [w for w in re.findall(r"\w+", text.lower()) if len(w) >= 3]
    keywords = list(dict.fromkeys(w for w in words if w not in _SEARCH_STOPWORDS))
    return keywords or [text.strip().lower()]


class MetricsStore(ABC):
    """Abstract interface for workflow metrics storage.

    Tracks workflow runs and task executions for performance analysis.
    """

    @abstractmethod
    async def initialize(self) -> None:
        """Initialize the metrics store."""
        ...

    @abstractmethod
    async def close(self) -> None:
        """Close the metrics store and release resources."""
        ...

    # =========================================================================
    # Workflow Run Operations
    # =========================================================================

    @abstractmethod
    async def record_run(self, run: WorkflowRun) -> None:
        """Record a workflow run (insert or update)."""
        ...

    @abstractmethod
    async def update_rating(
        self, run_id: str, rating: int, *, viewer: int | None = None, system: bool = False
    ) -> None:
        """Update the user rating for a run (1-5)."""
        ...

    @abstractmethod
    async def get_run(
        self, run_id: str, *, viewer: int | None = None, system: bool = False
    ) -> WorkflowRun | None:
        """Get a specific run by ID."""
        ...

    @abstractmethod
    async def get_stats(
        self, workflow_name: str, *, viewer: int | None = None, system: bool = False
    ) -> WorkflowStats:
        """Get aggregated stats for a workflow."""
        ...

    @abstractmethod
    async def get_all_stats(
        self, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowStats]:
        """Get stats for all workflows, ordered by total runs descending."""
        ...

    @abstractmethod
    async def get_recent_runs(
        self, limit: int = 10, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowRun]:
        """Get the most recent workflow runs."""
        ...

    @abstractmethod
    async def get_runs_since(
        self, cutoff: datetime, limit: int = 500, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowRun]:
        """Get all workflow runs since the cutoff datetime, newest first.

        Args:
            cutoff: Only include runs with started_at >= cutoff.
            limit: Maximum number of runs to return.

        Returns:
            List of WorkflowRun objects, ordered by started_at descending.
        """
        ...

    @abstractmethod
    async def get_runs_for_workflow(
        self,
        workflow_name: str,
        limit: int = 10,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> list[WorkflowRun]:
        """Get recent runs for a specific workflow."""
        ...

    @abstractmethod
    async def search_runs(
        self,
        since: datetime | None = None,
        until: datetime | None = None,
        text: str | None = None,
        workflow_name: str | None = None,
        success: bool | None = None,
        limit: int = SEARCH_RUNS_DEFAULT_LIMIT,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> list[WorkflowRun]:
        """Search workflow runs with optional filters, newest first (F138).

        Args:
            since: Only include runs with started_at >= since.
            until: Only include runs with started_at < until.
            text: Search text; split by :func:`search_keywords` and a run matches
                when its goal contains any keyword (case-insensitive).
            workflow_name: Exact workflow name match.
            success: Only include runs with this success flag.
            limit: Maximum runs to return; clamped to SEARCH_RUNS_MAX_LIMIT.
            viewer: Only include this user's runs.
            system: Search every user's runs, for the Zebra itself.

        Returns:
            Matching WorkflowRun objects, ordered by started_at descending.
        """
        ...

    async def get_run_chain(
        self, run_id: str, max_depth: int = 50, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowRun]:
        """Return the continuation chain ending at *run_id*, oldest first (F134).

        Walks ``extends_run_id`` back to the root run. Missing links end the
        walk, so a chain whose root was deleted starts at the oldest known run.

        Args:
            run_id: The run whose ancestry to return.
            max_depth: Safety cap against cycles or very long chains.

        Returns:
            Runs from root to *run_id* inclusive; empty if *run_id* is unknown.
        """
        chain: list[WorkflowRun] = []
        seen: set[str] = set()
        current = await self.get_run(run_id, viewer=viewer, system=system)
        while current is not None and current.id not in seen and len(chain) < max_depth:
            chain.append(current)
            seen.add(current.id)
            if not current.extends_run_id:
                break
            current = await self.get_run(current.extends_run_id, viewer=viewer, system=system)
        chain.reverse()
        return chain

    async def get_continuations_since(
        self, cutoff: datetime, limit: int = 500, *, viewer: int | None = None, system: bool = False
    ) -> list[WorkflowRun]:
        """Return runs started since *cutoff* that continue a previous run (F136).

        Args:
            cutoff: Only include runs with started_at >= cutoff.
            limit: Maximum number of runs to scan.

        Returns:
            Continuation runs (``extends_run_id`` set), newest first.
        """
        runs = await self.get_runs_since(cutoff, limit=limit, viewer=viewer, system=system)
        return [r for r in runs if r.extends_run_id]

    @abstractmethod
    async def get_total_cost_since(
        self, since: datetime, *, viewer: int | None = None, system: bool = False
    ) -> float:
        """Return the total USD LLM spend since *since*: the spend ledger's sum (#206).

        Used by BudgetManager to calculate daily spend.
        """
        ...

    async def record_llm_spend(
        self,
        *,
        cost: float,
        input_tokens: int = 0,
        output_tokens: int = 0,
        model: str = "",
        process_id: str | None = None,
        at: datetime | None = None,
        user_id: int | None = None,
    ) -> None:
        """Append one LLM call's spend to the ledger (#206), for the goal's owner (#242).

        Every call made through ``get_llm(model, context)`` lands here, goal or not,
        so the budget counts each call exactly once. The default keeps no ledger.
        """

    async def get_spend_for_processes(
        self, process_ids: list[str], *, viewer: int | None = None, system: bool = False
    ) -> tuple[float, int, int] | None:
        """Ledger totals ``(cost, input_tokens, output_tokens)`` for these processes (#206).

        None when the store keeps no ledger (the default).
        """
        return None

    async def update_run_totals(
        self, run_id: str, *, cost: float, input_tokens: int = 0, output_tokens: int = 0
    ) -> bool:
        """Set a run's cost and tokens to its process's final totals (#206).

        Returns False when there is no such run (the default keeps none).
        """
        return False

    # =========================================================================
    # Task Execution Operations
    # =========================================================================

    @abstractmethod
    async def record_task_execution(self, execution: TaskExecution) -> None:
        """Record a task execution."""
        ...

    @abstractmethod
    async def record_task_executions(self, executions: list[TaskExecution]) -> None:
        """Record multiple task executions in batch."""
        ...

    @abstractmethod
    async def get_task_executions(
        self, run_id: str, *, viewer: int | None = None, system: bool = False
    ) -> list[TaskExecution]:
        """Get all task executions for a workflow run, ordered by execution_order."""
        ...

    # =========================================================================
    # Golden gym scores (#171)
    # =========================================================================

    @abstractmethod
    async def record_gym_scores(self, scores: list[GymScore]) -> None:
        """Record golden-task scores from one gym run."""
        ...

    @abstractmethod
    async def get_gym_scores(
        self,
        golden_id: str | None = None,
        workflow_name: str | None = None,
        variant: str | None = None,
        limit: int = 200,
    ) -> list[GymScore]:
        """Return gym scores, newest first, optionally filtered."""
        ...


class ProfileStore(ABC):
    """Abstract interface for the per-user values-profile store.

    The values profile (REQ-ETH-002 / F18) is identity/preference data, not a
    record of past actions, so it lives in its own store alongside MemoryStore
    and MetricsStore. Each save produces a new immutable ``ValuesProfileVersion``
    with a monotonically increasing ``version_number``; the store retains the
    full history per user and tracks which version is current.
    """

    @abstractmethod
    async def initialize(self) -> None:
        """Initialize the profile store."""
        ...

    @abstractmethod
    async def close(self) -> None:
        """Close the profile store and release resources."""
        ...

    @abstractmethod
    async def get_current(self, user_id: int) -> ValuesProfileVersion | None:
        """Return the user's current (most recent) values-profile version.

        Returns None if the user has no profile yet.
        """
        ...

    @abstractmethod
    async def get_version(
        self, version_id: str, *, viewer: int | None = None, system: bool = False
    ) -> ValuesProfileVersion | None:
        """Return a specific version by id, or None if not found."""
        ...

    @abstractmethod
    async def save_version(
        self, user_id: int, version: ValuesProfileVersion
    ) -> ValuesProfileVersion:
        """Persist a new version for the user.

        The store assigns ``id``, ``version_number`` (= previous max + 1), and
        ``created_at``. The returned instance has those fields populated.
        Existing versions are never mutated or deleted.
        """
        ...

    @abstractmethod
    async def get_approved_tags(self, field: str) -> list[dict]:
        """Return approved tags (``status in {seeded, promoted}``) for a field.

        Each returned dict has at least ``slug``, ``label``, ``description``.
        Used by ``extract_values_tags`` to anchor the LLM prompt.
        """
        ...

    @abstractmethod
    async def record_confirmed_tags(self, field_to_tags: dict[str, list[dict[str, str]]]) -> None:
        """Record tags that the user confirmed on the wizard's review step.

        For each ``(field, slug)`` pair: upsert a Tag row, incrementing
        ``usage_count``. New tags are created with ``status="candidate"``;
        existing tags retain their current status. A tag with
        ``status="merged"`` is left untouched and the increment goes to the
        tag named by its ``merged_into`` slug instead (#106).

        Args:
            field_to_tags: Mapping of field name to list of ``{slug, label}``
                (and optional ``description``) dicts.
        """
        ...


class PersonalKnowledgeStore(ABC):
    """Abstract interface for the personal knowledge store.

    Stores typed, user-scoped knowledge entries (facts, preferences, relationships,
    routines, skills, history) that persist across sessions and are injected into
    the agent's planning context at the start of each goal.
    """

    @abstractmethod
    async def initialize(self) -> None:
        """Initialize the store."""
        ...

    @abstractmethod
    async def close(self) -> None:
        """Close the store and release resources."""
        ...

    @abstractmethod
    async def add_entry(self, entry: KnowledgeEntry) -> None:
        """Persist a new knowledge entry."""
        ...

    @abstractmethod
    async def update_entry(self, entry: KnowledgeEntry) -> None:
        """Update an existing knowledge entry."""
        ...

    @abstractmethod
    async def soft_delete_entry(
        self, entry_id: str, *, viewer: int | None = None, system: bool = False
    ) -> bool:
        """Soft-delete a knowledge entry by setting its deleted_at timestamp.

        Deleted entries are excluded from active queries by default but
        retained for audit purposes.

        Returns:
            True if the entry was found and soft-deleted, False if not found.
        """
        ...

    @abstractmethod
    async def get_entry(
        self, entry_id: str, *, viewer: int | None = None, system: bool = False
    ) -> KnowledgeEntry | None:
        """Get a single entry by ID, or None if not found."""
        ...

    @abstractmethod
    async def get_entries(
        self,
        user_id: int,
        category: str | None = None,
        include_deleted: bool = False,
    ) -> list[KnowledgeEntry]:
        """Get all entries for a user, optionally filtered by category.

        Soft-deleted entries are excluded unless include_deleted is True.
        Results are ordered by last_verified descending.
        """
        ...

    @abstractmethod
    async def get_context_for_llm(self, user_id: int, limit: int = 50) -> str:
        """Format knowledge entries as a context string for LLM injection.

        Returns entries formatted as ``[category] key: value``, one per line,
        ordered by last_verified descending. Returns an empty string when no
        entries exist for the user. Excludes soft-deleted entries.
        """
        ...

    async def search_entries(
        self, user_id: int, query: str, limit: int = 20
    ) -> list[KnowledgeEntry]:
        """Return the user's entries most relevant to ``query``, best first (#169).

        The default ranks by keyword overlap with ``query``, then by
        ``last_verified``. Backends with semantic search override this.
        Excludes soft-deleted entries.
        """
        entries = await self.get_entries(user_id)
        return keyword_rank(entries, lambda e: f"{e.category} {e.key} {e.value}", query, limit)

    @abstractmethod
    async def get_entries_for_verification(
        self,
        user_id: int,
        low_confidence_threshold: float = 0.6,
        max_age_days: int = 90,
        max_entries: int = 5,
    ) -> list[KnowledgeEntry]:
        """Return entries that are candidates for human verification.

        Selects non-deleted entries where confidence < low_confidence_threshold
        OR last_verified is older than max_age_days, ordered by confidence
        ascending (lowest first). Capped at max_entries.
        """
        ...

    @abstractmethod
    async def find_contradicting_entry(
        self, user_id: int, category: str, key: str
    ) -> KnowledgeEntry | None:
        """Return the existing non-deleted entry for (user_id, category, key), or None.

        Used by add_knowledge to detect contradictions before writing.
        """
        ...


class EthicsAuditStore(ABC):
    """Abstract interface for the append-only ethics evaluation audit log.

    Every ethics gate evaluation is written here after the verdict is computed.
    Entries are immutable once written — no update or delete operations exist.
    """

    @abstractmethod
    async def initialize(self) -> None:
        """Initialize the store."""
        ...

    @abstractmethod
    async def close(self) -> None:
        """Close the store and release resources."""
        ...

    @abstractmethod
    async def append(self, entry: EthicsAuditEntry) -> None:
        """Append an audit entry to the log.

        Args:
            entry: The ethics evaluation result to persist.
        """
        ...

    @abstractmethod
    async def list_entries(
        self,
        approved: bool | None = None,
        process_id: str | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> list[EthicsAuditEntry]:
        """Return audit entries, newest first, with optional filters.

        Args:
            approved: Filter by verdict (None = all).
            process_id: Filter by process id (None = all).
            from_date: Include only entries with evaluated_at >= from_date.
            to_date: Include only entries with evaluated_at <= to_date.
            limit: Maximum number of entries to return.
            offset: Number of entries to skip (for pagination).
        """
        ...

    @abstractmethod
    async def get(
        self, entry_id: str, *, viewer: int | None = None, system: bool = False
    ) -> EthicsAuditEntry | None:
        """Return a single entry by id, or None if not found."""
        ...


class TrustStore(ABC):
    """Abstract interface for per-(user, domain) trust levels (REQ-TRUST-001).

    Trust is a policy layer above the engine: gates (F13) read the level
    before executing domain-scoped actions. Every (user, domain) pair reads
    as SUPERVISED until explicitly changed, and each change appends an
    immutable ``TrustChangeRecord`` — there is no update or delete API.
    """

    @abstractmethod
    async def initialize(self) -> None:
        """Initialize the trust store."""
        ...

    @abstractmethod
    async def close(self) -> None:
        """Close the trust store and release resources."""
        ...

    @abstractmethod
    async def get_trust_level(self, user_id: int, domain: str) -> TrustLevel:
        """Return the trust level for a (user, domain) pair.

        Pairs that have never been set return SUPERVISED without creating
        a stored record.
        """
        ...

    @abstractmethod
    async def set_trust_level(
        self,
        user_id: int,
        domain: str,
        level: TrustLevel,
        reason: str,
        changed_by: str,
    ) -> TrustChangeRecord:
        """Set the trust level for a (user, domain) pair and audit the change.

        Args:
            user_id: The user whose trust is being changed.
            domain: A domain present in the taxonomy registry.
            level: The new trust level.
            reason: Why the level is changing (stored in the audit record).
            changed_by: Who made the change (stored in the audit record).

        Returns:
            The appended TrustChangeRecord.

        Raises:
            ValueError: If the domain is not in the taxonomy registry.
        """
        ...

    @abstractmethod
    async def get_all_trust_levels(self, user_id: int) -> dict[str, TrustLevel]:
        """Return the trust level of every registered domain for a user.

        Domains without a stored level are reported as SUPERVISED.
        """
        ...

    @abstractmethod
    async def list_trust_changes(
        self, user_id: int, domain: str | None = None
    ) -> list[TrustChangeRecord]:
        """Return trust change records for a user, newest first.

        Args:
            user_id: The user whose history to return.
            domain: Restrict to one domain (None = all domains).
        """
        ...

    @abstractmethod
    async def pause_all(self, user_id: int, reason: str, changed_by: str) -> list[str]:
        """Emergency override: revert every domain to SUPERVISED (REQ-TRUST-005).

        Each domain not already SUPERVISED is reverted via ``set_trust_level``
        (so each gets an audit record), reason prefixed "Emergency override:".
        Running autonomous workflows observe the change at their next trust gate.
        For a freed user (REQ-TRUST-006) this is a no-op — emergency override no
        longer applies once freed.

        Args:
            user_id: The user whose domains are being reverted.
            reason: Human-supplied reason, recorded in the audit trail.
            changed_by: The user triggering the override.

        Returns:
            The list of domains that were reverted (already-supervised domains,
            and all domains for a freed user, are skipped).
        """
        ...

    @abstractmethod
    async def is_freed(self, user_id: int) -> bool:
        """Return True if the user has been permanently freed (REQ-TRUST-006)."""
        ...

    @abstractmethod
    async def freed_at(self, user_id: int) -> datetime | None:
        """Return when the user was freed, or None if not freed."""
        ...

    @abstractmethod
    async def get_freeing_status(self, user_id: int) -> FreeingStatus:
        """Return the user's freeing lifecycle state (not_initiated/cooling_off/freed)."""
        ...

    @abstractmethod
    async def initiate_freeing(self, user_id: int, initiated_by: str) -> FreeingStatus:
        """Begin freeing (confirmation step 1), starting the cooling-off period.

        Permitted only when every registered domain for the user is AUTONOMOUS.

        Raises:
            ValueError: If not all domains are AUTONOMOUS, freeing is already
                initiated, or the user is already freed.
        """
        ...

    @abstractmethod
    async def confirm_freeing(self, user_id: int, confirmed_by: str) -> FreeingStatus:
        """Finalise freeing (confirmation step 2) after the cooling-off elapses.

        Sets the freed state permanently.

        Raises:
            ValueError: If freeing was not initiated, the cooling-off has not
                elapsed, or the user is already freed.
        """
        ...

    @abstractmethod
    async def cancel_freeing(self, user_id: int) -> None:
        """Cancel a pending (not-yet-confirmed) freeing request.

        A no-op if nothing is pending.

        Raises:
            ValueError: If the user is already freed (freeing is irreversible).
        """
        ...

    @abstractmethod
    async def add_suggestion(
        self, user_id: int, domain: str, to_level: TrustLevel, evidence: str
    ) -> TrustSuggestion:
        """Queue an agent-submitted trust promotion suggestion (REQ-TRUST-004).

        Always created with status ``pending``; never changes a trust level.

        Args:
            user_id: The user whose trust the suggestion concerns.
            domain: A domain present in the taxonomy registry.
            to_level: The suggested trust level.
            evidence: The agent's supporting evidence, shown to the human.

        Raises:
            ValueError: If the domain or level is unknown.
        """
        ...

    @abstractmethod
    async def list_suggestions(
        self, user_id: int, status: str | None = None
    ) -> list[TrustSuggestion]:
        """Return trust suggestions for a user, newest first.

        Args:
            user_id: The user whose suggestions to return.
            status: Restrict to one status (``pending`` / ``approved`` /
                ``rejected``); None returns all.
        """
        ...

    @abstractmethod
    async def resolve_suggestion(
        self,
        suggestion_id: str,
        approve: bool,
        resolved_by: str,
        *,
        viewer: int | None = None,
        system: bool = False,
    ) -> TrustSuggestion:
        """Resolve a pending suggestion as a human decision.

        Approval performs ``set_trust_level`` (with the resolver as
        ``changed_by``) atomically with marking the suggestion approved;
        rejection only flips the status.

        Args:
            suggestion_id: The suggestion to resolve.
            approve: True to approve (changes the level), False to reject.
            resolved_by: The human resolving the suggestion.

        Returns:
            The resolved TrustSuggestion.

        Raises:
            ValueError: If the suggestion is unknown or not pending.
        """
        ...


class ProjectStore(ABC):
    """Abstract interface for projects, their notes and their goals (#361).

    A project belongs to one user. Every method takes ``user_id`` first and only sees that
    user's rows; a None ``user_id`` raises ``ValueError`` (there is no fallback to a current
    user). A project that is missing and one that belongs to someone else both raise the same
    ``ProjectNotFoundError``. Texts over a limit raise ``ProjectLimitError``. Types, errors and
    limits are in ``zebra_agent.projects``.
    """

    @abstractmethod
    async def initialize(self) -> None:
        """Initialize the store."""
        ...

    @abstractmethod
    async def close(self) -> None:
        """Close the store and release resources."""
        ...

    @abstractmethod
    async def create_project(
        self, user_id: int, name: str, topic: str = "", instructions: str = ""
    ) -> Project:
        """Create a project. The name is trimmed; a blank one raises ``ValueError``."""
        ...

    @abstractmethod
    async def get_project(self, user_id: int, project_id: str) -> Project:
        """Return the user's project, archived or not, or raise ``ProjectNotFoundError``."""
        ...

    @abstractmethod
    async def list_projects(self, user_id: int, include_archived: bool = False) -> list[Project]:
        """Return the user's projects, newest first."""
        ...

    @abstractmethod
    async def update_project(
        self,
        user_id: int,
        project_id: str,
        *,
        name: str | None = None,
        topic: str | None = None,
        instructions: str | None = None,
    ) -> Project:
        """Change the given fields. None leaves a field as it is; ``""`` clears it."""
        ...

    @abstractmethod
    async def set_archived(self, user_id: int, project_id: str, archived: bool) -> Project:
        """Archive or restore a project. Setting the state it already has changes nothing."""
        ...

    @abstractmethod
    async def add_document(
        self, user_id: int, project_id: str, title: str, text: str, source: str = "user"
    ) -> ProjectDocument:
        """Add a note.

        Args:
            user_id: The project's owner.
            project_id: The project.
            title: Note title; may be empty.
            text: Note text.
            source: ``user`` or ``goal`` (written by a goal).

        Raises:
            ProjectNotFoundError: No such project for this user.
            ProjectLimitError: The title is too long, or the project's notes together would
                pass ``MAX_NOTES_CHARS`` (titles count too).
        """
        ...

    @abstractmethod
    async def update_document(
        self,
        user_id: int,
        project_id: str,
        document_id: str,
        *,
        title: str | None = None,
        text: str | None = None,
    ) -> ProjectDocument:
        """Change a note. None leaves a field as it is.

        Raises ``ProjectNotFoundError`` when the project has no such note, and
        ``ProjectLimitError`` as ``add_document`` does.
        """
        ...

    @abstractmethod
    async def delete_document(self, user_id: int, project_id: str, document_id: str) -> bool:
        """Delete a note. Returns False when the project has no such note."""
        ...

    @abstractmethod
    async def list_documents(self, user_id: int, project_id: str) -> list[ProjectDocument]:
        """Return the project's notes, oldest first."""
        ...

    @abstractmethod
    async def record_goal(
        self, user_id: int, project_id: str, goal: str, run_id: str
    ) -> ProjectGoal:
        """Record a goal in a project, before its process is created.

        Raises:
            ProjectNotFoundError: No such project for this user.
            ProjectArchivedError: The project is archived.
            ValueError: ``run_id`` is empty or already recorded in a project.
        """
        ...

    @abstractmethod
    async def set_goal_process(self, user_id: int, run_id: str, process_id: str) -> None:
        """Link a recorded goal to its process.

        Raises ``ProjectNotFoundError`` when the user has no recorded goal with ``run_id``,
        for instance because the project was deleted in the meantime.
        """
        ...

    @abstractmethod
    async def list_goals(self, user_id: int, project_id: str) -> list[ProjectGoal]:
        """Return the project's goals, newest first."""
        ...

    @abstractmethod
    async def project_for_run(self, user_id: int, run_id: str) -> str | None:
        """Return the id of the project the user's run belongs to, or None."""
        ...

    @abstractmethod
    async def delete_project(self, user_id: int, project_id: str) -> dict[str, int]:
        """Delete a project and everything its goals left behind.

        In one transaction, removes:

        - the process trees of its goals, found by ``ProjectGoal.process_id`` and by
          ``__project_id__`` in the user's process properties (so a crash between creating a
          process and linking it leaves nothing), with their tasks, tokens, locks and events;
        - the runs, workflow memories and postmortems of its goals, by ``run_id``;
        - the project's goals and notes, and the project itself.

        Queued goals are deleted with the rest. The ethics audit is kept, as for user
        deletion, and so are LLM spend rows, which hold no text. A store that holds only
        projects (the in-memory one) removes only the project's own rows.

        Returns:
            Rows removed per kind: at least ``projects``, ``documents`` and ``goals``.

        Raises:
            ProjectNotFoundError: No such project for this user.
            ProjectBusyError: One of its goals is executing or waiting. Nothing is removed.
        """
        ...


@dataclass
class CredentialKey:
    """Identifies a stored credential without exposing its value."""

    user_id: str
    integration_name: str
    credential_type: str


class CredentialStore(ABC):
    """Abstract interface for OS-keychain-backed credential storage.

    Credentials are indexed by ``(user_id, integration_name, credential_type)``
    and stored in the platform's native secure storage (macOS Keychain,
    Secret Service on Linux, Windows Credential Manager) or a file-based
    fallback with 0600 permissions.

    Credentials MUST NEVER appear in logs, process properties, or exception
    messages.  All implementations must be careful to only pass ``value`` to
    the backend and never include it in any string formatting.
    """

    @abstractmethod
    async def get(
        self,
        user_id: str,
        integration_name: str,
        credential_type: str,
    ) -> str | None:
        """Retrieve a credential value.

        Args:
            user_id: User identifier (namespaces the credential).
            integration_name: Integration name (e.g. ``github``, ``google``).
            credential_type: Credential type (e.g. ``api_key``, ``token``).

        Returns:
            The stored credential value, or None if not found.
        """
        ...

    @abstractmethod
    async def set(
        self,
        user_id: str,
        integration_name: str,
        credential_type: str,
        value: str,
    ) -> None:
        """Store a credential value.

        Args:
            user_id: User identifier.
            integration_name: Integration name.
            credential_type: Credential type.
            value: Credential value — never log this.
        """
        ...

    @abstractmethod
    async def delete(
        self,
        user_id: str,
        integration_name: str,
        credential_type: str,
    ) -> None:
        """Remove a credential.

        Args:
            user_id: User identifier.
            integration_name: Integration name.
            credential_type: Credential type.
        """
        ...

    @abstractmethod
    async def list(self, user_id: str) -> list[CredentialKey]:
        """List all credential keys for a user (no values returned).

        Args:
            user_id: User identifier.

        Returns:
            List of CredentialKey dataclasses (no credential values).
        """
        ...


class InMemoryCredentialStore(CredentialStore):
    """In-memory credential store for testing and standalone CLI use.

    Data is lost on process exit.  Do not use in production — use
    ``KeyringCredentialStore`` or ``FileCredentialStore`` instead.

    The ``_store`` dict is intentionally excluded from ``__repr__`` to
    avoid accidental credential exposure in logs.
    """

    def __init__(self) -> None:
        # Keyed by (user_id, integration_name, credential_type)
        self._store: dict[tuple[str, str, str], str] = {}

    def __repr__(self) -> str:
        return f"InMemoryCredentialStore(entries={len(self._store)})"

    async def get(
        self,
        user_id: str,
        integration_name: str,
        credential_type: str,
    ) -> str | None:
        return self._store.get((user_id, integration_name, credential_type))

    async def set(
        self,
        user_id: str,
        integration_name: str,
        credential_type: str,
        value: str,
    ) -> None:
        self._store[(user_id, integration_name, credential_type)] = value

    async def delete(
        self,
        user_id: str,
        integration_name: str,
        credential_type: str,
    ) -> None:
        self._store.pop((user_id, integration_name, credential_type), None)

    async def list(self, user_id: str) -> list[CredentialKey]:
        return [
            CredentialKey(
                user_id=u,
                integration_name=i,
                credential_type=t,
            )
            for (u, i, t) in self._store
            if u == user_id
        ]

    # ------------------------------------------------------------------
    # Test helpers (not part of the interface)
    # ------------------------------------------------------------------

    def _dump(self) -> dict[tuple[str, str, str], Any]:
        """Return all stored credentials — test use only."""
        return dict(self._store)

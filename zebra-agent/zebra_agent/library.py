"""Workflow library management."""

import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from zebra.core.models import ProcessDefinition
from zebra.definitions.contracts import ERROR, validate_contracts
from zebra.definitions.loader import load_definition, load_definition_from_dict

from zebra_agent.genealogy import REJECTED, SAVED, LineageJournal, journal_record, merge_leak
from zebra_agent.gym import GoldenTask, golden_dir, load_golden_tasks
from zebra_agent.metrics import MetricsStore, WorkflowStats
from zebra_agent.provenance import (
    DEFAULT_SPHERE,
    Exposure,
    NotHashableError,
    adopted_block,
    builtin_block,
    has_foreign_users,
    legacy_block,
    next_block,
    read_commons,
    relabel,
    strip_commons,
    try_content_sha256,
    with_commons,
)

logger = logging.getLogger(__name__)

#: Approved, successful runs after which an adopted workflow is no longer supervised (#230).
SUPERVISED_RUNS = 3
#: Local supervision bookkeeping (approved-run counts by content hash), never exported.
SUPERVISION_FILE = "supervision.json"

# The built-in workflows shipped with zebra-agent (the web installs from here, #229:
# a blockless file whose hash matches one of them is an unmodified built-in).
BUILTIN_WORKFLOWS_DIR = Path(__file__).resolve().parent.parent / "workflows"


@dataclass
class WorkflowInfo:
    """Metadata about a workflow for display and selection."""

    name: str
    description: str
    tags: list[str]
    version: int
    definition_path: Path
    use_when: str | None = None  # Detailed hint for LLM selection
    success_rate: float = 0.0
    use_count: int = 0
    retired: dict[str, Any] | None = None  # {reason, retired_at, superseded_by} (#148)
    inputs: dict[str, Any] | None = None  # JSON Schema of tool arguments; None = {goal} (#146)
    commons: dict[str, Any] | None = None  # Provenance block (#229); None for older files
    entry_point: bool = True  # False = never offered to goal routing, still callable (#324)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for serialization."""
        return {
            "name": self.name,
            "description": self.description,
            "tags": self.tags,
            "version": self.version,
            "use_when": self.use_when,
            "success_rate": self.success_rate,
            "use_count": self.use_count,
            "entry_point": self.entry_point,
        }


@dataclass
class WorkflowFile:
    """One active workflow file, as seen by the curator (#148)."""

    name: str
    path: Path
    tags: list[str]
    content: str
    modified_at: datetime
    commons: dict[str, Any] | None = None  # provenance block (#229); None for older files


SYSTEM_TAG = "system"

# Tag stamped on workflows the LLM writes (creator, variant creator, optimizer).
# The dream-cycle curator may retire these for being unused; hand-written
# workflows are only retired when failing or broken (#148).
LLM_DEFINED_TAG = "llm-defined"

# Retired workflows move here: hidden from listing and selection, still loadable by name.
RETIRED_DIR = "retired"

# Retirement metadata is appended after this marker, so the original YAML text is
# kept byte-for-byte and restore() can strip it again.
_RETIRED_MARKER = "\n# --- retired by zebra (#148) ---\n"

# Tag and suffix for workflow files that would not parse; they are moved to
# ``retired/`` wrapped in a parseable stub that keeps the raw text (#158).
UNPARSEABLE_TAG = "unparseable"
_UNPARSEABLE_SUFFIX = ".unparseable.yaml"


class WorkflowContractError(ValueError):
    """A workflow to save has template references that cannot resolve (#271)."""


def parse_workflow_yaml(yaml_content: str) -> dict[str, Any]:
    """Parse workflow YAML, requiring a mapping.

    Raises:
        ValueError: If the text is not valid YAML or not a mapping.
    """
    try:
        data = yaml.safe_load(yaml_content)
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid workflow YAML: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("Invalid workflow YAML: expected a mapping")
    return data


class _BlockDumper(yaml.SafeDumper):
    """SafeDumper that writes multi-line strings (prompts) as ``|`` blocks."""


def _str_representer(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_BlockDumper.add_representer(str, _str_representer)


def tag_llm_defined(yaml_content: str) -> str:
    """Return the workflow YAML with the ``llm-defined`` tag added (#148).

    Unchanged if the tag is already present or the YAML is not a mapping.
    """
    data = yaml.safe_load(yaml_content)
    if not isinstance(data, dict):
        return yaml_content
    tags = data.get("tags") or []
    if not isinstance(tags, list):
        tags = [tags]
    if LLM_DEFINED_TAG in tags:
        return yaml_content
    data["tags"] = [*tags, LLM_DEFINED_TAG]
    return yaml.dump(data, Dumper=_BlockDumper, sort_keys=False, allow_unicode=True, width=100)


async def list_goal_workflows(library: "WorkflowLibrary") -> list[dict[str, Any]]:
    """List the workflows a goal may be routed to, as selector-ready dicts.

    This is the single source of the Agent Main Loop's ``available_workflows``:
    every entry point that creates a goal process, and the workflow selector
    itself, build the list here. Workflows tagged ``system`` are excluded, and so
    are tool-only workflows whose ``inputs`` require more than a ``goal`` (#146) and
    workflows that set ``entry_point: false`` (#324). Those stay in ``list_workflows``
    and callable by name.

    Args:
        library: The workflow library to list.

    Returns:
        One dict per goal workflow with ``name``, ``description``, ``tags``,
        ``success_rate`` (float 0.0-1.0), ``use_count`` and ``use_when``.
    """
    workflows = await library.list_workflows()
    return [
        {
            "name": w.name,
            "description": w.description,
            "tags": w.tags,
            "success_rate": w.success_rate,
            "use_count": w.use_count,
            "use_when": w.use_when,
        }
        for w in workflows
        if SYSTEM_TAG not in (w.tags or []) and not is_tool_only(w) and w.entry_point
    ]


def is_tool_only(info: WorkflowInfo) -> bool:
    """True when the workflow needs arguments a goal cannot supply (only ``goal`` can).

    Such workflows (e.g. *Read Web Page*, which needs a ``url``) are called as
    ``llm_agent`` tools, never selected for a goal (#146).
    """
    required = (info.inputs or {}).get("required") or []
    return any(name != "goal" for name in required)


def _recover_name(raw: str) -> str | None:
    """Best-effort workflow name from YAML text that does not parse."""
    match = re.search(r"^name:\s*[\"']?(.+?)[\"']?\s*$", raw, re.MULTILINE)
    return match.group(1) if match else None


def _yaml_version(path: Path) -> int:
    """Return a workflow file's ``version`` (1 if missing or unreadable)."""
    try:
        data = yaml.safe_load(path.read_text()) or {}
        return int(data.get("version", 1))
    except Exception:
        return 1


class AdoptionRefused(ValueError):
    """``save(writer="adopt")`` refused a received workflow (#229 S2b); nothing was saved."""


class LeakGuardRejected(ValueError):
    """``save()`` refused a dream-cycle write that copies run specifics (#237, #229)."""

    def __init__(self, reason: str, record: dict[str, Any]):
        super().__init__(reason)
        self.record = record


def workflow_filename(name: str) -> str:
    """Default file name for a workflow name (``Web Research`` → ``web_research.yaml``)."""
    safe_name = name.lower().replace(" ", "_").replace("-", "_")
    safe_name = "".join(c for c in safe_name if c.isalnum() or c == "_")
    return f"{safe_name or 'untitled'}.yaml"


def _free_path(directory: Path, filename: str) -> Path:
    """Return ``directory/filename``, adding ``_N`` to the stem if it is taken."""
    dest = directory / filename
    stem = Path(filename).stem
    counter = 1
    while dest.exists():
        dest = directory / f"{stem}_{counter}.yaml"
        counter += 1
    return dest


def _block_of(path: Path) -> dict[str, Any]:
    try:
        return read_commons(path.read_text().split(_RETIRED_MARKER, 1)[0]) or {}
    except OSError:
        return {}


def lineage_order(paths: list[Path]) -> list[Path]:
    """Order same-name files (given newest first) so the current version comes first (#236).

    The current version is the newest file that no other file descends from (its hash is
    in no other file's ``commons.ancestors`` / ``parent_sha256``), preferring files without
    ``fork_of``: a synced descendant wins over an ancestor whatever the mtimes, and a fork
    never displaces the version it forked from. Files without a block keep mtime order.
    """
    if len(paths) < 2:
        return list(paths)
    blocks = {p: _block_of(p) for p in paths}

    def descended(p: Path) -> bool:
        own = blocks[p].get("content_sha256")
        if not own:
            return False
        for q in paths:
            if q is p or blocks[q].get("content_sha256") == own:
                continue
            lineage = set(blocks[q].get("ancestors") or [])
            lineage.add(blocks[q].get("parent_sha256"))
            if own in lineage:
                return True
        return False

    heads = [p for p in paths if not descended(p)] or list(paths)
    unforked = [p for p in heads if not blocks[p].get("fork_of")]
    current = (unforked or heads)[0]
    return [current, *(p for p in paths if p is not current)]


class WorkflowLibrary:
    """
    Manages a library of workflow definitions.

    Workflows are stored as YAML files in a directory structure.
    Metrics are optionally tracked via a MetricsStore.
    """

    def __init__(
        self,
        library_path: Path,
        metrics_store: MetricsStore | None = None,
        golden_path: Path | None = None,
        *,
        owner_user_id: int | None = None,
        sphere: str = DEFAULT_SPHERE,
        owner_resolver: Callable[[], Awaitable[tuple]] | None = None,
        device: str | None = None,
        stats_viewer: Callable[[], int | None] | None = None,
    ):
        """
        Initialize the workflow library.

        Args:
            library_path: Directory containing workflow YAML files
            metrics_store: Optional store for workflow metrics. If None,
                          workflows will have default stats (0 uses, 0% success).
            golden_path: Directory of golden task YAML files (#171). Defaults to
                         ``ZEBRA_GOLDEN_TASKS_DIR`` or the built-in ``zebra-agent/golden``.
            owner_user_id: The Commons owner (#229). While unknown, any user's runs
                mark a saved workflow ``foreign_users`` (fail closed).
            sphere: This deployment's sphere, recorded in ``tainted_by`` on each save.
            owner_resolver: Async ``() -> (owner_user_id, sphere[, device])``;
                ``refresh_owner()`` calls it while the owner is unknown.
            device: This device's label, recorded in the lineage journal (#238).
            stats_viewer: The user a listing is for (a web request's), whose runs its stats
                count. For nobody they count everybody's: numbers only, for choosing a
                workflow (#242).
        """
        self.library_path = Path(library_path).expanduser()
        self.metrics = metrics_store
        self.stats_viewer = stats_viewer
        self.golden_path = Path(golden_path).expanduser() if golden_path else None
        self._cache: dict[str, ProcessDefinition] = {}
        self.owner_user_id = owner_user_id
        self.sphere = sphere or DEFAULT_SPHERE
        self.owner_resolver = owner_resolver
        self.device = device or None
        self.journal = LineageJournal(self.library_path)
        self._builtin_dirs: list[Path] = [BUILTIN_WORKFLOWS_DIR]
        self._builtin_hashes: set[str] | None = None

    async def refresh_owner(self) -> int | None:
        """Resolve the Commons owner and sphere while the owner is unknown (#229)."""
        if self.owner_user_id is None and self.owner_resolver is not None:
            try:
                owner, sphere, *rest = await self.owner_resolver()
            except Exception as e:  # never block a goal on the owner lookup
                logger.warning("Could not resolve the Commons owner: %s", e)
                return None
            self.owner_user_id = owner
            if sphere:
                self.sphere = sphere
            if rest and rest[0]:
                self.device = rest[0]
        return self.owner_user_id

    def ensure_initialized(self) -> None:
        """Ensure the library directory exists."""
        self.library_path.mkdir(parents=True, exist_ok=True)

    async def list_workflows(self) -> list[WorkflowInfo]:
        """
        List all active workflows with their metadata and stats.

        Retired workflows (in ``retired/``) are not listed; see
        ``list_retired_workflows``.

        Returns:
            List of WorkflowInfo objects
        """
        self.ensure_initialized()
        self.quarantine_unparseable()

        workflows = []

        for yaml_file in self.library_path.glob("*.yaml"):
            try:
                info = await self._load_workflow_info(yaml_file)
                if info:
                    workflows.append(info)
            except Exception:
                # Skip invalid workflow files
                continue

        # Sort by use count (most used first), then by name
        workflows.sort(key=lambda w: (-w.use_count, w.name))

        return workflows

    async def _load_workflow_info(self, yaml_file: Path) -> WorkflowInfo | None:
        """Load workflow info from a YAML file."""
        import logging

        logger = logging.getLogger(__name__)

        try:
            with open(yaml_file) as f:
                data = yaml.safe_load(f)

            if not data or "name" not in data:
                return None

            name = data["name"]
            description = data.get("description", "No description")
            tags = data.get("tags", [])
            version = data.get("version", 1)
            use_when = data.get("use_when")  # LLM selection hint
            inputs = data.get("inputs") or (data.get("properties") or {}).get("inputs")
            entry_point = data.get("entry_point", True)
            if not isinstance(entry_point, bool):
                logger.warning(
                    "Workflow %s: entry_point must be a boolean, got %r; treating as true",
                    name,
                    entry_point,
                )
                entry_point = True

            # Get stats from metrics store (if available)
            stats = WorkflowStats(workflow_name=name)  # Default stats
            if self.metrics is not None:
                try:
                    viewer = self.stats_viewer() if self.stats_viewer is not None else None
                    stats = await self.metrics.get_stats(name, viewer=viewer, system=viewer is None)
                except Exception as e:
                    # Log but don't fail - use default stats if metrics unavailable
                    logger.warning(f"Failed to get stats for workflow {name}: {e}")

            return WorkflowInfo(
                name=name,
                description=description,
                tags=tags,
                version=version,
                definition_path=yaml_file,
                use_when=use_when,
                success_rate=stats.success_rate,
                use_count=stats.total_runs,
                inputs=inputs if isinstance(inputs, dict) else None,
                entry_point=entry_point,
                commons=data.get("commons") if isinstance(data.get("commons"), dict) else None,
            )
        except Exception as e:
            logger.warning(f"Failed to load workflow info from {yaml_file}: {e}")
            return None

    async def get_workflow_info(self, name: str) -> WorkflowInfo | None:
        """Metadata of the current (newest active) file of workflow *name*, or None."""
        self.ensure_initialized()
        path = next(iter(self._files_named(name)), None)
        return await self._load_workflow_info(path) if path is not None else None

    def get_workflow(self, name: str) -> ProcessDefinition:
        """
        Load a workflow definition by name.

        Args:
            name: Workflow name

        Returns:
            ProcessDefinition object

        Raises:
            ValueError: If workflow not found
        """
        self.ensure_initialized()

        # Check cache first
        if name in self._cache:
            return self._cache[name]

        # Active workflows first, then retired ones (history and continuations
        # must still resolve a retired workflow by name).
        for yaml_file in self._files_named(name, include_retired=True):
            try:
                definition = load_definition(yaml_file)
            except Exception:
                continue
            self._cache[name] = definition
            return definition

        raise ValueError(f"Workflow not found: {name}")

    def add_workflow(
        self,
        yaml_content: str,
        filename: str | None = None,
        llm_defined: bool = False,
        *,
        writer: str = "human",
        parent: str | None = None,
        exposure: Exposure | dict | None = None,
        reason: str | dict | None = None,
        leak: dict | None = None,
    ) -> str:
        """Add a workflow to the library through ``save()``; returns its name.

        Raises:
            ValueError: If the YAML does not parse or is not a mapping.
            LeakGuardRejected: If a rejecting exposure's leak guard finds run specifics.
        """
        path = self.save(
            yaml_content,
            writer=writer,
            parent=parent,
            exposure=exposure,
            filename=filename,
            llm_defined=llm_defined,
            reason=reason,
            leak=leak,
        )
        return parse_workflow_yaml(path.read_text()).get("name", "untitled")

    def save(
        self,
        yaml_content: str,
        *,
        writer: str,
        parent: str | None = None,
        exposure: Exposure | dict | None = None,
        filename: str | None = None,
        llm_defined: bool = False,
        received: dict[str, Any] | None = None,
        expected_sha256: str | None = None,
        name: str | None = None,
        origin_pubkey: str | None = None,
        reason: str | dict | None = None,
        leak: dict | None = None,
        sync: bool = False,
        replace: bool = False,
        fork_of: str | None = None,
    ) -> Path:
        """Write a workflow file: the one save path, which owns the ``commons`` block (#229).

        Any ``commons`` block in *yaml_content* is dropped (an LLM can never set it),
        the leak guard (#237) re-checks the exposure, and the provenance block is
        computed from the parent by the local-change rules
        (``zebra_agent.provenance.next_block``). An existing file is never overwritten:
        a taken name gets a ``_N`` copy and the newest file wins.

        Args:
            yaml_content: The workflow YAML
            writer: Who wrote it (``human``, ``creator``, ``variant_creator``,
                ``optimizer``, ``gym``), for logs
            parent: Name of the workflow this one derives from; default the active
                workflow with the same name, if any
            exposure: What the writer was shown (texts for the leak guard, user ids
                for ``foreign_users``); None for a human writer
            filename: File name; default from the workflow name
            llm_defined: Tag the workflow ``llm-defined`` (#148)
            received: ``writer="adopt"`` only: the received ``commons`` block, kept
                verbatim (``_save_adopted``)
            expected_sha256: ``writer="adopt"`` only: the offered or sent hash
            name: ``writer="adopt"`` only: the local display name
            origin_pubkey: ``writer="adopt"`` only: the publisher's Zebra key
            sync: ``writer="adopt"`` only: a ``SKILL`` from this Zebra's own device
                (#236): ``supervised`` is kept as sent (same Zebra, normal trust)
                and the save is journaled with writer ``sync``
            replace: ``writer="adopt"`` only: a sync fast-forward (#236); the active
                file with the name is retired once the descendant is written
            fork_of: ``writer="adopt"`` only: a sync fork (#236); the local hash the
                received version forked from, recorded in its block
            reason: Why the writer made this version, only as it recorded it (#238): a
                string (recorded reasoning) or ``{text, kind: voice|reasoning, source}``
            leak: The writer's own leak-guard record (``leak_record()``), if any

        Each save, and each save the leak guard refuses, appends a record to the
        local lineage journal (``zebra_agent.genealogy``, #238); the ``commons``
        block and hash are not affected.

        Returns:
            The path written.

        Raises:
            ValueError: If the YAML does not parse or is not a mapping (#158).
            WorkflowContractError: A ``ValueError`` when ``validate_contracts`` finds errors
                (#271), a routing condition is unknown (#373) or ``python_exec`` code breaks
                the sandbox contract (#323); a definition that does not load is left to the
                loader's own checks.
            LeakGuardRejected: If the exposure rejects hits and the guard found some.
            AdoptionRefused: ``writer="adopt"`` with a hash mismatch, a taken name or
                a block that must not be shared.
        """
        self.ensure_initialized()
        if writer == "adopt":
            if exposure is not None or llm_defined:
                raise AdoptionRefused("adoption takes no exposure and is never llm-defined")
            return self._save_adopted(
                yaml_content,
                received=received,
                expected_sha256=expected_sha256,
                name=name,
                origin_pubkey=origin_pubkey,
                filename=filename,
                sync=sync,
                replace=replace,
                fork_of=fork_of,
                reason=reason,
            )
        if sync or replace or fork_of is not None:
            raise ValueError("sync / replace / fork_of are only for writer='adopt'")
        if received is not None or expected_sha256 is not None:
            raise ValueError("received / expected_sha256 are only for writer='adopt'")
        if isinstance(exposure, dict):
            exposure = Exposure.from_dict(exposure)

        parse_workflow_yaml(yaml_content)  # never write a file the library cannot load
        yaml_content = strip_commons(yaml_content)
        if llm_defined:
            yaml_content = tag_llm_defined(yaml_content)
        data = parse_workflow_yaml(yaml_content)
        name = data.get("name", "untitled")
        self._check_contracts(name, data)

        parent_name = parent or name
        parent_path = next(iter(self._files_named(parent_name)), None)
        parent_text = parent_path.read_text() if parent_path else None
        parent_yaml = strip_commons(parent_text) if parent_text else None
        parent_block = read_commons(parent_text) if parent_text else None

        new_hash, why_unhashed = try_content_sha256(yaml_content)
        if new_hash is None:
            logger.warning("Workflow %r has no content hash: %s", name, why_unhashed)
        parent_hash = (parent_block or {}).get("content_sha256")
        if parent_yaml is not None and not parent_hash:
            parent_hash, _ = try_content_sha256(parent_yaml)

        def record(event: str, file: str | None, leak_record: dict | None) -> dict:
            return journal_record(
                event=event,
                name=name,
                file=file,
                writer=writer,
                content_sha256=new_hash,
                parent_sha256=parent_hash if parent_path is not None else None,
                parent_name=parent_name if parent_path is not None else None,
                sphere=self.sphere,
                device=self.device,
                reason=reason,
                leak=leak_record,
            )

        save_leak = None
        if exposure is not None and exposure.has_texts:
            try:
                save_leak = self._check_leaks(yaml_content, exposure, parent_yaml, writer)
            except LeakGuardRejected as e:
                self.journal.append(record(REJECTED, None, merge_leak(leak, e.record)))
                raise
        # A parent written before #229 has no block: unless it is an unmodified
        # built-in its lineage is unknown, so the save inherits foreign_users.
        parent_unknown = (
            parent_path is not None
            and parent_block is None
            and not (parent_hash and parent_hash in self.builtin_hashes())
        )
        foreign = exposure is not None and (
            exposure.foreign_users or has_foreign_users(exposure.user_ids, self.owner_user_id)
        )
        block = next_block(
            new_hash=new_hash,
            parent_block=parent_block,
            parent_hash=parent_hash,
            has_parent=parent_path is not None,
            sphere=self.sphere,
            foreign=foreign,
            parent_unknown=parent_unknown,
        )
        if exposure is not None:
            # Taint from other workflows the writer was shown (Exposure.with_shown)
            tainted = list(block.get("tainted_by") or [])
            block["tainted_by"] = tainted + [s for s in exposure.tainted_by if s not in tainted]

        filepath = _free_path(self.library_path, filename or workflow_filename(name))
        filepath.write_text(with_commons(yaml_content, block))
        self.journal.append(record(SAVED, filepath.name, merge_leak(leak, save_leak)))
        self._cache.pop(name, None)
        self._cache.pop(parent_name, None)
        logger.info(
            "Saved workflow %r (%s) by %s: sha256 %s, parent %s, foreign_users %s",
            name,
            filepath.name,
            writer,
            (new_hash or "-")[:12],
            (block["parent_sha256"] or "-")[:12],
            block["foreign_users"],
        )
        return filepath

    def _save_adopted(
        self,
        yaml_content: str,
        *,
        received: dict[str, Any] | None,
        expected_sha256: str | None,
        name: str | None,
        origin_pubkey: str | None,
        filename: str | None,
        sync: bool = False,
        replace: bool = False,
        fork_of: str | None = None,
        reason: str | dict | None = None,
    ) -> Path:
        """Save a received workflow, keeping its ``commons`` block (#229 S2b).

        Adoption (a judged import) and sync are not local changes: the received block
        stays verbatim once the YAML's hash is checked against it and against the
        offered or sent hash (``provenance.adopted_block``). The received local tags
        are dropped and ``llm-defined`` is never added. A name already used by another
        active workflow is refused, since a ``_N`` copy would shadow it, unless
        *replace* is set and the received version descends from it (a sync
        fast-forward, #236): then the old file is retired once the new one is written.
        A sync save keeps the sent ``supervised`` and is journaled with writer ``sync``.
        """
        if not isinstance(received, dict):
            raise AdoptionRefused("no received commons block")
        offered = received.get("content_sha256")
        if not isinstance(offered, str) or not offered:
            raise AdoptionRefused("received block has no content_sha256")
        if not expected_sha256 or expected_sha256 != offered:
            raise AdoptionRefused("received block hash does not match the offered hash")
        if received.get("foreign_users") is not False:
            raise AdoptionRefused("received workflow saw other users' runs (foreign_users)")
        parse_workflow_yaml(yaml_content)
        try:
            yaml_content = relabel(yaml_content, name=name)
        except NotHashableError as e:
            raise AdoptionRefused(f"received workflow is not hashable: {e}") from e
        actual, reason = try_content_sha256(yaml_content)
        if actual != offered:
            raise AdoptionRefused(
                f"content hash {(actual or reason or '-')[:16]} does not match "
                f"the offered {offered[:16]}"
            )
        local_name = parse_workflow_yaml(yaml_content).get("name", "untitled")
        from zebra_tasks.commons.supervised import is_reserved_name

        if is_reserved_name(local_name):
            raise AdoptionRefused(f"the name {local_name!r} is reserved for supervised runs")
        existing = next(iter(self._files_named(local_name)), None)
        superseded = None
        if existing is not None:
            existing_block = read_commons(existing.read_text()) or {}
            existing_hash = existing_block.get("content_sha256")
            if existing_hash == offered:
                logger.info("Workflow %r (%s) already adopted", local_name, offered[:12])
                return existing
            if not (replace and existing_hash in (received.get("ancestors") or [])):
                raise AdoptionRefused(f"a different workflow is already named {local_name!r}")
            superseded = existing

        block = adopted_block(
            received,
            sphere=self.sphere,
            adopted_at=datetime.now(UTC).isoformat(),
            origin_pubkey=origin_pubkey,
        )
        if sync:
            block["supervised"] = bool(received.get("supervised", False))
        if fork_of is not None:
            block["fork_of"] = fork_of
        filepath = _free_path(self.library_path, filename or workflow_filename(local_name))
        filepath.write_text(with_commons(yaml_content, block))
        if superseded is not None:
            self.retire(
                local_name,
                "fast-forwarded by a synced descendant (#236)",
                superseded_by=local_name,
                path=superseded,
            )
        if sync:
            self.journal.append(
                journal_record(
                    event=SAVED,
                    name=local_name,
                    file=filepath.name,
                    writer="sync",
                    content_sha256=offered,
                    parent_sha256=received.get("parent_sha256"),
                    parent_name=None,
                    sphere=self.sphere,
                    device=self.device,
                    reason=reason,
                    leak=None,
                )
            )
        self._cache.pop(local_name, None)
        logger.info(
            "Adopted workflow %r (%s): sha256 %s, origin %s",
            local_name,
            filepath.name,
            offered[:12],
            (block.get("origin_pubkey") or "-")[:12],
        )
        return filepath

    @staticmethod
    def _check_contracts(name: str, data: dict[str, Any]) -> None:
        """Refuse a workflow whose template references cannot resolve (#271)."""
        try:
            definition = load_definition_from_dict(data, source=name)
        except Exception:
            return  # the loader reports a malformed definition where it is used
        findings = validate_contracts(definition)
        for finding in findings:
            if finding.severity != ERROR:
                logger.warning("Workflow %r: %s", name, finding)
        errors = [str(f) for f in findings if f.severity == ERROR]
        errors += WorkflowLibrary._condition_errors(definition)
        errors += WorkflowLibrary._sandbox_errors(definition)
        if errors:
            raise WorkflowContractError(
                f"Workflow {name!r} breaks its contracts: " + "; ".join(errors)
            )

    @staticmethod
    def _condition_errors(definition: Any) -> list[str]:
        """Routing conditions the engine does not know (#373).

        A condition is the name of a registered condition, not an expression; the engine
        treats an unknown one as true, so the first such routing would always fire.
        """
        from zebra.tasks.actions import get_default_conditions

        from zebra_agent.ioc.discovery import discover_conditions

        used = [r for r in definition.routings if r.condition is not None]
        if not used:
            return []
        known = set(get_default_conditions()) | set(discover_conditions())
        return [
            f"routing '{r.source_task_id}' -> '{r.dest_task_id}': unknown condition "
            f"{r.condition!r} (a condition is one of {', '.join(sorted(known))}; "
            "expressions are not supported)"
            for r in used
            if r.condition not in known
        ]

    @staticmethod
    def _sandbox_errors(definition: Any) -> list[str]:
        """Violations of the ``python_exec`` sandbox contract in literal task code (#323).

        Code with a ``{{...}}`` reference is skipped: it is checked when it runs.
        """
        from zebra_tasks.compute.sandbox import check_task_code

        errors: list[str] = []
        for task_id, task_def in definition.tasks.items():
            code = task_def.properties.get("code")
            if task_def.action != "python_exec" or not isinstance(code, str):
                continue
            for finding in check_task_code(code) or []:
                errors.append(f"task '{task_id}' python_exec: {finding}")
        return errors

    @staticmethod
    def _check_leaks(
        yaml_content: str, exposure: Exposure, parent_yaml: str | None, writer: str
    ) -> dict | None:
        """Run the leak guard (#237) at save time; raise when a rejecting writer leaks.

        Returns the ``kept`` leak record when a non-rejecting writer's hits remain, and an
        ``error`` record when the check itself failed for a non-rejecting writer.
        """
        from zebra_tasks.agent.leak_guard import (
            LeakGuard,
            describe_hits,
            leak_record,
            rejection_reason,
        )

        guard = LeakGuard(
            run_texts=exposure.run_texts,
            goal_texts=exposure.goal_texts,
            parent_yaml=parent_yaml,
            allow_text=exposure.allow_text,
        )
        try:
            hits = guard.check(yaml_content)
        except Exception as e:
            if exposure.reject:
                raise LeakGuardRejected(
                    f"Leak guard: check failed, change not saved: {e}",
                    {"status": "rejected", "hits": [], "error": str(e)[:500]},
                ) from e
            logger.exception("Leak guard check failed at save (%s); saving anyway", writer)
            # Journalled as ``error`` so the version is never shared unchecked (#236).
            return {"status": "error", "hits": [], "error": str(e)[:500]}
        if not hits:
            return None
        if exposure.reject:
            raise LeakGuardRejected(rejection_reason(hits), leak_record("rejected", hits))
        logger.warning("Leak guard at save (%s) kept hits: %s", writer, describe_hits(hits))
        return leak_record("kept", hits)

    def _rewrite_block(self, path: Path, changes: dict[str, Any]) -> None:
        """Change bookkeeping keys of a file's block in place, keeping its mtime (#236).

        Never the content: the hash and lineage stay as they are.
        """
        text = path.read_text()
        block = read_commons(text)
        if block is None:
            raise ValueError(f"{path.name} has no commons block")
        block.update(changes)
        stat = path.stat()
        path.write_text(with_commons(text, block))
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self._cache.clear()

    def approve_share(self, name: str, sphere: str, expected_sha256: str) -> bool:
        """Add *sphere* to the current version's ``share_with`` (a human or earned approval).

        Only when the current version's hash is still *expected_sha256*: a version
        saved since the decision needs its own (every content change resets
        ``share_with``, #229). Returns whether it was recorded.
        """
        path = next(iter(self._files_named(name)), None)
        block = read_commons(path.read_text()) if path else None
        if block is None or block.get("content_sha256") != expected_sha256:
            return False
        share_with = [s for s in block.get("share_with") or [] if isinstance(s, str)]
        if sphere not in share_with:
            self._rewrite_block(path, {"share_with": [*share_with, sphere]})
        return True

    def set_fork_of(self, name: str, fork_of: str | None) -> bool:
        """Set (or clear) ``fork_of`` on the current file of *name*; False if none."""
        path = next(iter(self._files_named(name)), None)
        if path is None or read_commons(path.read_text()) is None:
            return False
        self._rewrite_block(path, {"fork_of": fork_of})
        return True

    def resolve_fork(self, name: str, fork_name: str, keep: str) -> str:
        """Resolve a sync fork (#236): ``keep`` is ``mine``, ``theirs`` or ``both``.

        - ``mine``: retire the fork *fork_name*, clear ``fork_of`` on *name*.
        - ``theirs``: retire *name*'s current file, give the fork's content the name
          *name* (the name is not hashed) and retire the fork copy.
        - ``both``: keep both as separate workflows, ``fork_of`` cleared on both.

        Returns the name that is current afterwards.

        Raises:
            ValueError: Unknown workflow or choice.
        """
        mine = next(iter(self._files_named(name)), None)
        theirs = next(iter(self._files_named(fork_name)), None)
        if mine is None or theirs is None:
            raise ValueError(f"no fork pair {name!r} / {fork_name!r}")
        if keep == "mine":
            self.retire(fork_name, f"fork resolved: kept {name!r} (#236)", superseded_by=name)
            self.set_fork_of(name, None)
            return name
        if keep == "both":
            self.set_fork_of(name, None)
            self.set_fork_of(fork_name, None)
            return name
        if keep != "theirs":
            raise ValueError(f"unknown fork choice {keep!r}")
        text = theirs.read_text()
        block = read_commons(text) or {}
        block["fork_of"] = None
        renamed = with_commons(relabel(text, name=name), block)
        self.retire(name, "fork resolved: kept the synced version (#236)", superseded_by=name)
        dest = _free_path(self.library_path, workflow_filename(name))
        dest.write_text(renamed)
        self.retire(fork_name, f"fork resolved: renamed to {name!r} (#236)", superseded_by=name)
        self._cache.clear()
        return name

    def commons_block(self, name: str) -> dict[str, Any] | None:
        """The provenance of workflow *name* (newest file, retired included).

        Its ``commons`` block; for a file written before #229 (no block) the
        ``legacy_block()``: clean for an unmodified built-in, else ``foreign_users``
        (unknown lineage fails closed). None when there is no such workflow.
        Writers that are shown other workflows fold these into their ``Exposure``.
        """
        self.ensure_initialized()
        for yaml_file in self._files_named(name, include_retired=True):
            text = yaml_file.read_text().split(_RETIRED_MARKER, 1)[0]
            block = read_commons(text)
            if block is not None:
                return block
            content_hash, _ = try_content_sha256(text)
            builtin = bool(content_hash) and content_hash in self.builtin_hashes()
            return legacy_block(builtin=builtin)
        return None

    # ------------------------------------------------------------------
    # Supervised use of imported workflows (#230)
    # ------------------------------------------------------------------

    def is_supervised(self, name: str) -> bool:
        """Whether workflow *name* needs a human's approval before each run.

        True when its ``commons`` block has ``supervised`` set (adopted workflows start
        so). Retired files count, since a retired workflow still loads by name.
        """
        block = self.commons_block(name)
        return bool(block and block.get("supervised"))

    @property
    def _supervision_path(self) -> Path:
        return self.journal.path.parent / SUPERVISION_FILE

    def _supervision_counts(self) -> dict[str, int]:
        try:
            data = json.loads(self._supervision_path.read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, int)}

    def _write_supervision_counts(self, counts: dict[str, int]) -> None:
        self._supervision_path.parent.mkdir(parents=True, exist_ok=True)
        self._supervision_path.write_text(json.dumps(counts, sort_keys=True))

    def _set_supervised(self, path: Path, block: dict[str, Any], supervised: bool) -> None:
        """Rewrite only the ``supervised`` flag of *path*'s block, in place.

        Local bookkeeping, not a content change: the hash, lineage and definition id are
        unchanged, the file keeps its mtime (so "newest file wins" is unaffected) and
        nothing is journaled as a new version.
        """
        stat = path.stat()
        text = path.read_text()
        path.write_text(with_commons(strip_commons(text), {**block, "supervised": supervised}))
        os.utime(path, (stat.st_atime, stat.st_mtime))
        name = parse_workflow_yaml(text).get("name")
        self._cache.pop(name, None)

    def _current_block(self, name: str) -> tuple[Path, dict[str, Any]] | None:
        path = next(iter(self._files_named(name)), None)
        if path is None:
            return None
        block = read_commons(path.read_text())
        return (path, block) if isinstance(block, dict) else None

    def record_supervised_run(self, name: str) -> dict[str, Any]:
        """Count one approved, successful run of supervised workflow *name*.

        After ``SUPERVISED_RUNS`` of them the flag clears. Returns ``{supervised, runs}``.
        """
        current = self._current_block(name)
        if current is None or not current[1].get("supervised"):
            return {"supervised": False, "runs": 0}
        path, block = current
        key = str(block.get("content_sha256") or path.name)
        counts = self._supervision_counts()
        counts[key] = counts.get(key, 0) + 1
        runs = counts[key]
        if runs >= SUPERVISED_RUNS:
            self._set_supervised(path, block, False)
            counts.pop(key, None)
            logger.info("Workflow %r is no longer supervised after %d approved runs", name, runs)
        self._write_supervision_counts(counts)
        return {"supervised": runs < SUPERVISED_RUNS, "runs": runs}

    def clear_supervision(self, name: str) -> bool:
        """The owner clears the supervised flag of *name*; returns whether it was set."""
        current = self._current_block(name)
        if current is None or not current[1].get("supervised"):
            return False
        path, block = current
        self._set_supervised(path, block, False)
        counts = self._supervision_counts()
        counts.pop(str(block.get("content_sha256") or path.name), None)
        self._write_supervision_counts(counts)
        logger.info("Supervision of workflow %r cleared by the owner", name)
        return True

    def resupervise_adopted(self) -> list[str]:
        """Emergency override: supervise every adopted workflow again; returns their names.

        An adopted workflow is one with ``adopted_at`` or ``origin_pubkey`` in its block
        (a local change keeps ``adopted_at``). Approved-run counts restart.
        """
        names: list[str] = []
        seen: set[str] = set()
        for wf in self.list_workflow_files():  # newest first: the current file per name
            if wf.name in seen:
                continue
            seen.add(wf.name)
            block = read_commons(wf.content)
            if not isinstance(block, dict) or not (
                block.get("adopted_at") or block.get("origin_pubkey")
            ):
                continue
            if not block.get("supervised"):
                self._set_supervised(wf.path, block, True)
            names.append(wf.name)
        self._write_supervision_counts({})
        if names:
            logger.warning("Emergency override: supervising adopted workflows again: %s", names)
        return names

    def builtin_hashes(self) -> set[str]:
        """Content hashes of the shipped built-in workflows (computed once)."""
        if self._builtin_hashes is None:
            hashes: set[str] = set()
            for directory in self._builtin_dirs:
                for path in directory.glob("*.yaml") if directory.is_dir() else []:
                    try:
                        content_hash, _ = try_content_sha256(path.read_text())
                    except OSError:
                        continue
                    if content_hash:
                        hashes.add(content_hash)
            self._builtin_hashes = hashes
        return self._builtin_hashes

    def get_workflow_yaml(self, name: str) -> str:
        """
        Get the YAML content of a workflow, without its ``commons`` block (#229).

        Every LLM writer reads workflows here, so none sees or copies the block.

        Args:
            name: Workflow name

        Returns:
            YAML content as string

        Raises:
            ValueError: If workflow not found
        """
        self.ensure_initialized()

        for yaml_file in self._files_named(name, include_retired=True):
            return strip_commons(yaml_file.read_text().split(_RETIRED_MARKER, 1)[0])

        raise ValueError(f"Workflow not found: {name}")

    def list_golden_tasks(self, workflow_name: str | None = None) -> list[GoldenTask]:
        """Return the golden tasks (#171), optionally only those for *workflow_name*."""
        tasks = load_golden_tasks(self.golden_path or golden_dir())
        if workflow_name is not None:
            tasks = [t for t in tasks if t.workflow == workflow_name]
        return tasks

    @property
    def retired_path(self) -> Path:
        """Directory holding retired workflows."""
        return self.library_path / RETIRED_DIR

    @staticmethod
    def _read_named(directory: Path) -> list[tuple[str, Path]]:
        """Return ``(name, path)`` for each parseable workflow file, newest first."""
        files = []
        for yaml_file in directory.glob("*.yaml"):
            try:
                data = yaml.safe_load(yaml_file.read_text())
            except Exception:
                continue
            if isinstance(data, dict) and data.get("name"):
                files.append((data["name"], yaml_file))
        files.sort(key=lambda f: f[1].stat().st_mtime, reverse=True)
        return files

    def _files_named(self, name: str, include_retired: bool = False) -> list[Path]:
        """Return files for workflow *name*: active (newest first), then retired.

        Several active files can share a name (the optimizer saves a modified
        workflow as ``foo_1.yaml``); the current version is resolved by lineage
        (``lineage_order``, #236), else the newest wins.
        """
        self.quarantine_unparseable()
        active = lineage_order([p for n, p in self._read_named(self.library_path) if n == name])
        if not include_retired:
            return active
        return active + [p for n, p in self._read_named(self.retired_path) if n == name]

    def list_workflow_files(self) -> list["WorkflowFile"]:
        """Return every active workflow file, newest first.

        Unlike ``list_workflows`` this keeps every file when several share a name,
        so the curator can retire superseded copies (#148). The files of one name are
        adjacent, the current one (``lineage_order``) first.
        """
        self.ensure_initialized()
        self.quarantine_unparseable()
        named = self._read_named(self.library_path)
        by_name: dict[str, list[Path]] = {}
        for name, path in named:
            by_name.setdefault(name, []).append(path)
        ordered = {name: lineage_order(paths) for name, paths in by_name.items()}
        files = []
        seen: set[str] = set()
        for name, _path in named:  # names in newest-first order, each name's files by lineage
            if name in seen:
                continue
            seen.add(name)
            for path in ordered[name]:
                content = path.read_text()
                data = yaml.safe_load(content) or {}
                tags = data.get("tags") or []
                block = data.get("commons")
                files.append(
                    WorkflowFile(
                        name=name,
                        path=path,
                        tags=tags if isinstance(tags, list) else [tags],
                        content=content,
                        modified_at=datetime.fromtimestamp(path.stat().st_mtime, UTC),
                        commons=block if isinstance(block, dict) else None,
                    )
                )
        return files

    def retire(
        self,
        name: str,
        reason: str,
        superseded_by: str | None = None,
        path: Path | None = None,
    ) -> Path:
        """Retire a workflow: hide it from listing and selection, keep it loadable.

        The YAML moves to ``retired/`` with the reason appended, so run history,
        the activity view and continuations still resolve it by name.

        Args:
            name: Workflow name.
            reason: Why it was retired (shown in the UI and the dream-cycle summary).
            superseded_by: Name of the workflow that replaces it, if any.
            path: Specific file to retire (for duplicate copies that share a name);
                defaults to the newest active file with this name.

        Returns:
            The path of the retired file.

        Raises:
            ValueError: If no active workflow with this name exists.
        """
        self.ensure_initialized()
        if path is None:
            active = self._files_named(name)
            if not active:
                raise ValueError(f"Workflow not found: {name}")
            path = active[0]

        self.retired_path.mkdir(parents=True, exist_ok=True)
        dest = _free_path(self.retired_path, path.name)
        meta = {
            "reason": reason,
            "retired_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "superseded_by": superseded_by,
        }
        content = path.read_text().rstrip("\n") + "\n"
        dest.write_text(content + _RETIRED_MARKER + yaml.safe_dump({"retired": meta}))
        path.unlink()
        self._cache.pop(name, None)
        return dest

    def quarantine_unparseable(self) -> list[Path]:
        """Move active workflow files that do not parse to ``retired/`` (#158).

        Each one is replaced by a parseable stub (named ``<name> [unparseable]``,
        tagged ``unparseable``, raw text in ``unparseable_content``) with the usual
        retirement metadata, so it shows in the retired list but is never selected,
        loaded or restored, and later scans no longer re-parse it. Only the library
        directory is scanned; built-in workflows shipped in the repo are not.

        Returns:
            The retired stub files written by this call.
        """
        if not self.library_path.is_dir():
            return []
        moved = []
        for path in sorted(self.library_path.glob("*.yaml")):
            try:
                raw = path.read_text(errors="replace")
            except FileNotFoundError:
                continue  # moved or deleted by a concurrent scan
            try:
                parse_workflow_yaml(raw)
                continue
            except ValueError as e:
                error = " ".join(str(e).split())
            name = _recover_name(raw) or path.stem
            self.retired_path.mkdir(parents=True, exist_ok=True)
            dest = _free_path(self.retired_path, path.stem + _UNPARSEABLE_SUFFIX)
            # Claim the file with an atomic rename, so concurrent scans (web and
            # daemon share the library) never write two stubs for it.
            try:
                path.rename(dest)
            except FileNotFoundError:
                continue
            stub = {
                "name": f"{name} [unparseable]",
                "description": f"Unparseable workflow file {path.name}; raw text kept below.",
                "tags": [UNPARSEABLE_TAG],
                "unparseable_content": raw,
            }
            meta = {
                "reason": f"unparseable: {error}"[:500],
                "retired_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "superseded_by": None,
            }
            dest.write_text(
                yaml.dump(stub, Dumper=_BlockDumper, sort_keys=False, allow_unicode=True)
                + _RETIRED_MARKER
                + yaml.safe_dump({"retired": meta})
            )
            self._cache.pop(name, None)
            logger.warning("Retired unparseable workflow file %s → %s: %s", path, dest, error)
            moved.append(dest)
        return moved

    def restore(self, name: str) -> Path:
        """Restore a retired workflow to the active library.

        The file keeps its ``commons`` block; one without a block gets a re-derived
        block (#269): the built-in block for a shipped built-in, else ``foreign_users``.

        Returns:
            The path of the restored file.

        Raises:
            ValueError: If it is not retired, or an active workflow already has the name.
        """
        self.ensure_initialized()
        if self._files_named(name):
            raise ValueError(f"An active workflow named {name!r} already exists")
        retired = [p for n, p in self._read_named(self.retired_path) if n == name]
        if not retired:
            raise ValueError(f"No retired workflow named {name!r}")
        source = retired[0]
        if "unparseable_content" in (yaml.safe_load(source.read_text()) or {}):
            raise ValueError(
                f"{name!r} is an unparseable workflow file and cannot be restored; "
                "fix its YAML (kept in the retired file) and add it again"
            )
        text = source.read_text().split(_RETIRED_MARKER, 1)[0]
        if read_commons(text) is None:
            # Re-derive a block (#269): clean if it is a shipped built-in, else fail closed.
            content_hash, _ = try_content_sha256(text)
            if content_hash and content_hash in self.builtin_hashes():
                block = builtin_block(content_hash, self.sphere)
            else:
                block = next_block(
                    new_hash=content_hash,
                    parent_block=None,
                    parent_hash=None,
                    has_parent=False,
                    sphere=self.sphere,
                    foreign=True,
                )
            text = with_commons(text, block)
        dest = _free_path(self.library_path, source.name)
        dest.write_text(text)
        source.unlink()
        self._cache.pop(name, None)
        return dest

    async def list_retired_workflows(self) -> list[WorkflowInfo]:
        """List retired workflows, most recently retired first."""
        if not self.retired_path.exists():
            return []
        retired = []
        for yaml_file in self.retired_path.glob("*.yaml"):
            info = await self._load_workflow_info(yaml_file)
            if info is None:
                continue
            data = yaml.safe_load(yaml_file.read_text()) or {}
            info.retired = data.get("retired") or {}
            retired.append(info)
        retired.sort(key=lambda w: str(w.retired.get("retired_at", "")), reverse=True)
        return retired

    async def get_context_for_llm(self) -> str:
        """
        Format the workflow library for LLM context.

        Returns:
            Formatted string describing available workflows
        """
        workflows = await self.list_workflows()

        if not workflows:
            return "No workflows available yet."

        lines = ["Available workflows:"]
        for w in workflows:
            tags_str = ", ".join(w.tags) if w.tags else "none"
            success_pct = f"{w.success_rate:.0%}" if w.use_count > 0 else "N/A"
            lines.append(
                f"- {w.name}: {w.description} "
                f"(success: {success_pct}, uses: {w.use_count}, tags: {tags_str})"
            )

        return "\n".join(lines)

    def copy_builtin_workflows(self, builtin_path: Path) -> tuple[int, list[str]]:
        """
        Copy built-in workflows to the library, overwriting if the built-in version is newer.

        A workflow is copied when:
        - The destination file doesn't exist yet and the built-in was never retired, OR
        - The built-in YAML has a higher ``version`` number than the installed copy, OR
        - It has a higher ``version`` than its retired copy (#224). The retired file is
          renamed ``<stem>.builtin-v<N>.yaml`` so it no longer blocks the built-in.

        A built-in retired at the same or a higher version stays retired (#148); if
        another file with its name runs in its place, a warning is logged. Installing a
        newer version retires every other active file with the workflow's name: those
        are dream-cycle copies of the older built-in (#224).

        Installed files carry the built-in ``commons`` block (``builtin_block``, #269);
        an installed copy without one whose content is the shipped content is stamped
        in place, mtime kept.

        Args:
            builtin_path: Path to directory containing built-in workflows

        Returns:
            Tuple of (count_copied_or_updated, list_of_upgraded_workflow_names).
            Upgraded names are workflows that already existed (active or retired) and
            were replaced with a newer version.
        """
        self.ensure_initialized()

        if not builtin_path.exists():
            return 0, []
        if builtin_path.resolve() not in [d.resolve() for d in self._builtin_dirs]:
            self._builtin_dirs.append(builtin_path)
            self._builtin_hashes = None

        copied = 0
        upgraded_names: list[str] = []
        for yaml_file in builtin_path.glob("*.yaml"):
            try:
                data = yaml.safe_load(yaml_file.read_text()) or {}
            except Exception:
                data = {}
            name = data.get("name") if isinstance(data, dict) else None
            version = _yaml_version(yaml_file)
            dest = self.library_path / yaml_file.name
            retired = self.retired_path / yaml_file.name

            upgrade = False
            if retired.exists():
                retired_version = _yaml_version(retired)
                if version <= retired_version:
                    # Retired by the curator or a user; don't bring it back (#148)
                    self._warn_if_shadowed(name, version)
                    continue
                stale = f"{yaml_file.stem}.builtin-v{retired_version}.yaml"
                retired.rename(_free_path(self.retired_path, stale))
                upgrade = True
            elif dest.exists():
                if version <= _yaml_version(dest):
                    self._backfill_builtin_block(dest, yaml_file)
                    continue
                upgrade = True

            shipped = yaml_file.read_text()
            content_hash, _ = try_content_sha256(shipped)
            dest.write_text(with_commons(shipped, builtin_block(content_hash, self.sphere)))
            copied += 1
            if name:
                self._cache.pop(name, None)
                if upgrade:
                    upgraded_names.append(name)
                    self._retire_stale_copies(name, dest, version)

        return copied, upgraded_names

    def _backfill_builtin_block(self, dest: Path, shipped: Path) -> None:
        """Stamp an installed built-in that has no ``commons`` block (#269).

        Only when its content is the shipped content; its mtime is kept so the
        newest-file-wins order (dream copies vs built-in, #224) does not change.
        """
        text = dest.read_text()
        if read_commons(text) is not None:
            return
        content_hash, _ = try_content_sha256(text)
        if content_hash is None or content_hash != try_content_sha256(shipped.read_text())[0]:
            return
        stat = dest.stat()
        dest.write_text(with_commons(text, builtin_block(content_hash, self.sphere)))
        os.utime(dest, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        logger.info("Stamped built-in %s with its commons block (#269)", dest.name)

    def _retire_stale_copies(self, name: str, builtin: Path, version: int) -> None:
        """Retire active files named *name* other than the just-installed built-in (#224)."""
        for path in self._files_named(name):
            if path.resolve() == builtin.resolve():
                continue
            dest = self.retire(
                name,
                f"based on an older built-in; built-in v{version} shipped (#224)",
                superseded_by=name,
                path=path,
            )
            logger.info("Retired %s → %s: built-in %r v%s shipped", path, dest, name, version)

    def _warn_if_shadowed(self, name: str | None, version: int) -> None:
        """Log when a retired built-in is replaced by another active file (#224)."""
        active = self._files_named(name) if name else []
        if active:
            logger.warning(
                "Built-in workflow %r v%s is retired and shadowed by %s (v%s); "
                "ship a higher built-in version to replace it (#224)",
                name,
                version,
                active[0].name,
                _yaml_version(active[0]),
            )

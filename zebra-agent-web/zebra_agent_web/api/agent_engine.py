"""Zebra agent singleton for the web API.

Provides shared WorkflowLibrary, MetricsStore, MemoryStore, and AgentLoop instances
that can be used across all agent views.
"""

import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from django.conf import settings

if TYPE_CHECKING:
    from zebra_agent.budget import BudgetManager
    from zebra_agent.library import WorkflowLibrary
    from zebra_agent.loop import AgentLoop

    from zebra_agent_web.ethics_audit_store import DjangoEthicsAuditStore
    from zebra_agent_web.knowledge_store import DjangoPersonalKnowledgeStore
    from zebra_agent_web.memory_store import DjangoMemoryStore
    from zebra_agent_web.metrics_store import DjangoMetricsStore
    from zebra_agent_web.profile_store import DjangoProfileStore
    from zebra_agent_web.project_store import DjangoProjectStore
    from zebra_agent_web.trust_store import DjangoTrustStore

logger = logging.getLogger(__name__)

# Global instances
_library: "WorkflowLibrary | None" = None
_metrics: "DjangoMetricsStore | None" = None
_memory: "DjangoMemoryStore | None" = None
_profile: "DjangoProfileStore | None" = None
_knowledge: "DjangoPersonalKnowledgeStore | None" = None
_ethics_audit: "DjangoEthicsAuditStore | None" = None
_trust: "DjangoTrustStore | None" = None
_projects: "DjangoProjectStore | None" = None
_agent_loop: "AgentLoop | None" = None
_budget_manager: "BudgetManager | None" = None
_initialized = False
#: True while ``_async_init`` runs; set before its first await, so a concurrent caller waits.
_initializing = False


def _get_agent_settings() -> dict:
    """Get agent settings from Django settings or defaults."""
    return getattr(
        settings,
        "ZEBRA_AGENT_SETTINGS",
        {
            "LIBRARY_PATH": "~/.zebra/workflows",
            "LLM_MODEL": None,
        },
    )


def initialize() -> None:
    """Initialize the Zebra agent components.

    Called once when Django starts (from ApiConfig.ready()).
    """
    global _initialized
    if _initialized:
        return

    logger.info("Zebra agent will be initialized on first request")
    _initialized = True


async def install_builtin_workflows(library: "WorkflowLibrary", builtin_path: Path) -> int:
    """Copy new and upgraded built-in workflows into the library.

    Stored definitions of the old versions are kept: their ids include the version,
    so they never shadow the new one, and processes still running on an old
    version (e.g. a parked human task) load their definition by that id (#219).

    Returns:
        The number of workflows copied or upgraded.
    """
    if not builtin_path.exists():
        return 0
    copied, upgraded_names = library.copy_builtin_workflows(builtin_path)
    if copied > 0:
        logger.info(f"Copied/upgraded {copied} built-in workflows to library: {upgraded_names}")
    return copied


#: A long-lived event loop (own daemon thread) that every initialisation runs on (#231).
_init_loop = None
_init_loop_lock = threading.Lock()


def _get_init_loop():
    """The init loop, started on first use. It outlives any request or ``asyncio.run`` loop."""
    global _init_loop
    import asyncio

    with _init_loop_lock:
        if _init_loop is None:
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, name="zebra-agent-init", daemon=True).start()
            _init_loop = loop
        return _init_loop


async def _async_init() -> None:
    """Initialise the agent once; a failure resets it so the next caller retries.

    The work runs on ``_get_init_loop()`` and the caller waits on it through
    ``asyncio.shield``: a caller that goes away (the health check's 5 s client timeout), even
    with its whole event loop (``async_to_sync``, ``asyncio.run``), cannot cancel or destroy
    it. Before, a cancelled caller counted as a failure, so each health probe threw the
    initialisation away and started again, and the container never became healthy (#231).
    """
    global _initializing
    import asyncio

    if _library is not None or _initializing:
        return
    _initializing = True
    future = asyncio.run_coroutine_threadsafe(_run_init(), _get_init_loop())
    await asyncio.shield(asyncio.wrap_future(future))


async def _run_init() -> None:
    """Run ``_do_init``; on a real failure leave nothing half-initialised."""
    global _library, _initializing

    try:
        await _do_init()
    except BaseException:
        _library = None  # not half-initialised: the next ensure_initialized() starts again
        raise
    finally:
        _initializing = False


async def _do_init() -> None:
    """Async initialization of agent components."""
    global _library, _metrics, _memory, _profile, _ethics_audit, _trust, _projects, _agent_loop

    # Import here to avoid issues at module load time
    from zebra_agent.library import WorkflowLibrary
    from zebra_agent.loop import DEFAULT_GOAL_TIMEOUT, AgentLoop

    from zebra_agent_web.api.engine import ensure_initialized as ensure_workflow_engine
    from zebra_agent_web.api.engine import get_engine
    from zebra_agent_web.ethics_audit_store import DjangoEthicsAuditStore
    from zebra_agent_web.knowledge_store import DjangoPersonalKnowledgeStore
    from zebra_agent_web.memory_store import DjangoMemoryStore
    from zebra_agent_web.metrics_store import DjangoMetricsStore
    from zebra_agent_web.profile_store import DjangoProfileStore
    from zebra_agent_web.project_store import DjangoProjectStore
    from zebra_agent_web.trust_store import DjangoTrustStore

    agent_settings = _get_agent_settings()

    # Initialize metrics store (Django ORM)
    logger.info("Initializing metrics store (Django)")
    _metrics = DjangoMetricsStore()
    await _metrics.initialize()

    # Initialize memory store (Django ORM)
    logger.info("Initializing memory store (Django)")
    _memory = DjangoMemoryStore()
    await _memory.initialize()

    # Initialize values-profile store (Django ORM, F18)
    logger.info("Initializing profile store (Django)")
    _profile = DjangoProfileStore()
    await _profile.initialize()

    # Initialize personal knowledge store (Django ORM, F31)
    logger.info("Initializing knowledge store (Django)")
    global _knowledge
    _knowledge = DjangoPersonalKnowledgeStore()
    await _knowledge.initialize()

    # Initialize ethics audit store (Django ORM, F20)
    logger.info("Initializing ethics audit store (Django)")
    _ethics_audit = DjangoEthicsAuditStore()
    await _ethics_audit.initialize()

    # Initialize trust store (Django ORM, F12)
    logger.info("Initializing trust store (Django)")
    _trust = DjangoTrustStore()
    await _trust.initialize()

    # Initialize project store (Django ORM, #361)
    logger.info("Initializing project store (Django)")
    _projects = DjangoProjectStore()
    await _projects.initialize()

    # Initialize workflow library
    library_path = Path(agent_settings["LIBRARY_PATH"]).expanduser()
    logger.info(f"Initializing workflow library at {library_path}")
    from zebra_agent_web.api.commons_owner import resolve_commons_owner
    from zebra_agent_web.middleware import get_current_user_id

    _library = WorkflowLibrary(
        library_path,
        _metrics,
        owner_resolver=resolve_commons_owner,
        stats_viewer=get_current_user_id,
    )
    _library.ensure_initialized()
    await _library.refresh_owner()

    # Copy built-in workflows if library is empty
    builtin_path = Path(__file__).parent.parent.parent.parent / "zebra-agent" / "workflows"
    if not builtin_path.exists():
        # Try alternate location (installed package)
        import zebra_agent

        builtin_path = Path(zebra_agent.__file__).parent.parent / "workflows"

    await install_builtin_workflows(_library, builtin_path)

    # Ensure workflow engine is initialized
    await ensure_workflow_engine()
    engine = get_engine()

    # Initialize budget manager
    from zebra_agent.budget import BudgetManager

    global _budget_manager
    _budget_manager = BudgetManager(
        daily_budget_usd=agent_settings.get("DAILY_BUDGET_USD", 50.0),
        metrics_store=_metrics,
        reset_hour=agent_settings.get("BUDGET_RESET_HOUR", 0),
        warning_threshold_usd=agent_settings.get("GOAL_COST_WARNING_USD", 5.0),
    )

    # Inject budget manager, ethics audit, trust and project stores into engine extras
    engine.extras["__budget_manager__"] = _budget_manager
    engine.extras["__ethics_audit_store__"] = _ethics_audit
    engine.extras["__trust_store__"] = _trust
    engine.extras["__project_store__"] = _projects
    # Commons S3 (#230): stop state (Commons off, kill switch) and held certs/revokes
    from zebra_agent_web.api.commons_import import WebCommonsServices

    engine.extras["__commons__"] = WebCommonsServices()
    # Onboarding (#276): refuse onboarding LLM calls once today's onboarding cap is spent
    from zebra_tasks.llm.client import LLM_GUARD_KEY

    from zebra_agent_web.api.onboarding import llm_guard

    engine.extras[LLM_GUARD_KEY] = llm_guard
    # Skill sync over the private relay (#246): only with COMMONS_ENABLED + ZEBRA_SYNC_RELAY.
    from zebra_agent_web.api.commons_sync import SYNC_KEY, build_sync_service

    sync = await build_sync_service(_library)
    if sync is not None:
        engine.extras[SYNC_KEY] = sync
    # Public Commons offers (#231): only with COMMONS_ENABLED + ZEBRA_COMMONS_RELAYS.
    from zebra_agent_web.api.commons_publish import PUBLISHER_KEY, build_commons_publisher

    publisher = await build_commons_publisher(_library)
    if publisher is not None:
        engine.extras[PUBLISHER_KEY] = publisher
    # Reading offers + attestations (#232): only alongside a publisher.
    from zebra_agent_web.api.commons_exchange import EXCHANGE_KEY, build_commons_exchange

    exchange = await build_commons_exchange(publisher)
    if exchange is not None:
        engine.extras[EXCHANGE_KEY] = exchange

    # Initialize agent loop with memory and personal knowledge store
    _agent_loop = AgentLoop(
        library=_library,
        engine=engine,
        metrics=_metrics,
        memory=_memory,
        profile=_profile,
        knowledge=_knowledge,
        model=agent_settings.get("LLM_MODEL"),
        goal_timeout=agent_settings.get("GOAL_TIMEOUT_SECONDS", DEFAULT_GOAL_TIMEOUT),
    )

    logger.info("Zebra agent initialized successfully")


def get_library() -> "WorkflowLibrary":
    """Get the WorkflowLibrary instance.

    Raises:
        RuntimeError: If the library hasn't been initialized.
    """
    if _library is None:
        raise RuntimeError("Library not initialized. Call ensure_initialized() first.")
    return _library


def get_metrics() -> "DjangoMetricsStore":
    """Get the DjangoMetricsStore instance.

    Raises:
        RuntimeError: If metrics hasn't been initialized.
    """
    if _metrics is None:
        raise RuntimeError("Metrics not initialized. Call ensure_initialized() first.")
    return _metrics


def get_memory() -> "DjangoMemoryStore":
    """Get the DjangoMemoryStore instance.

    Raises:
        RuntimeError: If memory hasn't been initialized.
    """
    if _memory is None:
        raise RuntimeError("Memory not initialized. Call ensure_initialized() first.")
    return _memory


def get_profile() -> "DjangoProfileStore":
    """Get the DjangoProfileStore instance.

    Raises:
        RuntimeError: If the profile store hasn't been initialized.
    """
    if _profile is None:
        raise RuntimeError("Profile store not initialized. Call ensure_initialized() first.")
    return _profile


def get_knowledge() -> "DjangoPersonalKnowledgeStore":
    """Get the DjangoPersonalKnowledgeStore instance.

    Raises:
        RuntimeError: If the knowledge store hasn't been initialized.
    """
    if _knowledge is None:
        raise RuntimeError("Knowledge store not initialized. Call ensure_initialized() first.")
    return _knowledge


def get_ethics_audit() -> "DjangoEthicsAuditStore":
    """Get the DjangoEthicsAuditStore instance."""
    if _ethics_audit is None:
        raise RuntimeError("Ethics audit store not initialized. Call ensure_initialized() first.")
    return _ethics_audit


def get_trust() -> "DjangoTrustStore":
    """Get the DjangoTrustStore instance."""
    if _trust is None:
        raise RuntimeError("Trust store not initialized. Call ensure_initialized() first.")
    return _trust


def get_projects() -> "DjangoProjectStore":
    """Get the DjangoProjectStore instance.

    Raises:
        RuntimeError: If the project store hasn't been initialized.
    """
    if _projects is None:
        raise RuntimeError("Project store not initialized. Call ensure_initialized() first.")
    return _projects


def get_agent_loop() -> "AgentLoop":
    """Get the AgentLoop instance.

    Raises:
        RuntimeError: If the agent loop hasn't been initialized.
    """
    if _agent_loop is None:
        raise RuntimeError("Agent loop not initialized. Call ensure_initialized() first.")
    return _agent_loop


def get_budget_manager() -> "BudgetManager":
    """Get the BudgetManager instance.

    Raises:
        RuntimeError: If the budget manager hasn't been initialized.
    """
    if _budget_manager is None:
        raise RuntimeError("Budget manager not initialized. Call ensure_initialized() first.")
    return _budget_manager


#: How long a caller waits for an initialisation another caller started.
INIT_WAIT_SECONDS = 120


async def ensure_initialized() -> None:
    """Ensure the agent is initialized (async).

    Call this at the start of any async view that needs the agent. Initialised means the
    agent loop exists, not just the library: the library is set early, so a second caller
    arriving mid-initialisation waits for it (from any thread or event loop) instead of
    using an agent with no loop and no engine extras (#231).
    """
    if _agent_loop is not None:
        await refresh_commons_owner()
        return
    if not _initializing:
        await _async_init()
        if _agent_loop is not None:
            return
    await _wait_for_init()


async def _wait_for_init() -> None:
    """Wait for the initialisation in progress; start it again if that one failed."""
    import asyncio
    import time

    deadline = time.monotonic() + INIT_WAIT_SECONDS
    while _agent_loop is None:
        if not _initializing:  # the other initialisation ended without an agent loop
            await _async_init()
            if _agent_loop is None:
                raise RuntimeError("Zebra agent initialisation failed")
            return
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"Zebra agent initialisation did not finish within {INIT_WAIT_SECONDS}s"
            )
        await asyncio.sleep(0.1)


async def refresh_commons_owner() -> None:
    """Resolve the library's Commons owner while it is unknown (#229).

    A fresh install has no user until setup, so the owner is picked up later.
    """
    if getattr(_library, "owner_user_id", 0) is None and hasattr(_library, "refresh_owner"):
        await _library.refresh_owner()


def run_async(coro):
    """Run an async coroutine from sync code.

    This is used to bridge Django's sync views with our async agent code.
    For better performance, use async views directly.
    """
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # No running loop, create one
        return asyncio.run(coro)
    else:
        # There's a running loop, use it
        if loop.is_running():
            # We're in an async context, need to use a new thread
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor() as pool:
                future = pool.submit(asyncio.run, coro)
                return future.result()
        else:
            return loop.run_until_complete(coro)

"""Who is reading: the viewer of stored rows (#242, REQ-USR-002).

A store read names the user it reads for (``viewer``) or says it reads for the Zebra
itself (``system=True``: the engine, recovery, the budget, upkeep). A store that holds
several users' rows refuses a read that names neither.
"""

import logging

from zebra.core.exceptions import ViewerRequiredError

logger = logging.getLogger(__name__)

#: The viewer of a process nobody owns: it sees only rows nobody owns. No user has id 0.
UNOWNED = 0


def as_viewer(user_id: object) -> int:
    """*user_id* as a viewer: ``UNOWNED`` when it is missing or not a user id."""
    if isinstance(user_id, bool):
        return UNOWNED
    try:
        return int(user_id)  # type: ignore[call-overload, no-any-return]
    except (TypeError, ValueError):
        return UNOWNED


def owned_by(user_id: object, viewer: int | None) -> bool:
    """Whether a single-user store shows *viewer* a row of *user_id*; None shows every row."""
    return viewer is None or as_viewer(user_id) == viewer


def check_viewer(
    viewer: int | None, system: bool, *, default: int | None = None, what: str = "store read"
) -> int | None:
    """Return the viewer to filter by, or None for a system read.

    Args:
        viewer: The user the read is for.
        system: Read every user's rows, for the Zebra itself.
        default: The viewer when none is named (a web request's signed-in user).
        what: Names the read in the error and the log.

    Raises:
        ViewerRequiredError: Neither a viewer nor ``system=True``.
        ValueError: Both.
    """
    if system:
        if viewer is not None:
            raise ValueError(f"{what}: pass a viewer or system=True, not both")
        return None
    chosen = viewer if viewer is not None else default
    if chosen is None:
        # Callers often catch store errors and carry on without the data, so log it here.
        logger.error("ViewerRequiredError: %s without a viewer", what, stack_info=True)
        raise ViewerRequiredError(f"{what} needs a viewer or system=True")
    return chosen

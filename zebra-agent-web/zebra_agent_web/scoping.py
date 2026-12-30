"""Which stored rows a user may see: the one rule every Django store read applies (#242).

- A row belongs to its ``user_id``, and only that user sees it.
- A row with no user (work of the Zebra itself, or older than the column) is seen by the
  Zebra's owner (``commons_identity``), as for processes (#370).
- A read that names nobody raises ``ViewerRequiredError``. ``system=True`` reads every row,
  for the Zebra's own upkeep. Inside a web request the signed-in user is the default.

Plain ORM filters only, so the rule is the same on Oracle, PostgreSQL and SQLite. Sharing
(#59) and projects (#366) belong here too.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Q, QuerySet
from zebra.storage.viewer import UNOWNED, check_viewer

from zebra_agent_web.middleware import get_current_user_id


def resolve_viewer(viewer: int | None, system: bool, what: str) -> int | None:
    """The viewer of a store read: named, else the request's user; None for ``system``.

    Raises:
        ViewerRequiredError: Nobody is named, there is no request user, and not ``system``.
    """
    return check_viewer(viewer, system, default=get_current_user_id(), what=what)


def visible_filter(viewer: int | None, field: str = "user_id") -> Q:
    """Filter for the rows *viewer* may see (sync ORM). *viewer* is from ``resolve_viewer``."""
    if viewer is None:
        return Q()
    nobodys = Q(**{f"{field}__isnull": True})
    if viewer == UNOWNED:
        return nobodys
    own = Q(**{field: viewer})
    return own | nobodys if is_owner_id(viewer) else own


def visible_to(qs: QuerySet[Any], viewer: int | None, field: str = "user_id") -> QuerySet[Any]:
    """Limit *qs* to the rows *viewer* may see (sync ORM); None is a system read."""
    return qs if viewer is None else qs.filter(visible_filter(viewer, field))


def may_see(user_id: int | None, viewer: int) -> bool:
    """``visible_filter`` for one row's *user_id* (sync ORM)."""
    if user_id is None:
        return viewer == UNOWNED or is_owner_id(viewer)
    return user_id == viewer


def visible_sql(viewer: int | None, alias: str = "t") -> tuple[str, dict[str, int] | None]:
    """``visible_filter`` as a raw SQL predicate and its binds, for vector search (#169)."""
    if viewer is None:
        return "", None
    if viewer == UNOWNED:
        return f"{alias}.user_id IS NULL", None
    # Bind names must not be Oracle reserved words (UID → ORA-01745).
    own = f"{alias}.user_id = %(owner_id)s"
    if is_owner_id(viewer):
        own = f"({own} OR {alias}.user_id IS NULL)"
    return own, {"owner_id": viewer}


def is_owner_id(user_id: int) -> bool:
    """Whether *user_id* is the Zebra's owner (sync ORM)."""
    from zebra_agent_web.api.commons_identity import owner_id_sync

    return owner_id_sync() == user_id

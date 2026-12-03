"""Database selection for Zebra's Django settings (#305).

``ZEBRA_DB_ENGINE`` picks the backend: ``oracle``, ``postgresql`` (alias
``postgres``) or ``sqlite``. Unset, it stays backward compatible: Oracle when
``ORACLE_DSN`` is set, else SQLite. An unknown value fails loudly rather than
silently falling back to SQLite (a running Zebra must not land on SQLite).

PostgreSQL reads the standard libpq variables: ``PGHOST``, ``PGPORT``,
``PGDATABASE``, ``PGUSER``, ``PGPASSWORD`` (``PGSSLMODE`` and friends are read
by libpq itself).

Least privilege (#336): ``PGUSER`` may be a DML-only role. Commands that change the
schema (``migrate``) then connect as ``ZEBRA_PG_MIGRATE_USER`` /
``ZEBRA_PG_MIGRATE_PASSWORD``, the schema owner, when those are set. Only the one-shot
migrate container is given them; web and daemon never see the owner's password.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from django.core.exceptions import ImproperlyConfigured

ORACLE = "oracle"
POSTGRESQL = "postgresql"
SQLITE = "sqlite"

_ALIASES = {
    "oracle": ORACLE,
    "postgresql": POSTGRESQL,
    "postgres": POSTGRESQL,
    "sqlite": SQLITE,
    "sqlite3": SQLITE,
}


def db_engine(env: Mapping[str, str]) -> str:
    """Return the selected engine name (``oracle`` / ``postgresql`` / ``sqlite``).

    Raises:
        ImproperlyConfigured: If ``ZEBRA_DB_ENGINE`` names an unsupported engine.
    """
    raw = (env.get("ZEBRA_DB_ENGINE") or "").strip().lower()
    if not raw:
        return ORACLE if env.get("ORACLE_DSN") else SQLITE
    try:
        return _ALIASES[raw]
    except KeyError:
        raise ImproperlyConfigured(
            f"ZEBRA_DB_ENGINE={raw!r} is not supported; use oracle, postgresql or sqlite"
        ) from None


# Management commands that run DDL and so connect as the migrate (owner) role (#336).
DDL_COMMANDS = frozenset({"migrate"})


def is_ddl_command(argv: Sequence[str]) -> bool:
    """True when ``argv`` is a ``manage.py`` / ``django-admin`` command that changes the schema."""
    return len(argv) > 1 and argv[1] in DDL_COMMANDS


def database_config(
    env: Mapping[str, str], sqlite_path: Path | str, *, ddl: bool = False
) -> dict[str, Any]:
    """Build Django's ``DATABASES["default"]`` from the environment.

    Args:
        env: Environment variables.
        sqlite_path: SQLite file used when no server database is chosen.
        ddl: The process will change the schema; on PostgreSQL it then connects as
            ``ZEBRA_PG_MIGRATE_USER`` / ``ZEBRA_PG_MIGRATE_PASSWORD`` when the user is set.
    """
    engine = db_engine(env)
    if engine == ORACLE:
        return {
            "ENGINE": "zebra_agent_web.db_backends.oracle",
            "NAME": env.get("ORACLE_DSN", ""),
            "USER": env.get("ORACLE_USERNAME", ""),
            "PASSWORD": env.get("ORACLE_PASSWORD", ""),
        }
    if engine == POSTGRESQL:
        user, password = env.get("PGUSER", "zebra"), env.get("PGPASSWORD", "")
        if ddl and env.get("ZEBRA_PG_MIGRATE_USER"):
            user = env["ZEBRA_PG_MIGRATE_USER"]
            password = env.get("ZEBRA_PG_MIGRATE_PASSWORD", "")
        return {
            "ENGINE": "zebra_agent_web.db_backends.postgresql",
            "NAME": env.get("PGDATABASE", "zebra"),
            "USER": user,
            "PASSWORD": password,
            "HOST": env.get("PGHOST", "localhost"),
            "PORT": env.get("PGPORT", "5432"),
        }
    return {"ENGINE": "django.db.backends.sqlite3", "NAME": sqlite_path}

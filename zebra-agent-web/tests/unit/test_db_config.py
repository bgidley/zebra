"""#305: the database backend is chosen explicitly, Oracle stays the default with ORACLE_DSN."""

from __future__ import annotations

import os
import runpy
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured
from zebra_agent_web.db_config import database_config, db_engine, is_ddl_command

SQLITE_PATH = Path("/tmp/zebra-test.sqlite3")


def test_unset_without_oracle_dsn_is_sqlite():
    assert database_config({}, SQLITE_PATH) == {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": SQLITE_PATH,
    }


def test_unset_with_oracle_dsn_is_oracle_as_before():
    env = {"ORACLE_DSN": "dsn", "ORACLE_USERNAME": "u", "ORACLE_PASSWORD": "p"}

    assert database_config(env, SQLITE_PATH) == {
        "ENGINE": "zebra_agent_web.db_backends.oracle",
        "NAME": "dsn",
        "USER": "u",
        "PASSWORD": "p",
    }


@pytest.mark.parametrize("value", ["postgresql", "postgres", " PostgreSQL "])
def test_postgresql_reads_libpq_variables(value):
    env = {
        "ZEBRA_DB_ENGINE": value,
        "PGHOST": "db.example",
        "PGPORT": "6543",
        "PGDATABASE": "zeb",
        "PGUSER": "zu",
        "PGPASSWORD": "secret",
        # Postgres wins over a leftover ORACLE_DSN when chosen explicitly.
        "ORACLE_DSN": "ignored",
    }

    assert database_config(env, SQLITE_PATH) == {
        "ENGINE": "zebra_agent_web.db_backends.postgresql",
        "NAME": "zeb",
        "USER": "zu",
        "PASSWORD": "secret",
        "HOST": "db.example",
        "PORT": "6543",
    }


def test_postgresql_defaults():
    config = database_config({"ZEBRA_DB_ENGINE": "postgresql"}, SQLITE_PATH)

    assert config["NAME"] == "zebra"
    assert config["USER"] == "zebra"
    assert config["HOST"] == "localhost"
    assert config["PORT"] == "5432"


def test_explicit_sqlite_ignores_oracle_dsn():
    assert db_engine({"ZEBRA_DB_ENGINE": "sqlite", "ORACLE_DSN": "dsn"}) == "sqlite"


def test_explicit_oracle():
    assert db_engine({"ZEBRA_DB_ENGINE": "oracle"}) == "oracle"


def test_unknown_engine_fails_loudly():
    with pytest.raises(ImproperlyConfigured, match="mysql"):
        db_engine({"ZEBRA_DB_ENGINE": "mysql"})


@pytest.mark.parametrize("value", ["mysql", "oracle", "postgress"])
def test_unit_settings_refuse_an_unusable_test_engine(monkeypatch, value):
    """A misspelt ZEBRA_TEST_DB_ENGINE must not silently run the suite on SQLite."""
    import zebra_agent_web.test_settings as test_settings

    monkeypatch.setenv("ZEBRA_TEST_DB_ENGINE", value)
    with pytest.raises(ImproperlyConfigured):
        runpy.run_path(test_settings.__file__)


@pytest.mark.django_db
def test_unit_suite_runs_on_the_requested_engine():
    """With ZEBRA_TEST_DB_ENGINE=postgresql the suite really runs on psycopg 3 (#305 O1)."""
    from django.db import connection

    requested = os.environ.get("ZEBRA_TEST_DB_ENGINE", "").strip().lower()
    if requested in ("postgresql", "postgres"):
        from django.db.backends.postgresql.psycopg_any import is_psycopg3

        assert connection.vendor == "postgresql"
        assert is_psycopg3
        assert connection.settings_dict["ENGINE"] == "zebra_agent_web.db_backends.postgresql"
    else:
        assert connection.vendor == "sqlite"


# --- least privilege: migrate as the owner role (#336) ---

_PG_ENV = {
    "ZEBRA_DB_ENGINE": "postgresql",
    "PGUSER": "zebra_app",
    "PGPASSWORD": "app-pw",
    "ZEBRA_PG_MIGRATE_USER": "zebra_owner",
    "ZEBRA_PG_MIGRATE_PASSWORD": "owner-pw",
}


def test_app_processes_connect_as_the_dml_role():
    config = database_config(_PG_ENV, SQLITE_PATH)

    assert (config["USER"], config["PASSWORD"]) == ("zebra_app", "app-pw")


def test_ddl_connects_as_the_migrate_role():
    config = database_config(_PG_ENV, SQLITE_PATH, ddl=True)

    assert (config["USER"], config["PASSWORD"]) == ("zebra_owner", "owner-pw")


def test_ddl_without_migrate_credentials_uses_pguser_as_before():
    env = {k: v for k, v in _PG_ENV.items() if not k.startswith("ZEBRA_PG_MIGRATE")}

    config = database_config(env, SQLITE_PATH, ddl=True)

    assert (config["USER"], config["PASSWORD"]) == ("zebra_app", "app-pw")


def test_migrate_credentials_do_not_affect_oracle():
    env = {**_PG_ENV, "ZEBRA_DB_ENGINE": "oracle", "ORACLE_DSN": "dsn", "ORACLE_USERNAME": "u"}

    assert database_config(env, SQLITE_PATH, ddl=True)["USER"] == "u"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["manage.py", "migrate", "--noinput"], True),
        (["manage.py", "run_daemon"], False),
        (["manage.py", "load_embedding_model"], False),
        (["daphne", "zebra_agent_web.asgi:application"], False),
        (["manage.py"], False),
        ([], False),
    ],
)
def test_is_ddl_command(argv, expected):
    assert is_ddl_command(argv) is expected


def test_settings_use_the_migrate_role_only_for_migrate(monkeypatch):
    """settings.py passes ``ddl`` from sys.argv: migrate as owner, everything else as app."""
    import zebra_agent_web.settings as prod_settings

    # No side effects from re-running settings: no ~/.env load, no logging reconfiguration.
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr("zebra_agent_web.logging_config.configure_logging", lambda **k: None)
    for key, value in _PG_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("sys.argv", ["manage.py", "migrate"])
    assert runpy.run_path(prod_settings.__file__)["DATABASES"]["default"]["USER"] == "zebra_owner"
    monkeypatch.setattr("sys.argv", ["manage.py", "run_daemon"])
    assert runpy.run_path(prod_settings.__file__)["DATABASES"]["default"]["USER"] == "zebra_app"


def test_existing_db_mode_needs_postgresql(monkeypatch):
    import zebra_agent_web.test_settings as test_settings

    monkeypatch.setenv("ZEBRA_TEST_DB_EXISTING", "1")
    monkeypatch.setenv("ZEBRA_TEST_DB_ENGINE", "sqlite")
    with pytest.raises(ImproperlyConfigured, match="ZEBRA_TEST_DB_EXISTING"):
        runpy.run_path(test_settings.__file__)

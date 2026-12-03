"""#336: web and daemon connect to PostgreSQL as a DML-only role.

Runs only in the restricted-role mode of CI's ``unit-postgres`` job
(``ZEBRA_TEST_DB_ENGINE=postgresql`` + ``ZEBRA_TEST_DB_EXISTING=1``): the schema is migrated
as ``zebra_owner`` and the suite connects as ``zebra_app``, set up by
``deploy/mac-container/pg/roles.sql``. Every DDL attempt must be refused; DML must work.
"""

from __future__ import annotations

import os

import pytest
from django.db import connection, transaction

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif(
        not (
            os.environ.get("ZEBRA_TEST_DB_ENGINE", "").lower() in ("postgresql", "postgres")
            and os.environ.get("ZEBRA_TEST_DB_EXISTING") == "1"
        ),
        reason="needs PostgreSQL as the DML-only role (CI unit-postgres)",
    ),
]

REFUSED_DDL = [
    "CREATE TABLE zebra_ddl_probe (id int)",
    "CREATE TEMP TABLE zebra_ddl_probe (id int)",
    "ALTER TABLE zebra_process_instances ADD COLUMN zebra_ddl_probe int",
    "DROP TABLE zebra_process_instances",
    "TRUNCATE zebra_process_instances",
    "CREATE INDEX zebra_ddl_probe ON zebra_process_instances (id)",
    "CREATE SCHEMA zebra_ddl_probe",
    "CREATE EXTENSION IF NOT EXISTS pg_trgm",
    "CREATE FUNCTION zebra_ddl_probe() RETURNS int LANGUAGE sql AS 'SELECT 1'",
    "COPY (SELECT 1) TO PROGRAM 'true'",
    "SELECT pg_read_file('/etc/passwd')",
]


def _refused(sql: str) -> str:
    """Run ``sql`` in a savepoint; return the error message (fails the test if it succeeds)."""
    from django.db.utils import DatabaseError

    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql)
    except DatabaseError as e:
        return str(e)
    pytest.fail(f"the app role was allowed to run: {sql}")


@pytest.mark.parametrize("sql", REFUSED_DDL)
def test_ddl_from_the_app_role_is_refused(sql):
    message = _refused(sql).lower()

    assert "permission denied" in message or "must be owner" in message, message


def test_app_role_is_not_privileged():
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT rolsuper, rolcreatedb, rolcreaterole, rolbypassrls,
                   pg_has_role(current_user, 'pg_execute_server_program', 'MEMBER'),
                   pg_has_role(current_user, 'pg_read_server_files', 'MEMBER'),
                   pg_has_role(current_user, 'pg_write_server_files', 'MEMBER'),
                   has_database_privilege(current_database(), 'CREATE'),
                   has_database_privilege(current_database(), 'TEMP'),
                   has_schema_privilege('public', 'CREATE')
              FROM pg_roles WHERE rolname = current_user
            """
        )
        flags = cursor.fetchone()

    assert flags == (False,) * 10


def test_app_role_does_not_own_the_schema():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_tables"
            " WHERE schemaname = 'public' AND tableowner = current_user"
        )
        owned = cursor.fetchone()[0]
        cursor.execute(
            "SELECT tableowner FROM pg_tables WHERE tablename = 'zebra_process_instances'"
        )
        owner = cursor.fetchone()[0]

    assert owned == 0
    assert owner != connection.settings_dict["USER"]


def test_dml_works_through_the_orm():
    from django.contrib.auth import get_user_model

    User = get_user_model()
    user = User.objects.create_user(username="least-privilege-probe")
    user.first_name = "changed"
    user.save()

    assert User.objects.get(pk=user.pk).first_name == "changed"
    user.delete()
    assert not User.objects.filter(username="least-privilege-probe").exists()

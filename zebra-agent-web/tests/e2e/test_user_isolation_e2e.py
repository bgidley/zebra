"""E2E: two users on one Zebra, on the real database (#242, REQ-USR-002).

The tests of ``tests/unit/test_user_isolation.py`` again, on CI's per-pipeline Oracle schema,
where "" is NULL, text is a CLOB and memory search is raw SQL.
"""

import gc
import importlib.util
from pathlib import Path

import pytest

_path = Path(__file__).parents[1] / "unit" / "test_user_isolation.py"
_spec = importlib.util.spec_from_file_location("_user_isolation", _path)
_unit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_unit)

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]

people, app = _unit.people, _unit.app
for _name in dir(_unit):
    if _name.startswith("test_"):
        globals()[_name] = getattr(_unit, _name)


@pytest.fixture
def client(client):
    """Each sync request to an async view opens its own Oracle sessions; free them (#169)."""
    request = client.request

    def request_then_free(**environ):
        response = request(**environ)
        gc.collect()
        return response

    client.request = request_then_free
    return client

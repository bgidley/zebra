"""The Commons owner and sphere for workflow provenance (#229)."""

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from zebra_agent.library import WorkflowLibrary
from zebra_agent_web.api.commons_owner import resolve_commons_owner

User = get_user_model()


@pytest.mark.django_db(transaction=True)
async def test_no_user_means_no_owner_yet():
    assert await resolve_commons_owner() == (None, "local", None)


@pytest.mark.django_db(transaction=True)
async def test_owner_defaults_to_the_first_user():
    owner = await sync_to_async(User.objects.create_user)(username="c229_owner", password="x")
    await sync_to_async(User.objects.create_user)(username="c229_smoke", password="x")
    assert await resolve_commons_owner() == (owner.id, "local", None)


@pytest.mark.django_db(transaction=True)
async def test_library_picks_the_owner_up_after_setup(tmp_path):
    library = WorkflowLibrary(tmp_path, owner_resolver=resolve_commons_owner)
    assert await library.refresh_owner() is None

    owner = await sync_to_async(User.objects.create_user)(username="c229_late", password="x")
    assert await library.refresh_owner() == owner.id
    assert library.sphere == "local"


# --- ZEBRA_COMMONS_OWNER_USERNAME (#339) ---


@pytest.fixture
def owner_setting(settings):
    def set_to(username: str) -> None:
        settings.ZEBRA_AGENT_SETTINGS = {
            **settings.ZEBRA_AGENT_SETTINGS,
            "COMMONS_OWNER_USERNAME": username,
        }

    return set_to


@pytest.mark.django_db(transaction=True)
async def test_configured_owner_beats_the_first_user(owner_setting):
    from zebra_agent_web.api.commons_identity import get_owner_id
    from zebra_agent_web.api.models import SystemStateModel

    await sync_to_async(User.objects.create_user)(username="first_signin", password="x")
    work = await sync_to_async(User.objects.create_user)(username="the_owner", password="x")
    owner_setting("the_owner")

    assert await get_owner_id() == work.id
    assert await resolve_commons_owner() == (work.id, "local", None)
    assert (await SystemStateModel.objects.aget(pk=1)).commons_owner_user_id == work.id


@pytest.mark.django_db(transaction=True)
async def test_configured_owner_missing_fails_loudly_without_falling_back(
    owner_setting, monkeypatch
):
    from zebra_agent_web.api import commons_identity

    errors: list[str] = []
    monkeypatch.setattr(
        commons_identity.logger, "error", lambda msg, *args: errors.append(msg % args)
    )
    from zebra_agent_web.api.commons_identity import get_owner_id
    from zebra_agent_web.api.models import SystemStateModel

    await sync_to_async(User.objects.create_user)(username="first_signin", password="x")
    owner_setting("nobody_home")

    assert await get_owner_id() is None
    assert await resolve_commons_owner() == (None, "local", None)
    assert any("'nobody_home' names no user" in e for e in errors)
    assert (await SystemStateModel.objects.aget(pk=1)).commons_owner_user_id is None


@pytest.mark.django_db(transaction=True)
async def test_unset_owner_setting_keeps_first_user_behaviour(owner_setting):
    from zebra_agent_web.api.commons_identity import get_owner_id

    first = await sync_to_async(User.objects.create_user)(username="first_signin", password="x")
    await sync_to_async(User.objects.create_user)(username="second", password="x")
    owner_setting("")

    assert await get_owner_id() == first.id

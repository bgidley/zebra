"""Custom middleware for Zebra Agent Web.

Provides:
- SetupRedirectMiddleware: if no users exist redirect to setup page.
- CurrentUserMiddleware: sets _current_user_id contextvars so storage
  layers can scope queries to the authenticated user without needing an
  explicit parameter through every call stack.
- NoStoreHtmlMiddleware: marks dynamic HTML responses uncacheable so the
  browser never shows a stale copy of a live page (#272).
"""

import asyncio
import inspect
from contextvars import ContextVar

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import HttpResponseRedirect
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.decorators import sync_and_async_middleware

# Module-level ContextVar: populated by CurrentUserMiddleware on each request.
# Storage layers read this to scope queries. Daemon code paths leave it unset
# (returns None) and perform unfiltered (system-wide) queries.
_current_user_id_var: ContextVar[int | None] = ContextVar("current_user_id", default=None)


def get_current_user_id() -> int | None:
    """Return the authenticated user's PK for the current request, or None."""
    return _current_user_id_var.get()


def set_current_user_id(user_id: int | None) -> None:
    """Scope the stores to a user for the rest of this task (WebSocket consumers)."""
    _current_user_id_var.set(user_id)


User = get_user_model()

_SETUP_URL = "/auth/setup/"
_LOGIN_URL = "/auth/login/"
_AUTH_PREFIX = "/auth/"
_STATIC_PREFIX = "/static/"
# The anonymous onboarding wizard (#276) works whatever this Zebra's own setup state
_ONBOARDING_PREFIX = "/onboarding/"

# URLs that are always allowed even when no users exist
_ALWAYS_ALLOWED = {
    _SETUP_URL,
    "/auth/begin-register/",
    "/auth/complete-register/",
    "/auth/begin-authenticate/",
    "/auth/complete-authenticate/",
    "/api/health/",
    "/api/metrics/",
    "/api/version/",
}


def _is_exempt(path: str) -> bool:
    """Return True if the path is exempt from the setup redirect."""
    if path.startswith(_STATIC_PREFIX):
        return True
    if path.startswith(_AUTH_PREFIX):
        return True
    if path.startswith(_ONBOARDING_PREFIX):
        return True
    if path in _ALWAYS_ALLOWED:
        return True
    return False


@sync_and_async_middleware
def SetupRedirectMiddleware(get_response):
    """Redirect to setup page when no users exist.

    If the user database is empty, every request is redirected to
    ``/auth/setup/`` so the first user can create an account and
    register a passkey. Once at least one user exists, this
    middleware is a no-op.
    """
    if asyncio.iscoroutinefunction(get_response):

        async def middleware(request):
            if _is_exempt(request.path_info):
                return await get_response(request)

            # Fast check: skip DB if we already know users exist in this process
            if getattr(settings, "_USERS_EXIST_CACHE", False):
                return await get_response(request)

            if not await User.objects.aexists():
                return HttpResponseRedirect(_SETUP_URL)

            # Cache the fact that users exist to avoid DB checks on every request
            settings._USERS_EXIST_CACHE = True
            return await get_response(request)
    else:

        def middleware(request):
            if _is_exempt(request.path_info):
                return get_response(request)

            if getattr(settings, "_USERS_EXIST_CACHE", False):
                return get_response(request)

            if not User.objects.exists():
                return HttpResponseRedirect(_SETUP_URL)

            settings._USERS_EXIST_CACHE = True
            return get_response(request)

    return middleware


@sync_and_async_middleware
def CurrentUserMiddleware(get_response):
    """Populate _current_user_id_var from request.user for the duration of each request.

    Must be placed after AuthenticationMiddleware in settings.MIDDLEWARE so that
    request.user is already resolved.
    """
    if asyncio.iscoroutinefunction(get_response):

        async def middleware(request):
            # Use request.auser() in async path to avoid synchronous session access
            # (accessing request.user directly triggers a sync session load which
            # raises SynchronousOnlyOperation in Django's async ASGI handler).
            user = await request.auser()
            # Replace the lazy request.user with the resolved user so templates
            # (via the auth context processor) never trigger that sync load
            # inside the event loop.
            request.user = user
            uid = user.id if user.is_authenticated else None
            token = _current_user_id_var.set(uid)
            try:
                return await get_response(request)
            finally:
                _current_user_id_var.reset(token)
    else:

        def middleware(request):
            uid = request.user.id if request.user.is_authenticated else None
            token = _current_user_id_var.set(uid)
            try:
                return get_response(request)
            finally:
                _current_user_id_var.reset(token)

    return middleware


def _mark_uncacheable(response):
    """Make a dynamic HTML response uncacheable and vary it on ``HX-Request``.

    Pages like ``/activity/`` serve the full page and its HTMX partial from the
    same URL. Without these headers the browser may reuse an old copy (or the
    partial) on back/forward or tab restore, and ``no-store`` also keeps such
    pages out of the back/forward cache. Responses that set their own
    ``Cache-Control`` are left alone.
    """
    if response.get("Content-Type", "").startswith("text/html"):
        patch_vary_headers(response, ["HX-Request"])
        if not response.has_header("Cache-Control"):
            patch_cache_control(response, no_store=True, private=True)
    return response


@sync_and_async_middleware
def NoStoreHtmlMiddleware(get_response):
    """Send ``Cache-Control: no-store`` + ``Vary: HX-Request`` on HTML responses (#272).

    Static files never reach this middleware: WhiteNoise answers them earlier.
    """
    if inspect.iscoroutinefunction(get_response):

        async def middleware(request):
            return _mark_uncacheable(await get_response(request))
    else:

        def middleware(request):
            return _mark_uncacheable(get_response(request))

    return middleware

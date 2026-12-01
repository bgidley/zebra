"""Which HTTP CONNECT proxy a relay connection goes through (#338, WZ4).

:func:`relay_proxy` reads ``ZEBRA_SYNC_PROXY``, ``HTTPS_PROXY`` and ``NO_PROXY``. With a proxy,
``NostrSdkTransport`` (``nostr.py``) tunnels through it; with none it keeps nostr-sdk's own
transport. No nostr-sdk import here.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from urllib.parse import urlsplit
from urllib.request import proxy_bypass_environment

SYNC_PROXY_ENV = "ZEBRA_SYNC_PROXY"
DIRECT = frozenset({"off", "none", "direct"})


def _env(env: Mapping[str, str], *names: str) -> str:
    for name in names:
        value = (env.get(name) or "").strip()
        if value:
            return value
    return ""


def relay_proxy(relay_url: str, env: Mapping[str, str] | None = None) -> str | None:
    """The CONNECT proxy URL for *relay_url*, or None for a direct connection.

    ``ZEBRA_SYNC_PROXY`` wins (``off`` / ``none`` / ``direct`` forces a direct connection), else
    ``HTTPS_PROXY`` / ``https_proxy``. A relay host matching ``NO_PROXY`` / ``no_proxy`` is always
    direct. A proxy URL without a scheme is taken as ``http://``.

    Args:
        relay_url: The relay's ``ws://`` / ``wss://`` URL.
        env: The environment to read (default ``os.environ``).

    Raises:
        ValueError: The proxy is not an ``http://`` / ``https://`` URL with a host.
    """
    env = os.environ if env is None else env
    proxy = _env(env, SYNC_PROXY_ENV)
    if proxy.lower() in DIRECT:
        return None
    proxy = proxy or _env(env, "HTTPS_PROXY", "https_proxy")
    if not proxy:
        return None
    no_proxy = _env(env, "NO_PROXY", "no_proxy")
    host = urlsplit(relay_url).hostname or ""
    if no_proxy and host and proxy_bypass_environment(host, {"no": no_proxy}):
        return None
    if "://" not in proxy:
        proxy = f"http://{proxy}"
    parts = urlsplit(proxy)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"relay proxy must be an http(s):// CONNECT proxy URL, got {proxy!r}")
    return proxy


def redact(proxy: str) -> str:
    """*proxy* without its ``user:pass@`` part, for logs and errors."""
    parts = urlsplit(proxy)
    if parts.username is None and parts.password is None:
        return proxy
    host = parts.hostname or ""
    netloc = f"{host}:{parts.port}" if parts.port else host
    return parts._replace(netloc=netloc).geturl()

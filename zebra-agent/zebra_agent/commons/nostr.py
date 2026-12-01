"""The ``nostr-sdk`` boundary: one relay connection and NIP-44 (#246, S3b-2).

The only module that imports ``nostr-sdk`` (Python bindings for rust-nostr, **alpha**), so it
can be swapped for a raw WebSocket in one place. Events stay our own ``Event`` (signed with
btclib in ``events.py``); nostr-sdk only carries their JSON.

Two quirks of nostr-sdk 0.45 shape this module:

- Its NIP-42 authenticator calls back into Python from a Rust thread and needs
  ``uniffi_set_event_loop``; every call here sets it to the running loop first.
- A client left open at interpreter exit can crash the process, so ``close()`` always shuts it
  down.
- It speaks only SOCKS5 and trusts only its compiled-in roots (spike, #338). When a CONNECT proxy
  applies (``relay_proxy.py``) the client gets :class:`ProxiedWebSocketTransport` instead: the
  socket is opened by ``websockets`` (HTTP CONNECT, Python ``ssl``, so ``SSL_CERT_FILE`` is
  trusted) and nostr-sdk still does the protocol. With no proxy its own transport is used.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from datetime import timedelta
from typing import Any

import nostr_sdk as _n

from zebra_agent.commons.relay import RelayTransport, RelayUnavailable, SendResult
from zebra_agent.commons.relay_proxy import redact, relay_proxy

logger = logging.getLogger(__name__)

NIP44_MAX_PLAINTEXT = 65535


def _keys(secret_hex: str) -> _n.Keys:
    return _n.Keys.parse(secret_hex)


def nip44_encrypt(secret_hex: str, recipient_pubkey: str, plaintext: str) -> str:
    """NIP-44 v2 ciphertext of *plaintext* from *secret_hex* to *recipient_pubkey*.

    Raises:
        ValueError: The plaintext is empty or over the NIP-44 limit (65535 bytes).
    """
    size = len(plaintext.encode("utf-8"))
    if not 1 <= size <= NIP44_MAX_PLAINTEXT:
        raise ValueError(f"NIP-44 plaintext must be 1..{NIP44_MAX_PLAINTEXT} bytes, got {size}")
    return _n.nip44_encrypt(
        _keys(secret_hex).secret_key(),
        _n.PublicKey.parse(recipient_pubkey),
        plaintext,
        _n.Nip44Version.V2,
    )


def nip44_decrypt(secret_hex: str, sender_pubkey: str, ciphertext: str) -> str:
    """Decrypt NIP-44 *ciphertext* sent by *sender_pubkey* to the holder of *secret_hex*.

    Raises:
        ValueError: The ciphertext is malformed or was not encrypted to this key.
    """
    try:
        return _n.nip44_decrypt(
            _keys(secret_hex).secret_key(), _n.PublicKey.parse(sender_pubkey), ciphertext
        )
    except Exception as exc:  # noqa: BLE001 - nostr-sdk raises its own error types
        raise ValueError(f"NIP-44 decryption failed: {exc}") from exc


def _bind_loop() -> None:
    _n.uniffi_set_event_loop(asyncio.get_running_loop())


class _Adapter(_n.WebSocketAdapter):
    """One open ``websockets`` connection, as nostr-sdk's ``WebSocketAdapter``."""

    def __init__(self, ws):
        self._ws = ws

    async def send(self, msg: _n.WebSocketMessage) -> None:
        if msg.is_TEXT():
            await self._ws.send(msg.text)
        elif msg.is_BINARY():
            await self._ws.send(msg.bytes)
        elif msg.is_CLOSE():
            await self._ws.close()
        # PING / PONG: support_ping() is False, and websockets keeps the connection alive itself.

    async def recv(self) -> _n.WebSocketMessage | None:
        from websockets.exceptions import ConnectionClosed

        try:
            data = await self._ws.recv()
        except ConnectionClosed:
            return None
        if isinstance(data, str):
            return _n.WebSocketMessage.TEXT(data)
        return _n.WebSocketMessage.BINARY(data)

    async def close_connection(self) -> None:
        await self._ws.close()


class ProxiedWebSocketTransport(_n.CustomWebSocketTransport):
    """nostr-sdk WebSocket transport that tunnels through *proxy* with HTTP CONNECT."""

    def __init__(self, proxy: str, *, timeout: float = 10.0):
        self.proxy = proxy
        self.timeout = timeout
        self._open: list[Any] = []

    def __repr__(self) -> str:
        return f"ProxiedWebSocketTransport({redact(self.proxy)!r})"

    def support_ping(self) -> bool:
        return False

    async def connect(self, url: str, proxy: _n.SocketAddr | None) -> _n.WebSocketAdapterWrapper:
        from websockets.asyncio.client import connect

        # max_size=None: nostr-sdk enforces its own relay message limits.
        ws = await connect(url, proxy=self.proxy, open_timeout=self.timeout, max_size=None)
        logger.debug("Relay %s connected through proxy %s", url, redact(self.proxy))
        self._open = [w for w in self._open if w.state.name != "CLOSED"] + [ws]
        return _n.WebSocketAdapterWrapper(_Adapter(ws))

    async def close_all(self) -> None:
        """Close the sockets first, so nostr-sdk's pending ``recv`` returns before shutdown
        (a future dropped after the event loop closed logs an unraisable error)."""
        sockets, self._open = self._open, []
        for ws in sockets:
            try:
                await ws.close()
            except Exception as e:  # noqa: BLE001 - closing a dead socket
                logger.debug("proxied relay socket close failed: %s", e)
        if sockets:
            await asyncio.sleep(0.1)  # let nostr-sdk see the end of the stream


_FROM_ENV: Any = object()


class NostrSdkTransport(RelayTransport):
    """One relay over nostr-sdk, authenticating (NIP-42) with *auth_secret* when asked.

    strfry asks for AUTH when a NIP-70 protected event arrives; the client answers with the
    device key and resends.

    *proxy* is an HTTP CONNECT proxy URL; by default it comes from the environment
    (``relay_proxy``: ``ZEBRA_SYNC_PROXY``, else ``HTTPS_PROXY``, honouring ``NO_PROXY``).
    ``None`` connects directly.
    """

    def __init__(
        self,
        url: str,
        auth_secret: str | None = None,
        *,
        timeout: float = 10.0,
        proxy: str | None = _FROM_ENV,
    ):
        self.url = url
        self.timeout = timeout
        self.proxy = relay_proxy(url) if proxy is _FROM_ENV else proxy
        self._auth_secret = auth_secret
        self._client: _n.Client | None = None
        self._ws_transport: ProxiedWebSocketTransport | None = None
        self._relay_url = _n.RelayUrl.parse(url)

    def __repr__(self) -> str:
        via = f", proxy={redact(self.proxy)!r}" if self.proxy else ""
        return f"NostrSdkTransport({self.url!r}{via})"

    def _builder(self) -> _n.ClientBuilder:
        builder = _n.ClientBuilder().connect_timeout(timedelta(seconds=self.timeout))
        if self.proxy:
            self._ws_transport = ProxiedWebSocketTransport(self.proxy, timeout=self.timeout)
            builder = builder.websocket_transport(self._ws_transport)
        if self._auth_secret:
            builder = builder.authenticator(_n.SignerAuthenticator(_keys(self._auth_secret)))
        return builder

    async def _connected(self) -> _n.Client:
        """A connected client. After an outage the old one is dropped and a fresh one built,
        rather than waiting for nostr-sdk's reconnect back-off."""
        _bind_loop()
        if self._client is not None and not await self._is_connected(self._client):
            await self._reset()
        if self._client is None:
            self._client = self._builder().build()
            await self._client.add_relay(self._relay_url)
        output = await self._client.try_connect(timedelta(seconds=self.timeout))
        if output.failed or not await self._is_connected(self._client):
            reason = next(iter(output.failed.values()), "not connected")
            await self._reset()
            raise RelayUnavailable(f"{self.url}: {reason}")
        return self._client

    async def _is_connected(self, client: _n.Client) -> bool:
        relay = await client.relay(self._relay_url)
        if relay is None:
            return False
        status = relay.status()
        if inspect.isawaitable(status):
            status = await status
        return status == _n.RelayStatus.CONNECTED

    async def _reset(self) -> None:
        client, self._client = self._client, None
        ws_transport, self._ws_transport = self._ws_transport, None
        if ws_transport is not None:
            await ws_transport.close_all()
        if client is not None:
            try:
                await client.shutdown()
            except Exception as e:  # noqa: BLE001 - a dead client is dropped either way
                logger.debug("nostr-sdk shutdown failed: %s", e)

    async def send(self, event: dict[str, Any]) -> SendResult:
        client = await self._connected()
        sdk_event = _n.Event.from_json(json.dumps(event, ensure_ascii=False))
        out = await client.send_event(
            sdk_event,
            ok_timeout=timedelta(seconds=self.timeout),
            authentication_timeout=timedelta(seconds=self.timeout),
        )
        if out.success:
            return SendResult(True, "")
        message = str(next(iter(out.failed.values()), "no answer"))
        if not SendResult.is_relay_answer(message):
            await self._reset()
            raise RelayUnavailable(f"{self.url}: {message}")
        return SendResult(False, message)

    async def query(self, filters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        client = await self._connected()
        sdk_filters = [_n.Filter.from_json(json.dumps(f)) for f in filters]
        events = await client.fetch_events(
            _n.ReqTarget.single(self._relay_url, sdk_filters),
            timeout=timedelta(seconds=self.timeout),
        )
        return [json.loads(e.as_json()) for e in events]

    async def close(self) -> None:
        if self._client is None:
            return
        _bind_loop()
        await self._reset()

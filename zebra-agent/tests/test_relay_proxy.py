"""Relay connections through an HTTP CONNECT proxy (#338, WZ4).

Proxy resolution from the environment, and ``NostrSdkTransport`` end to end against an
in-process mini relay (``websockets``) behind an in-process CONNECT proxy, over ``wss`` with a
throwaway CA that only ``SSL_CERT_FILE`` knows about. No containers: runs in CI.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import json
import ssl

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from zebra_agent.commons import keys
from zebra_agent.commons.events import sign_event
from zebra_agent.commons.relay import RelayUnavailable
from zebra_agent.commons.relay_proxy import redact, relay_proxy

RELAY = "wss://relay.example.org/relay/sync"


# --- proxy resolution --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, None),
        ({"HTTPS_PROXY": "http://egress:3128"}, "http://egress:3128"),
        ({"https_proxy": "http://egress:3128"}, "http://egress:3128"),
        ({"HTTPS_PROXY": "egress:3128"}, "http://egress:3128"),
        (
            {"ZEBRA_SYNC_PROXY": "http://other:8080", "HTTPS_PROXY": "http://egress:3128"},
            "http://other:8080",
        ),
        ({"ZEBRA_SYNC_PROXY": "off", "HTTPS_PROXY": "http://egress:3128"}, None),
        ({"ZEBRA_SYNC_PROXY": "DIRECT", "HTTPS_PROXY": "http://egress:3128"}, None),
        ({"ZEBRA_SYNC_PROXY": " ", "HTTPS_PROXY": "http://egress:3128"}, "http://egress:3128"),
        ({"HTTPS_PROXY": "http://egress:3128", "NO_PROXY": "example.org"}, None),
        ({"HTTPS_PROXY": "http://egress:3128", "no_proxy": ".example.org"}, None),
        ({"HTTPS_PROXY": "http://egress:3128", "NO_PROXY": "*"}, None),
        ({"ZEBRA_SYNC_PROXY": "http://egress:3128", "NO_PROXY": "relay.example.org"}, None),
        (
            {"HTTPS_PROXY": "http://egress:3128", "NO_PROXY": "zebra-pg,localhost"},
            "http://egress:3128",
        ),
        ({"HTTP_PROXY": "http://plain:3128"}, None),  # wss relays use HTTPS_PROXY only
    ],
)
def test_relay_proxy_from_env(env, expected):
    assert relay_proxy(RELAY, env) == expected


@pytest.mark.parametrize("bad", ["socks5://tor:9050", "http://", "ftp://x:21"])
def test_relay_proxy_refuses_non_connect_proxies(bad):
    with pytest.raises(ValueError, match="CONNECT proxy"):
        relay_proxy(RELAY, {"ZEBRA_SYNC_PROXY": bad})


def test_redact_drops_credentials():
    assert redact("http://u:secret@egress:3128") == "http://egress:3128"
    assert redact("http://egress:3128") == "http://egress:3128"


def test_transport_reads_proxy_from_env(monkeypatch):
    from zebra_agent.commons.nostr import NostrSdkTransport

    for name in ("ZEBRA_SYNC_PROXY", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    assert NostrSdkTransport(RELAY).proxy is None  # O2: nothing set, nothing changes
    monkeypatch.setenv("HTTPS_PROXY", "http://u:pw@egress:3128")
    t = NostrSdkTransport(RELAY)
    assert t.proxy == "http://u:pw@egress:3128"
    assert "pw" not in repr(t)
    assert NostrSdkTransport(RELAY, proxy=None).proxy is None


# --- end to end: mini relay, CONNECT proxy, test CA --------------------------------------------


def _write_ca(tmp_path):
    """A throwaway CA and a ``localhost`` server cert it issued."""
    now = datetime.datetime.now(datetime.UTC)
    day = datetime.timedelta(days=1)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "zebra test CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(1)
        .not_valid_before(now - day)
        .not_valid_after(now + day)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False), True
        )
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(2)
        .not_valid_before(now - day)
        .not_valid_after(now + day)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False
        )
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    (tmp_path / "ca.pem").write_bytes(ca.public_bytes(pem))
    (tmp_path / "srv.pem").write_bytes(cert.public_bytes(pem))
    (tmp_path / "srv.key").write_bytes(
        key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return tmp_path / "ca.pem"


class MiniRelay:
    """Stores EVENTs and answers REQs (no filtering): enough for a round trip."""

    def __init__(self):
        self.events: list[dict] = []

    async def handler(self, ws):
        async for raw in ws:
            msg = json.loads(raw)
            if msg[0] == "EVENT":
                self.events.append(msg[1])
                await ws.send(json.dumps(["OK", msg[1]["id"], True, ""]))
            elif msg[0] == "REQ":
                for ev in self.events:
                    await ws.send(json.dumps(["EVENT", msg[1], ev]))
                await ws.send(json.dumps(["EOSE", msg[1]]))


class ConnectProxy:
    """A minimal HTTP CONNECT proxy that records the targets it tunnels to.

    With *auth* (``user:pass``) it answers 407 unless ``Proxy-Authorization`` carries it.
    """

    def __init__(self, auth: str | None = None):
        self.connects: list[str] = []
        self.refused = 0
        self.auth = auth

    async def handle(self, reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        if method != "CONNECT":
            writer.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            writer.close()
            return
        if self.auth is not None:
            want = "basic " + base64.b64encode(self.auth.encode()).decode()
            given = [ln.split(":", 1)[1].strip() for ln in lines if ":" in ln
                     if ln.lower().startswith("proxy-authorization:")]  # fmt: skip
            if [g.lower() for g in given] != [want.lower()]:
                self.refused += 1
                writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                await writer.drain()
                writer.close()
                return
        self.connects.append(target)
        host, port = target.rsplit(":", 1)
        up_r, up_w = await asyncio.open_connection(host, int(port))
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()

        async def pipe(src, dst):
            try:
                while data := await src.read(65536):
                    dst.write(data)
                    await dst.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                dst.close()

        await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))


@pytest.fixture
async def stack(tmp_path, monkeypatch):
    from websockets.asyncio.server import serve

    ca = _write_ca(tmp_path)
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server_ctx.load_cert_chain(tmp_path / "srv.pem", tmp_path / "srv.key")
    relay, proxy, authed = MiniRelay(), ConnectProxy(), ConnectProxy(auth="zebra:s3cret")
    tls = await serve(relay.handler, "127.0.0.1", 0, ssl=server_ctx)
    plain = await serve(relay.handler, "127.0.0.1", 0)
    proxy_server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    authed_server = await asyncio.start_server(authed.handle, "127.0.0.1", 0)
    for name in ("ZEBRA_SYNC_PROXY", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    s = type("Stack", (), {})()
    s.relay, s.proxy, s.ca = relay, proxy, ca
    s.wss = f"wss://localhost:{tls.sockets[0].getsockname()[1]}/sync"
    s.ws = f"ws://127.0.0.1:{plain.sockets[0].getsockname()[1]}/sync"
    s.proxy_url = f"http://127.0.0.1:{proxy_server.sockets[0].getsockname()[1]}"
    s.authed, s.authed_port = authed, authed_server.sockets[0].getsockname()[1]
    try:
        yield s
    finally:
        for server in (tls, plain, proxy_server, authed_server):
            server.close()


async def _round_trip(transport) -> list[dict]:
    secret = keys.generate_secret_key()
    event = sign_event(secret, 1, [], "hello through the proxy")
    try:
        assert (await transport.send(event.to_dict())).ok
        return await transport.query([{"kinds": [1]}])
    finally:
        await transport.close()


async def test_wss_through_connect_proxy_trusts_ssl_cert_file(stack, monkeypatch):
    """O1/O4: CONNECT tunnel, and TLS trusts the CA that only SSL_CERT_FILE names."""
    from zebra_agent.commons.nostr import NostrSdkTransport

    monkeypatch.setenv("SSL_CERT_FILE", str(stack.ca))
    monkeypatch.setenv("HTTPS_PROXY", stack.proxy_url)
    transport = NostrSdkTransport(stack.wss, timeout=5)
    [got] = await _round_trip(transport)
    assert got["content"] == "hello through the proxy"
    port = stack.wss.split(":")[2].split("/")[0]
    assert stack.proxy.connects and set(stack.proxy.connects) == {f"localhost:{port}"}


async def test_wss_through_proxy_rejects_an_unknown_ca(stack, monkeypatch, tmp_path):
    from zebra_agent.commons.nostr import NostrSdkTransport

    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("SSL_CERT_FILE", str(_write_ca(other)))  # a CA that did not issue it
    transport = NostrSdkTransport(stack.wss, timeout=3, proxy=stack.proxy_url)
    try:
        with pytest.raises(RelayUnavailable):
            await transport.query([{"kinds": [1]}])
    finally:
        await transport.close()


async def test_no_proxy_connects_directly(stack):
    """O2: no proxy configured, nostr-sdk's own transport, nothing through the proxy."""
    from zebra_agent.commons.nostr import NostrSdkTransport

    transport = NostrSdkTransport(stack.ws, timeout=5)
    assert transport.proxy is None
    await transport.query([{"kinds": [1]}])
    assert transport._ws_transport is None  # nostr-sdk's own transport
    [got] = await _round_trip(transport)
    assert got["content"] == "hello through the proxy"
    assert stack.proxy.connects == []


async def test_no_proxy_bypass_skips_the_proxy(stack, monkeypatch):
    from zebra_agent.commons.nostr import NostrSdkTransport

    monkeypatch.setenv("HTTPS_PROXY", stack.proxy_url)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    transport = NostrSdkTransport(stack.ws, timeout=5)
    assert transport.proxy is None
    assert len(await _round_trip(transport)) == 1
    assert stack.proxy.connects == []


async def test_proxy_credentials_from_the_url(stack, monkeypatch):
    from zebra_agent.commons.nostr import NostrSdkTransport

    monkeypatch.setenv("SSL_CERT_FILE", str(stack.ca))
    proxy = f"http://zebra:s3cret@127.0.0.1:{stack.authed_port}"
    transport = NostrSdkTransport(stack.wss, timeout=5, proxy=proxy)
    assert len(await _round_trip(transport)) == 1
    assert stack.authed.connects and stack.authed.refused == 0


async def test_refused_connect_fails_and_never_falls_back_to_direct(stack, monkeypatch):
    """A 407 from the proxy is an outage (RelayUnavailable), not a direct connection."""
    from zebra_agent.commons.nostr import NostrSdkTransport

    monkeypatch.setenv("SSL_CERT_FILE", str(stack.ca))
    proxy = f"http://zebra:wrong@127.0.0.1:{stack.authed_port}"
    transport = NostrSdkTransport(stack.wss, timeout=3, proxy=proxy)
    try:
        with pytest.raises(RelayUnavailable, match="407") as err:
            await transport.send(sign_event(keys.generate_secret_key(), 1, [], "x").to_dict())
    finally:
        await transport.close()
    assert "wrong" not in str(err.value)
    assert stack.authed.refused >= 1 and stack.authed.connects == []
    assert stack.relay.events == []  # nothing reached the relay any other way

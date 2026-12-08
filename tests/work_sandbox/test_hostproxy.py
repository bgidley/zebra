"""hostproxy (#350): the host-side allowlisting forward proxy, over real loopback sockets."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

DIR = Path(__file__).parents[2] / "deploy" / "mac-container" / "hostproxy"
PATH = DIR / "hostproxy.py"
spec = importlib.util.spec_from_file_location("hostproxy", PATH)
hostproxy = importlib.util.module_from_spec(spec)
sys.modules["hostproxy"] = hostproxy
spec.loader.exec_module(hostproxy)


@pytest.fixture
async def echo():
    """A fake upstream origin that answers every connection with b'hello <what it read>'."""

    async def handle(r, w):
        data = await r.read(100)
        w.write(b"hello " + data)
        await w.drain()
        w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()


async def start(allowlist, **kw):
    server = await hostproxy.serve("127.0.0.1", 0, allowlist, **kw)
    return server, server.sockets[0].getsockname()[1]


async def talk(port: int, request: bytes, then: bytes | None = None) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(request)
    await w.drain()
    out = b""
    if then is not None:
        out += await r.readuntil(b"\r\n\r\n")
        w.write(then)
        await w.drain()
    out += await asyncio.wait_for(r.read(), timeout=5)
    w.close()
    return out


def allow(*domains: str) -> hostproxy.Allowlist:
    return hostproxy.Allowlist(extra=" ".join(domains), env={})


async def test_connect_to_allowed_host_tunnels(echo):
    server, port = await start(allow("localhost"), allow_private=True)
    async with server:
        out = await talk(port, f"CONNECT localhost:{echo} HTTP/1.1\r\n\r\n".encode(), b"ping")
    assert out.startswith(b"HTTP/1.1 200")
    assert out.endswith(b"hello ping")


async def test_connect_to_unlisted_host_is_403(echo):
    server, port = await start(allow("example.com"), allow_private=True)
    async with server:
        out = await talk(port, f"CONNECT localhost:{echo} HTTP/1.1\r\n\r\n".encode())
    assert out.startswith(b"HTTP/1.1 403")


async def test_allowlisted_name_resolving_to_loopback_is_403(echo):
    # allow_private is off by default: localhost is allowlisted but resolves to 127.0.0.1
    server, port = await start(allow("localhost"))
    async with server:
        out = await talk(port, f"CONNECT localhost:{echo} HTTP/1.1\r\n\r\n".encode())
    assert out.startswith(b"HTTP/1.1 403")


async def test_plain_http_forward_and_refusal(echo):
    server, port = await start(allow("localhost"), allow_private=True)
    async with server:
        ok = await talk(
            port, f"GET http://localhost:{echo}/x HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
        )
        denied = await talk(port, f"GET http://other.test:{echo}/ HTTP/1.1\r\n\r\n".encode())
    assert ok.startswith(b"hello GET /x HTTP/1.1")
    assert denied.startswith(b"HTTP/1.1 403")


async def test_health_endpoint():
    server, port = await start(allow())
    async with server:
        out = await talk(port, b"GET /__zebra_proxy_health HTTP/1.1\r\nHost: x\r\n\r\n")
    assert out.startswith(b"HTTP/1.1 200") and out.endswith(b"ok")


async def test_connect_through_upstream():
    # a fake corporate proxy: accepts CONNECT, then answers
    async def corp(r, w):
        head = await r.readuntil(b"\r\n\r\n")
        assert head.startswith(b"CONNECT example.com:443")
        w.write(b"HTTP/1.1 200 OK\r\n\r\n")
        data = await r.read(100)
        w.write(b"corp " + data)
        await w.drain()
        w.close()

    corp_server = await asyncio.start_server(corp, "127.0.0.1", 0)
    corp_port = corp_server.sockets[0].getsockname()[1]
    server, port = await start(allow("example.com"), upstream=f"127.0.0.1:{corp_port}")
    async with server, corp_server:
        out = await talk(port, b"CONNECT example.com:443 HTTP/1.1\r\n\r\n", b"hi")
    assert out.endswith(b"corp hi")


def test_file_and_env_merge_and_subdomain_syntax(tmp_path):
    f = tmp_path / "allow.txt"
    f.write_text("# comment\n.corp.example\napi.one.test  # trailing\n")
    al = hostproxy.Allowlist(
        file=f, extra="two.test", env={"ZEBRA_EGRESS_ALLOW": "three.test, four.test"}
    )
    assert al.entries() == [".corp.example", "api.one.test", "four.test", "three.test", "two.test"]
    assert al.matches("a.b.corp.example") and al.matches("corp.example")
    assert al.matches("api.one.test") and not al.matches("x.api.one.test")
    assert not al.matches("evilcorp.example")


def test_file_reloaded_when_mtime_changes(tmp_path):
    f = tmp_path / "allow.txt"
    f.write_text("a.test\n")
    al = hostproxy.Allowlist(file=f, env={})
    assert not al.matches("b.test")
    f.write_text("a.test\nb.test\n")
    os.utime(f, ns=(1, f.stat().st_mtime_ns + 1_000_000_000))
    assert al.matches("b.test")


def test_invalid_file_entry_keeps_previous_list(tmp_path):
    f = tmp_path / "allow.txt"
    f.write_text("a.test\n")
    al = hostproxy.Allowlist(file=f, env={})
    f.write_text("not a domain!!\n")
    os.utime(f, ns=(1, f.stat().st_mtime_ns + 1_000_000_000))
    assert al.entries() == ["a.test"]


def _check(*args: str, **env: str) -> list[str]:
    out = subprocess.run(
        [sys.executable, str(PATH), "--check", *args],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.split()


def test_check_prints_merged_list(tmp_path):
    f = tmp_path / "allow.txt"
    f.write_text("b.test\n")
    got = _check("--allow-file", str(f), "--allow", "c.test", ZEBRA_EGRESS_ALLOW="a.test")
    assert got == ["a.test", "b.test", "c.test"]


def test_default_allowlist_ships_kagi_and_bedrock_and_matches_work_env():
    got = _check(ZEBRA_EGRESS_ALLOW="")
    assert {"kagi.com", ".kagi.com", "bedrock-runtime.eu-west-1.amazonaws.com"} <= set(got)
    env = (DIR.parent / "work.env.example").read_text()
    line = next(x for x in env.splitlines() if x.startswith("ZEBRA_EGRESS_ALLOW="))
    assert set(line.split("=", 1)[1].replace(",", " ").split()) <= set(got)

#!/usr/bin/env python3
"""hostproxy: the host-side allowlisting forward proxy of the work Zebra (#350).

The zebra-egress squid container chains to it (ZEBRA_EGRESS_PARENT_PROXY=host:port), so the
policy is enforced once more on the host, outside any container. Stdlib only.

    hostproxy.py [--listen HOST:PORT] [--allow-file PATH] [--allow DOMAINS]
                 [--upstream HOST:PORT] [--check] [--allow-private]

  --listen        address to listen on                                  [127.0.0.1:3129]
  --allow-file    one domain per line, '#' comments; re-read when its mtime changes
                  (default list: allowlist.txt next to this file)
  --allow         comma / space separated domains, merged with the file and with the
                  ZEBRA_EGRESS_ALLOW environment variable (same syntax as the egress container)
  --upstream      corporate parent proxy HOST:PORT; tunnels are CONNECTed through it
  --check         print the merged allowlist and exit
  --allow-private TEST ONLY: skip the private / loopback / link-local destination refusal

Entries: ``example.com`` matches that host only, ``.example.com`` also its subdomains.
Handled: CONNECT (tunnel to an allowlisted host), plain ``GET http://host/...`` style requests
(allowlisted host, Connection: close), and ``GET /__zebra_proxy_health`` -> 200 ``ok``.
Everything else is refused: 403 for hosts not on the list or resolving to a non-public address
(DNS rebinding), 405 for other methods on the proxy itself.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import logging
import os
import re
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger("hostproxy")

HEALTH_PATH = "/__zebra_proxy_health"
DEFAULT_LISTEN = "127.0.0.1:3129"
DEFAULT_ALLOW_FILE = Path(__file__).with_name("allowlist.txt")
_DOMAIN_RE = re.compile(r"^\.?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")
_HEADER_LIMIT = 65536


def parse_domains(text: str) -> list[str]:
    """Parse comma / space / newline separated domains with '#' comments; lower-cased."""
    out = []
    for line in text.splitlines():
        out.extend(re.split(r"[,\s]+", line.split("#", 1)[0].strip().lower()))
    return [d for d in out if d]


class Allowlist:
    """Allowed destination domains from a file, an inline list and ZEBRA_EGRESS_ALLOW.

    The file is re-read whenever its mtime changes, so editing it needs no restart.
    """

    def __init__(
        self,
        file: str | Path | None = None,
        extra: str = "",
        env: dict[str, str] | None = None,
    ) -> None:
        self.file = Path(file) if file else None
        env = os.environ if env is None else env
        self._static = parse_domains(extra) + parse_domains(env.get("ZEBRA_EGRESS_ALLOW", ""))
        self._mtime: int | None = None
        self._from_file: list[str] = []
        for d in self._static:
            if not _DOMAIN_RE.match(d):
                raise ValueError(f"invalid allowlist entry: {d!r}")
        self._reload()

    def _reload(self) -> None:
        if self.file is None:
            return
        try:
            mtime = self.file.stat().st_mtime_ns
        except OSError:
            self._mtime, self._from_file = None, []
            return
        if mtime == self._mtime:
            return
        entries = parse_domains(self.file.read_text())
        bad = [d for d in entries if not _DOMAIN_RE.match(d)]
        if bad:
            # Keep the previous list: a typo must not silently widen or empty the policy.
            logger.error("ignoring %s: invalid entries %s", self.file, bad)
            self._mtime = mtime
            return
        self._mtime, self._from_file = mtime, entries
        logger.info("allowlist loaded: %d from %s", len(entries), self.file)

    def entries(self) -> list[str]:
        """The merged, sorted, de-duplicated allowlist."""
        self._reload()
        return sorted(set(self._static) | set(self._from_file))

    def matches(self, host: str) -> bool:
        """Whether ``host`` is allowed (``.x.com`` entries also match subdomains)."""
        host = host.lower().rstrip(".")
        for entry in self.entries():
            if entry.startswith("."):
                if host == entry[1:] or host.endswith(entry):
                    return True
            elif host == entry:
                return True
        return False


def _split_hostport(value: str, default_port: int | None = None) -> tuple[str, int]:
    value = value.strip()
    if value.startswith("["):  # [v6]:port
        host, _, rest = value[1:].partition("]")
        port = rest.lstrip(":")
    elif ":" in value:
        host, _, port = value.rpartition(":")
    else:
        host, port = value, ""
    if not port:
        if default_port is None:
            raise ValueError(f"missing port in {value!r}")
        return host, default_port
    return host, int(port)


def _is_public(ip: str) -> bool:
    return ipaddress.ip_address(ip.split("%")[0]).is_global


async def _resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(i[4][0] for i in infos))


async def _open_any(addrs: list[str], port: int):
    """Connect to the first address that answers (the ones already vetted as public)."""
    last: OSError | None = None
    for addr in addrs:
        try:
            return await asyncio.open_connection(addr, port)
        except OSError as exc:
            last = exc
    raise last or OSError("no address to connect to")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError, OSError):
        pass
    finally:
        try:
            writer.close()
        except OSError:
            pass


async def _reply(writer: asyncio.StreamWriter, status: str, body: str = "") -> None:
    data = body.encode()
    head = f"HTTP/1.1 {status}\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n"
    writer.write(head.encode() + data)
    try:
        await writer.drain()
    except ConnectionError:
        pass
    writer.close()


class HostProxy:
    """The connection handler; one instance per server."""

    def __init__(
        self,
        allowlist: Allowlist,
        upstream: str | None = None,
        allow_private: bool = False,
    ) -> None:
        self.allowlist = allowlist
        self.upstream = _split_hostport(upstream) if upstream else None
        self.allow_private = allow_private

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=30)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, OSError):
            writer.close()
            return
        lines = raw.decode("latin-1").split("\r\n")
        parts = lines[0].split()
        if len(parts) != 3:
            await _reply(writer, "400 Bad Request")
            return
        method, target, _version = parts
        try:
            if method == "CONNECT":
                await self._connect(target, reader, writer)
            elif target.lower().startswith("http://"):
                await self._forward(method, target, lines[1:], reader, writer)
            elif method == "GET" and target.split("?", 1)[0] == HEALTH_PATH:
                await _reply(writer, "200 OK", "ok")
            else:
                await _reply(writer, "405 Method Not Allowed")
        except (ValueError, OSError) as exc:
            logger.warning("%s %s failed: %s", method, target, exc)
            await _reply(writer, "502 Bad Gateway")

    async def _check(self, host: str, port: int) -> list[str] | None:
        """Addresses to dial, or None when refused (reason logged)."""
        if not self.allowlist.matches(host):
            logger.info("DENY %s:%d not on the allowlist", host, port)
            return None
        try:
            addrs = await _resolve(host, port)
        except OSError:
            if self.upstream:
                return []  # the corporate proxy resolves it
            raise
        if not self.allow_private:
            bad = [a for a in addrs if not _is_public(a)]
            if bad:
                logger.warning("DENY %s resolves to non-public %s", host, bad)
                return None
        return addrs

    async def _dial(self, host: str, port: int, addrs: list[str]):
        if self.upstream:
            r, w = await asyncio.open_connection(*self.upstream)
            w.write(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
            await w.drain()
            status = (await r.readuntil(b"\r\n\r\n")).split(b"\r\n", 1)[0].split()
            if len(status) < 2 or status[1] != b"200":
                w.close()
                raise OSError(f"upstream refused CONNECT: {status!r}")
            return r, w
        return await _open_any(addrs, port)

    async def _connect(self, target: str, reader, writer) -> None:
        host, port = _split_hostport(target, 443)
        addrs = await self._check(host, port)
        if addrs is None:
            await _reply(writer, "403 Forbidden", "forbidden by zebra hostproxy\n")
            return
        up_r, up_w = await self._dial(host, port, addrs)
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(_pipe(reader, up_w), _pipe(up_r, writer))

    async def _forward(self, method, target, header_lines, reader, writer) -> None:
        url = urlsplit(target)
        host, port = url.hostname or "", url.port or 80
        addrs = await self._check(host, port)
        if addrs is None:
            await _reply(writer, "403 Forbidden", "forbidden by zebra hostproxy\n")
            return
        if self.upstream:
            up_r, up_w = await asyncio.open_connection(*self.upstream)
            request_target = target
        else:
            up_r, up_w = await _open_any(addrs, port)
            request_target = (url.path or "/") + (f"?{url.query}" if url.query else "")
        keep = [
            h
            for h in header_lines
            if h and not h.lower().startswith(("proxy-connection:", "connection:"))
        ]
        up_w.write(
            "\r\n".join(
                [f"{method} {request_target} HTTP/1.1", *keep, "Connection: close", "", ""]
            ).encode("latin-1")
        )
        await up_w.drain()
        await asyncio.gather(_pipe(reader, up_w), _pipe(up_r, writer))


async def serve(
    host: str = "127.0.0.1",
    port: int = 3129,
    allowlist: Allowlist | None = None,
    upstream: str | None = None,
    allow_private: bool = False,
) -> asyncio.Server:
    """Start the proxy and return the running server (port 0 picks a free one)."""
    proxy = HostProxy(allowlist or Allowlist(), upstream, allow_private)
    return await asyncio.start_server(proxy.handle, host, port, limit=_HEADER_LIMIT)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Allowlisting forward proxy of the work Zebra")
    ap.add_argument("--listen", default=DEFAULT_LISTEN)
    ap.add_argument("--allow-file", default=str(DEFAULT_ALLOW_FILE))
    ap.add_argument("--allow", default="", help="comma / space separated domains")
    ap.add_argument("--upstream", help="corporate parent proxy HOST:PORT")
    ap.add_argument("--check", action="store_true", help="print the merged allowlist and exit")
    ap.add_argument("--allow-private", action="store_true", help="TEST ONLY")
    args = ap.parse_args(argv)
    try:
        allowlist = Allowlist(file=args.allow_file, extra=args.allow)
        host, port = _split_hostport(args.listen)
    except ValueError as exc:
        print(f"hostproxy: {exc}", file=sys.stderr)
        return 2
    if args.check:
        print("\n".join(allowlist.entries()))
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s hostproxy %(message)s")

    async def run() -> None:
        server = await serve(host, port, allowlist, args.upstream, args.allow_private)
        logger.info(
            "listening on %s:%d, %d allowed domain(s)", host, port, len(allowlist.entries())
        )
        async with server:
            await server.serve_forever()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

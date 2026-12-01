## Context

WZ4 of the work Zebra (#334, #338). The work Mac's only route out is the WZ3 egress squid (#337),
an HTTP CONNECT proxy, which may chain to a TLS-inspecting corporate proxy. WZ3 puts the corporate
CA into a combined bundle and points `SSL_CERT_FILE` at it. `NostrSdkTransport` (#246) must reach
the private relay through that.

## Spike (nostr-sdk 0.45.1, pinned; 2026-11-26, on the OCI host)

Throwaway strfry (repo config) and `ubuntu/squid:6.6-24.04_edge` (`http_access allow all`) on
loopback ports, plus an in-process TLS forwarder whose certificate is issued by a throwaway CA.

| # | Case | Result |
|---|------|--------|
| 1 | native transport, direct `ws://` | connects, REQ + EVENT round trip |
| 2 | native transport, `Proxy.all("127.0.0.1:<squid>")` | **fails** (`timeout`): `Proxy` is SOCKS5 only (it takes a `SocketAddr`, no scheme, no hostname) |
| 3 | `CustomWebSocketTransport` over Python `websockets` 17, `proxy=http://squid` | connects; squid logs `TCP_TUNNEL/200 CONNECT` |
| 4 | native transport, direct `wss://` to the test-CA endpoint, `SSL_CERT_FILE=ca.pem` | **fails** `invalid peer certificate: UnknownIssuer`: rustls with compiled-in webpki roots, no `rustls-native-certs`, ignores `SSL_CERT_FILE` |
| 5 | case 3 over `wss://` to the test-CA endpoint, `SSL_CERT_FILE=ca.pem` | connects: Python `ssl` loads `SSL_CERT_FILE` |

So nostr-sdk can do neither HTTP CONNECT nor an extra CA, but its `ClientBuilder.websocket_transport()`
hook lets Python supply the socket, and Python does both.

## Decision

When a proxy applies, give nostr-sdk a small Python WebSocket transport (`commons/ws_proxy.py`)
built on `websockets` (`connect(url, proxy=…)`: CONNECT tunnel, TLS by `ssl.create_default_context()`).
nostr-sdk keeps the protocol (NIP-42 AUTH, OK/EOSE, limits); only bytes move through Python.
With no proxy the native transport is used, byte-for-byte as before (O2).

Options rejected:
- **Local SOCKS5 → CONNECT shim** in the daemon, fed to `Proxy.all`. Solves CONNECT, but TLS stays
  in rustls with bundled roots, so a TLS-inspecting corporate proxy (WZ3 O3) still breaks it.
- **SOCKS5 port on the egress container.** Same CA problem, and a second egress protocol to allowlist.
- **Upstream fix** (HTTP proxy + native certs in rust-nostr). Right long-term, not on our timeline;
  the hook keeps the swap to one module.

## Configuration

| Env | Meaning |
|-----|---------|
| `ZEBRA_SYNC_PROXY` | CONNECT proxy for relay connections (`http://host:port`, `https://…`, `user:pass@` allowed); `off` / `none` / `direct` forces direct |
| `HTTPS_PROXY` / `https_proxy` | used when `ZEBRA_SYNC_PROXY` is unset |
| `NO_PROXY` / `no_proxy` | relay hosts that bypass the proxy (stdlib `proxy_bypass_environment` rules) |
| `SSL_CERT_FILE` | trust store for proxied relay TLS (WZ3 combined bundle) |

It applies to every `NostrSdkTransport` (private sync relay, public Commons relays, receipt signer):
a work Mac has one way out.

## Risks

- `CustomWebSocketTransport` calls back into Python from Rust threads; callbacks run on the loop set
  by `uniffi_set_event_loop` (already bound on every call). A socket opened on one event loop and
  read from another fails and is rebuilt by `_connected()`'s reset path.
- `support_ping()` is false: nostr-sdk sends no pings; `websockets` keeps the connection alive
  with its own pings (20 s).
- Direct connections still ignore `SSL_CERT_FILE` (case 4). Fine for OCI prod and home; a work Mac
  always has a proxy.

## Outcome feedback (Zebra, 2026-11-26)

Added proxy credentials (`user:pass@`, `Proxy-Authorization` from the URL) and the no-fallback rule
(a refused CONNECT is a `RelayUnavailable` outage; events stay queued) to O3; O4 now names
`SSL_CERT_FILE` specifically with a negative case; O5 lists the env vars. Kept revoke in O1: the
gated test already runs it, through squid, at no extra cost.

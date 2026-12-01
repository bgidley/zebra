## Why

The work Zebra (#334) reaches the outside world only through the WZ3 egress proxy (#337), an HTTP
CONNECT proxy that may chain to a TLS-inspecting corporate proxy. The private sync relay connection
(`wss://…/relay/sync`, #246) goes through nostr-sdk, which only speaks SOCKS5 and trusts only its
bundled roots, so skill sync cannot work there (#338, WZ4).

## What Changes

- New `ZEBRA_SYNC_PROXY` (an `http://` / `https://` CONNECT proxy URL; `off` forces a direct
  connection). Unset, relay connections use `HTTPS_PROXY` / `https_proxy`. `NO_PROXY` / `no_proxy`
  is honoured either way.
- When a proxy applies, `NostrSdkTransport` gives nostr-sdk a Python WebSocket transport
  (`websockets`, through nostr-sdk's `CustomWebSocketTransport` hook): it tunnels through the
  proxy with HTTP CONNECT and verifies TLS with Python's `ssl`, so `SSL_CERT_FILE` (the WZ3
  combined bundle with the corporate CA) is trusted.
- With no proxy, nothing changes: nostr-sdk's own transport, as before.
- New dependency `websockets` (zebra-agent), imported only on the proxy path.
- Gated strfry integration test runs share / receive / revoke through a squid container.
- Runbook: the relay host must be on the corporate allowlist and the WZ3 egress allowlist.

## Non-goals

SOCKS5 proxies, proxy authentication beyond `user:pass@` in the URL, a custom CA for direct
(proxy-less) relay connections, changing nostr-sdk upstream.

## Outcomes

| # | Outcome | How we'll know |
|---|---------|----------------|
| O1 | A `SKILL` is published and received over the relay through a CONNECT proxy, with receipts verified | gated strfry integration test via a squid container (share / receive / revoke, squid log shows the CONNECT) |
| O2 | With no proxy configured, behaviour is unchanged | existing sync tests green; unit test that no custom transport is installed without a proxy |
| O3 | The proxy is resolved from `ZEBRA_SYNC_PROXY`, else `HTTPS_PROXY`, honouring `NO_PROXY` and `off`; `user:pass@` credentials work; a refused CONNECT (407) fails as a relay outage with credentials redacted and never falls back to a direct connection | unit tests for proxy env resolution; in-process CONNECT proxy tests (auth, 407) |
| O4 | Through the proxy, TLS to the relay trusts an extra CA from `SSL_CERT_FILE` (the WZ3 corporate CA bundle) | test through an in-process CONNECT proxy to a wss endpoint signed by a throwaway CA named only in `SSL_CERT_FILE`; an unrelated CA in `SSL_CERT_FILE` is refused |
| O5 | The runbook tells the operator to put the relay host on the corporate and WZ3 allowlists, which env vars to set (`ZEBRA_SYNC_PROXY` / `HTTPS_PROXY` / `NO_PROXY` / `SSL_CERT_FILE`) and how to read a refused CONNECT | `specs/commons-sync-relay-runbook.md` § "Behind an HTTP CONNECT proxy" |

## Impact

`zebra-agent/zebra_agent/commons/nostr.py` (+ new `commons/ws_proxy.py`), `zebra-agent/pyproject.toml`,
`uv.lock`, tests, `specs/commons-sync-relay-runbook.md`, `specs/zebra-as-is.md`.

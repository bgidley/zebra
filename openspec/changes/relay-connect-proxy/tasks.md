## 1. Spike
- [x] 1.1 nostr-sdk 0.45.1: HTTP CONNECT and `SSL_CERT_FILE` (findings in design.md)

## 2. Implementation
- [x] 2.1 Proxy resolution (`ZEBRA_SYNC_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, `off`)
- [x] 2.2 Python WebSocket transport for nostr-sdk over `websockets` (CONNECT, `ssl`)
- [x] 2.3 Wire into `NostrSdkTransport`; no proxy leaves the native transport

## 3. Tests
- [x] 3.1 Unit tests: proxy resolution, transport selection
- [x] 3.2 Gated strfry + squid integration test: share / receive / revoke, wss with a test CA

## 4. Docs
- [x] 4.1 Runbook: allowlists, proxy settings
- [x] 4.2 `specs/zebra-as-is.md`, CLAUDE.md settings table

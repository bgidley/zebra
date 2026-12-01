## ADDED Requirements

### Requirement: Relay connection through an HTTP CONNECT proxy
Relay connections SHALL use the proxy named by `ZEBRA_SYNC_PROXY`, else `HTTPS_PROXY` /
`https_proxy`, unless the relay host matches `NO_PROXY` / `no_proxy` or `ZEBRA_SYNC_PROXY` is
`off`. Through a proxy the client SHALL tunnel with HTTP CONNECT and verify the relay's TLS
certificate against the system trust store, including `SSL_CERT_FILE`. With no proxy the client
SHALL connect directly with nostr-sdk's own transport, as before.

#### Scenario: Proxy from the environment
- **WHEN** `HTTPS_PROXY` is set and `ZEBRA_SYNC_PROXY` and `NO_PROXY` are not
- **THEN** the relay connection is tunnelled through `HTTPS_PROXY` with CONNECT

#### Scenario: Explicit proxy wins
- **WHEN** `ZEBRA_SYNC_PROXY` and `HTTPS_PROXY` are both set
- **THEN** the relay connection uses `ZEBRA_SYNC_PROXY`

#### Scenario: Bypass
- **WHEN** the relay host matches `NO_PROXY`, or `ZEBRA_SYNC_PROXY` is `off`
- **THEN** the relay connection is direct

#### Scenario: No proxy configured
- **WHEN** no proxy variable is set
- **THEN** nostr-sdk's own WebSocket transport is used and behaviour is unchanged

#### Scenario: Share, receive and revoke through squid
- **WHEN** two devices sync a workflow through a CONNECT proxy and one device is then revoked
- **THEN** the `SKILL` is received with receipts verified and the revoked device is refused, as
  without a proxy

#### Scenario: Corporate CA
- **WHEN** the relay's certificate is issued by a CA that is only in `SSL_CERT_FILE`
- **THEN** the connection through the proxy succeeds

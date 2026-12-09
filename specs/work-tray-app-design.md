# Zebra Work menu-bar app (WZ7, #350)

OpenSpec change: `openspec/changes/work-tray-app`. Follows [work-zebra-mac-design.md](work-zebra-mac-design.md).

## 1. Goal & scope

One installable macOS menu-bar app ("Zebra Work", `deploy/mac-app/`) that installs, supervises and
shows the state of the work Zebra, and offers **Log in** when Bedrock expires. It replaces the
hand-installed `com.zebra.work`, `com.zebra.bedrock-token` and host-proxy launchd jobs. Not in scope:
owner account creation (browser, passkeys), Developer ID notarisation, a Swift port of
`bedrock_token.py`.

## 2. Data model / files

No server data model change. On the Mac: `~/Library/Application Support/ZebraWork/` as before
(`work.env`, `bridge/`, `data/`); app preferences in `UserDefaults` (`com.zebra.work.app`).
`zebra-work.sh status --json` is the app's only interface to the stack:
`{runtime, prefix, port, home, containers:{pg,egress,web,daemon: running|stopped}, images:{current,previous}, volume_pg, health}`
(exit 0 whenever the runtime answered).

## 3. Interfaces

- `deploy/mac-container/hostproxy/hostproxy.py`: stdlib asyncio CONNECT proxy, `--listen` (default
  127.0.0.1:3129), `--allow-file` (default `allowlist.txt`: Kagi, Bedrock eu-west-1) merged with
  `--allow` and `ZEBRA_EGRESS_ALLOW`, `--upstream`, refuses private destinations, liveness at
  `GET /__zebra_proxy_health`. The egress container chains to it via `ZEBRA_EGRESS_PARENT_PROXY`.
- **Where the proxy listens (#357):** the egress container cannot reach the Mac's loopback, only
  the container gateway (192.168.64.1 on Apple `container`). The app binds the `host:port` in
  `work.env`'s `ZEBRA_EGRESS_PARENT_PROXY` when that host is an address of this Mac or in
  192.168.64.0/24 (the gateway exists only once the container network is up; until then the bind
  fails and the supervisor retries with backoff); otherwise (no parent proxy, or a corporate
  proxy) loopback `:3129`. Never `0.0.0.0`.
- `zebra-work.sh` prepends `/opt/homebrew/bin:/usr/local/bin:/usr/bin` so it runs from an app.
- CI jobs `publish:zebra-app` / `publish:zebra-egress` push to `$CI_REGISTRY_IMAGE`; the Mac runs
  `zebra-work.sh upgrade --image REF`. Single-arch (aarch64, matching the OCI A1 host and the Mac).

## 4. Control flow

`ZebraWorkCore` (SwiftPM, unit-tested) holds the logic; the AppKit shell only renders it.
- Stack poll every 15 s (icon changes well inside the 60 s of O2); proxy health probe; token
  refresher every 30 min and straight after a login.
- Overall state: up / degraded / down / bedrockExpired / unknown. Refresher exit 1 = SSO expired:
  notification with Log in; Log in runs `aws sso login --profile P`, then the refresher at once.
- Children (proxy, refresher) restart with backoff; the container stack runs independently of the app.
- Quit stops the children and asks whether to stop the stack (`zebra-work.sh down`).
- Login item via `SMAppService`. Migration (pkg postinstall and first run) enumerates whatever
  `com.zebra.*` agents actually exist, boots them out tolerantly and renames plists `.retired`;
  it never assumes a label.

## 5. Configuration

Preferences: AWS SSO profile (default from `ZEBRA_BEDROCK_SSO_PROFILE` in `work.env`), region, port,
runtime, allowlist path, image ref. Registry pull token in the Keychain.

## 6. Open questions / risks

Registry reachability from the work network and a read-only deploy token; Developer ID signing and
notarisation (ad-hoc works on one Mac only); `uv` first-run download for the token refresher; app
crash stops the proxy until restarted (the app restarts children); longer SSO session duration is a
separate request to the IAM Identity Center admin.

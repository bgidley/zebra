## Why

The work Zebra on the Mac is five hand-installed pieces: `zebra-work.sh`, the
`com.zebra.bedrock-token` launchd job, a host forward proxy that exists only on one Mac, the
optional `com.zebra.work` login job, and files under `~/Library/Application Support/ZebraWork/`.
The daily `aws sso login` is manual: when the SSO session ends the token job fails quietly and
goals fail with "AWS session expired". (#350, WZ7 of #334; follows #336 and #340.)

## What Changes

- **Zebra Work menu-bar app** (`deploy/mac-app/`, Swift, `LSUIElement`): one login item that
  runs the host proxy and the Bedrock token refresher itself, polls `zebra-work.sh status --json`,
  shows stack / Bedrock / proxy state, and offers **Log in** (`aws sso login`, then an immediate
  token refresh) the moment Bedrock expires.
- `deploy/mac-container/hostproxy/hostproxy.py`: the host forward proxy, in the repo; allowlist
  file merged with `ZEBRA_EGRESS_ALLOW`.
- `zebra-work.sh status --json`; the script finds its runtime from an app's minimal PATH.
- CI publishes `zebra-app` and `zebra-egress` to the GitLab Container Registry; the Mac pulls
  them with `upgrade --image` (no image build on the Mac).
- Packaging: `.app` and `.pkg`; postinstall retires the old `com.zebra.*` launchd agents.
- Runbook: manual launchd steps replaced by the app.

## Non-goals

Owner account creation (stays in the browser, passkeys). Developer ID signing and notarisation
(ad-hoc build works on one Mac; Developer ID is a follow-up). Porting `bedrock_token.py` to Swift.
Changing the IAM Identity Center session length.

## Outcomes

| # | Outcome | How we'll know |
|---|---|---|
| O1 | One install gives a running work Zebra with no hand-edited plists | fresh-user install on a clean Mac account reaches "Zebra is up" |
| O2 | Menu shows stack, Bedrock and proxy state accurately | kill the proxy / expire the token / stop a container: icon and row change within 60 s |
| O3 | Expired AWS login is fixed from the tray in one click | expire SSO, click Log in, goals resume without waiting 30 min |
| O4 | Quit and reboot behaviour is safe | after reboot the app starts at login and brings everything back; Quit stops the proxy and offers to stop the stack |
| O5 | No regression to sandbox isolation | `tests/work_sandbox` green; egress still returns 403 for non-allowlisted hosts |

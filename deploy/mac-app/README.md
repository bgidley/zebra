# Zebra Work menu-bar app (#350)

A native Swift menu-bar app (`LSUIElement`, bundle id `com.zebra.work.app`) that runs and
watches the work Zebra on the Mac. It replaces the hand-installed launchd jobs
(`com.zebra.bedrock-token`, `com.zebra.work`, and the host-proxy job) with one login item:

- runs the **host proxy** (`hostproxy.py`) and restarts it with backoff (1 s … 60 s);
- runs the **Bedrock token refresher** (`bedrock_token.py`) at start, every 30 minutes and
  straight after **Log in to AWS** (`aws sso login --profile <p>`);
- polls `zebra-work.sh status --json` and the proxy's `/__zebra_proxy_health` every 15 s and
  shows the overall state (up / degraded / down / AWS login expired) in the icon;
- posts a notification with a **Log in** action when the AWS login expires;
- drives `zebra-work.sh` for Start / Stop / Restart / Upgrade (prebuilt image from a registry).

Quit stops the proxy and refresher and asks whether to stop the containers too
(`zebra-work.sh down`); at logout or shutdown it does not ask and leaves them.

## Layout

| Path | What |
|---|---|
| `Sources/ZebraWorkCore/` | Pure logic, unit-tested: status model, supervisor, commands, menu model, wizard, preferences, work.env reader, Keychain, legacy launchd migration |
| `Sources/ZebraWork/` | AppKit shell: status item and menu, notifications, SMAppService login item, SwiftUI preferences and setup windows |
| `Tests/ZebraWorkCoreTests/` | `swift test` (fake process launcher, clock, prober, notifier) |
| `build-app.sh` | Release build → `build/ZebraWork.app`, signed |
| `build-pkg.sh` | `build/ZebraWork.pkg`, installs into `/Applications` |
| `pkg-scripts/postinstall` | Retires old `com.zebra.*` launchd jobs, opens the app |

The scripts the app drives are bundled in `Contents/Resources/src/deploy/mac-container/` in
the repo layout (`zebra-work.sh`, `pg/`, `egress/`, `hostproxy/`, `bedrock-token/`,
`work.env.example`), and `ZEBRA_WORK_SRC` points at `Resources/src`: no repo checkout is needed.
The app image is pulled from the registry; only the small egress image is built locally.

## Build

```
cd deploy/mac-app
swift build && swift test
./build-app.sh                 # build/ZebraWork.app (ad-hoc signed; runs on this Mac only)
./build-pkg.sh                 # build/ZebraWork.pkg (runs build-app.sh first)
```

Apple silicon only (Apple `container` needs it). Development run without a bundle:
`ZEBRA_WORK_RESOURCES=$PWD/../.. swift run ZebraWork` (a repo root stands in for the bundle).

`ZebraWork --check-bundle` lists the bundled scripts and exits (build-app.sh runs it);
`ZebraWork --migrate-legacy-agents` retires old launchd jobs and exits 0.

### Signing and notarisation (optional)

```
CODESIGN_IDENTITY="Developer ID Application: …" \
PKG_SIGN_IDENTITY="Developer ID Installer: …" \
NOTARY_PROFILE=zebra-notary \
./build-pkg.sh
```

`NOTARY_PROFILE` is a `xcrun notarytool store-credentials` keychain profile. With a Developer ID
identity the app is signed with the hardened runtime and a timestamp; with `NOTARY_PROFILE` too,
the app and the package are notarised and stapled. Without them the ad-hoc signed app only runs
on the Mac that built it (Gatekeeper blocks it elsewhere).

## Install

Open `ZebraWork.pkg` (or `sudo installer -pkg build/ZebraWork.pkg -target /`). The postinstall:

1. stops a running older copy (SIGTERM: it stops its proxy and refresher);
2. retires the old jobs of the console user: every `~/Library/LaunchAgents/com.zebra.*.plist` and
   every loaded `com.zebra.*` job is booted out, whatever its label, and the plist is renamed to
   `.retired` (never deleted). Missing or already-unloaded jobs are fine and a failed bootout never
   fails the install. The app does the same once on its first launch (for a drag-installed app);
3. opens the app.

On first launch the setup window checks the container runtime, the AWS CLI, `uv` and `work.env`
(it can create it from the example and open it in TextEdit), takes the image reference, and
**Set up and start** creates `bridge/` (0700), pulls the image (about 1 GB, first install only),
tags it `zebra-app:current` and runs `zebra-work.sh up`. It also turns on Launch at login. Create
the owner account in the browser (passkeys) afterwards.

Host dependencies: Apple `container` (or Podman), `uv` (token refresher and host proxy; it brings
its own Python, so the Command Line Tools are not needed) and the AWS CLI v2 (SSO login).

### Preferences

Stored in UserDefaults (`com.zebra.work.app`): AWS profile and region (default: `work.env`'s
`ZEBRA_BEDROCK_SSO_PROFILE` / `AWS_REGION`), token mode (`key` / `session`), runtime, port,
image reference, host proxy on/off, port (3129, used only when `work.env` has no
`ZEBRA_EGRESS_PARENT_PROXY` pointing at this Mac: the proxy then binds exactly that `host:port`,
e.g. `192.168.64.1:3128`, because containers reach the Mac through the container gateway, #357),
allowlist file (default
`~/Library/Application Support/ZebraWork/hostproxy-allow.txt`, seeded on first run from the bundled
`hostproxy/allowlist.txt` (Kagi, Bedrock eu-west-1), merged by the proxy with
`ZEBRA_EGRESS_ALLOW` from `work.env`) and upstream proxy.

Logs: `~/Library/Logs/ZebraWork/` (`app.log`, `zebra-work.log`, `hostproxy.log`,
`bedrock-token.log`, `aws-sso.log`); menu **Show logs**. Command lines are logged; environment
variables and stdin (the registry token) never are.

## Registry deploy token (Keychain)

The GitLab Container Registry is private: create a project deploy token with `read_registry`
only, then store it in the login Keychain (you are prompted for the token, so it stays out of
shell history):

```
security add-generic-password -U \
  -s zebra-work-registry:registry.gitlab.com \
  -a <deploy-token-username> \
  -T /Applications/ZebraWork.app \
  -w
```

Before an upgrade or first install the app reads the item for the image's registry host
(service `zebra-work-registry:<host>`, account = user name) and runs
`container registry login --username <user> --password-stdin <host>` (`podman login` with
Podman), the token on stdin only. No item, no login (public or already logged-in registry).
`-T` lets the app read the item without a prompt; if you added it without `-T`, macOS asks once
(choose Always Allow). Remove with
`security delete-generic-password -s zebra-work-registry:registry.gitlab.com`.

## Uninstall

1. Menu → **Quit Zebra Work…** → *Stop containers and quit* (or `zebra-work.sh down`).
2. Turn off Launch at login first if you like (System Settings → General → Login Items), then
   move `/Applications/ZebraWork.app` to the Bin.
3. `sudo pkgutil --forget com.zebra.work.pkg`; `defaults delete com.zebra.work.app`;
   `~/Library/Logs/ZebraWork`.
4. The data (`~/Library/Application Support/ZebraWork`, the `zebra-pgdata` volume) stays; remove
   it with the bundled `zebra-work.sh uninstall --purge`
   (`/Applications/ZebraWork.app/Contents/Resources/src/deploy/mac-container/zebra-work.sh`).
5. Retired plists (`~/Library/LaunchAgents/com.zebra.*.plist.retired`) can be deleted.

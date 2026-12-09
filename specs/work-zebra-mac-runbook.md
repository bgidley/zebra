# Work Zebra on the Mac: runbook

Operator notes for the work Zebra (tracking #334). Sections are added per ticket: the sandbox
and `zebra-work.sh` (WZ2, #336), the egress proxy (WZ3, #337) and the Bedrock token bridge (WZ6,
#340). Design: `specs/work-zebra-mac-design.md`.

## Install with the Zebra Work app (WZ7, #350): the recommended path

Install `ZebraWork.pkg` (build: `deploy/mac-app/README.md`). It puts **Zebra Work.app** in
`/Applications`, retires any old `com.zebra.*` launchd agents (it looks at what is actually
installed; renamed to `*.plist.retired`), and opens the app. The first-run wizard checks the
container runtime, `aws` and `uv`, creates `work.env` and the bridge folder, pulls the prebuilt
images (`zebra-work.sh upgrade --image REF`) and runs `up`. The app then runs the host proxy
(`hostproxy/hostproxy.py`, allowlist `hostproxy/allowlist.txt` + `ZEBRA_EGRESS_ALLOW`) and the
Bedrock token refresher, and is the one login item. When the AWS SSO session ends, the menu
shows "Bedrock expired" and a notification; **Log in** runs `aws sso login` and refreshes the
token at once. Quit stops the proxy and asks whether to stop the stack. The manual launchd steps
below and in the token-bridge section are the fallback for a Mac without the app.

## The sandbox and `zebra-work.sh` (WZ2, #336)

One script runs the whole work Zebra: `deploy/mac-container/zebra-work.sh`. Topology, roles and
the reasoning are in `specs/work-zebra-mac-design.md` § WZ2. Every command is idempotent.

```
zebra-work.sh up                     create what is missing, (re)start, health-check
zebra-work.sh down                   stop everything (data stays in the volumes)
zebra-work.sh restart [daemon]       recreate web and daemon (as up); `daemon`: only the daemon
zebra-work.sh upgrade [--image REF]  pre-upgrade backup, migrate, restart; rolls back on failure
zebra-work.sh status                 containers, images, volumes, health
zebra-work.sh backup [DIR]           database dump + library + Commons keys
zebra-work.sh restore DIR            replace database, library and keys from a backup, then up
zebra-work.sh uninstall [--purge]    remove containers, network, images (--purge: and all data)
```

Files, all in `~/Library/Application Support/ZebraWork/` (0700):

| Path | What | Who writes it |
|---|---|---|
| `work.env` | your settings (from `work.env.example`) | you |
| `db.env` | Postgres superuser / owner / app passwords, Django secret key | `up`, once |
| `run/*.env` | per-container env files (0600) | every `up` |
| `bridge/` | `bedrock-token` (WZ6) and optional `corp-ca.pem` (WZ3); mounted read-only at `/bridge` | the token job, you |
| `allowlist.d/` | optional extra egress allowlist files | you |
| `backups/` | `backup` default and `pre-upgrade-<time>` folders | `backup`, `upgrade` |

The sandbox sees none of this except `bridge/` (read-only) and the env values. Data lives in the
volume `zebra-pgdata`, host folders `data/library` (workflows, `.sync/outbox.jsonl`) and
`data/commons-keys`.

### Install (once, on macOS 26, Apple silicon)

1. Install Apple `container` (signed installer from github.com/apple/container releases) and run
   `container system start` once (it may ask to install the default kernel).
2. Clone Zebra (the script builds the image from the checkout).
3. Set up the Bedrock token job (§ Bedrock token bridge below).
4. Settings:
   ```
   mkdir -p ~/Library/Application\ Support/ZebraWork
   cp deploy/mac-container/work.env.example ~/Library/Application\ Support/ZebraWork/work.env
   chmod 600 ~/Library/Application\ Support/ZebraWork/work.env
   ```
   Edit it: `AWS_REGION`, `ZEBRA_BEDROCK_SSO_PROFILE`, `ZEBRA_EGRESS_ALLOW` (at least
   `bedrock-runtime.<region>.amazonaws.com`), budget. Put the corporate root CA in
   `bridge/corp-ca.pem` if the network inspects TLS.
5. `deploy/mac-container/zebra-work.sh up`. The first run builds two images (several minutes).
   It ends with `Zebra is up: http://localhost:8100/`.
6. Open `http://localhost:8100/` in a normal browser (Safari or Chrome; passkeys need it, not an
   embedded web view) and create the owner account with a passkey.
7. Start at login:
   ```
   sed -e "s|__ZEBRA_WORK_SH__|$PWD/deploy/mac-container/zebra-work.sh|" -e "s|__HOME__|$HOME|" \
       deploy/mac-container/com.zebra.work.plist > ~/Library/LaunchAgents/com.zebra.work.plist
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.zebra.work.plist
   ```
   The log is `/tmp/zebra-work.log`.

Fallback on Podman (if the spike says no-go): `podman machine init --volume ''` (no home-folder
share), `podman machine start`, then `ZEBRA_WORK_RUNTIME=podman zebra-work.sh up` (add
`ZEBRA_WORK_RUNTIME=podman` to the plist's `EnvironmentVariables`).

### Day to day

- After pairing with the home Zebra (WZ5, `specs/commons-sync-relay-runbook.md` § 6): `zebra-work.sh restart daemon`, then `zebra-work.sh backup` (its `commons-keys.tar.gz` holds the device key).
- `zebra-work.sh status`: what runs, which image is `:current` / `:previous`, health.
- Logs: `container logs zebra-web`, `container logs zebra-daemon`, `container logs zebra-egress`
  (console only; nothing is written inside the containers).
- Changed `work.env`, the allowlist or `corp-ca.pem`: `zebra-work.sh up` (Postgres keeps running;
  egress, web and daemon are recreated).
- **Sleep.** The containers pause while the Mac sleeps and carry on when it wakes; nothing is lost.
  After a reboot or logout the launchd job runs `up` at the next login. A goal interrupted by a
  restart is resumed (or flagged for review on `/tasks/`) by the daemon's recovery (#130). Check
  after a long sleep whether a running goal was failed by `ZEBRA_GOAL_TIMEOUT_SECONDS`.

### Upgrade

```
git pull
deploy/mac-container/zebra-work.sh upgrade
```

It builds `zebra-app:candidate`, keeps the running image as `zebra-app:previous`, dumps the
database to `backups/pre-upgrade-<time>/`, stops the daemon then web, migrates as the owner,
starts web and waits for `/api/health/`, then starts the daemon. If web is not healthy it puts
`:previous` back, restarts web and daemon and exits 1 ("rolled back"). `--image REF` upgrades to a
pulled or locally built image instead of building.

Migrations only go forward. If the new image migrated the schema and `:previous` then misbehaves
on it, restore the pre-upgrade dump: `zebra-work.sh restore backups/pre-upgrade-<time>`.

### Backup and restore

```
zebra-work.sh backup                     # → backups/<UTC time>/
zebra-work.sh backup /Volumes/USB/zebra  # any folder you pick
```

Writes `zebra.pgdump` (`pg_dump -Fc`), `library.tar.gz` and `commons-keys.tar.gz` (the Zebra and
device secret keys: treat it like a password), folder 0700, files 0600. `db.env` is not needed
for a restore (passwords are re-applied by `up`).

`zebra-work.sh restore DIR` stops web and daemon, drops and re-creates the database (owned by
`zebra_owner`), `pg_restore`s the dump, re-applies the app role's grants, replaces the library
and keys volumes with the tarballs, and runs `up`. It works on a fresh install too (after
`uninstall --purge`, or on a new Mac).

### Uninstall

`zebra-work.sh uninstall` removes the containers, the network, the images and `run/`, and keeps
the volumes (a later `up` finds the data again). `uninstall --purge` also deletes the volumes
and `db.env`: **all data**; back up first. Remove the launch agent with
`launchctl bootout gui/$(id -u)/com.zebra.work` and its plist. `work.env`, `bridge/` and
`backups/` are left for you.

### macOS spike: go / no-go (owner, on the Mac)

The script was rehearsed on Linux with Podman (below). Apple `container` was checked against its
documentation only. Before relying on it, run these on the Mac and record the results here.
**Any "no" in section A means no-go: use the Podman fallback.**

A. Isolation (`zebra-work.sh up` first; `W=zebra-web`):

| # | Check | Command | Expect | Result |
|---|---|---|---|---|
| A1 | no route out from the internal network | `container exec $W python -c "import socket; socket.create_connection(('1.1.1.1',443),5)"` | error | |
| A2 | the host is not reachable (`--internal` is documented as "host-only") | run `python3 -m http.server 8999 --bind 0.0.0.0` on the Mac, then `container exec $W python -c "import urllib.request as u; u.urlopen('http://<Mac LAN IP>:8999', timeout=5)"` and the same with the network's gateway (`container network list`) | both fail | |
| A3 | a LAN / intranet host is not reachable | as A1 with an intranet address | error | |
| A4 | the host reaches only 127.0.0.1:8100 | `curl http://127.0.0.1:8100/api/health/` → 200; `curl http://<Mac LAN IP>:8100/` from another machine fails | as stated | |
| A5 | `~` and `~/.aws` are not visible | `container exec $W sh -c 'ls /Users; ls ~/.aws; mount'` | no `/Users`, no `.aws`; only `/bridge` (ro) and the volumes | |
| A6 | egress works, allowlist enforced | `container exec $W python -c "import httpx; print(httpx.get('https://<allowlisted host>').status_code)"`; same with `https://example.org` | 2xx/4xx from the site; `ProxyError 403` | |
| A7 | a WebSocket through egress (#338) | with `ZEBRA_SYNC_RELAY` set and its host allowlisted: `/commons/` shows the relay connected; `container logs zebra-egress` shows `TCP_TUNNEL/200 CONNECT <relay>:443` | as stated | |
| A8 | DDL refused | `container exec $W python zebra-agent-web/manage.py shell -c "from django.db import connection; connection.cursor().execute('CREATE TABLE x (i int)')"` | `permission denied for schema public` | |

B. Lifecycle:

| # | Check | Expect | Result |
|---|---|---|---|
| B1 | fresh `up` on a Mac that never ran it | health 200; owner sign-up with a passkey works | |
| B2 | second `up` | health 200, Postgres not restarted | |
| B3 | volumes survive `down` + `up`, logout/login, and a reboot | the owner account and a goal's run are still there | |
| B4 | `upgrade` after `git pull`; then `upgrade --image <an image whose entrypoint exits 1>` | first healthy; second "rolled back", healthy | |
| B5 | `backup`, `uninstall --purge`, `up`, `restore` | the old data is back | |
| B6 | sleep 30 min with a goal queued, wake | daemon carries on; note what happened to a goal that was running | |
| B7 | a goal completes with Bedrock (WZ5 overlap) | `LLMSpendModel.model` is a Bedrock ID | |

C. Flags taken from the docs but not run on a Mac (the script fails loudly if one is wrong;
fix it in the runtime block at the top of `zebra-work.sh`):
`container network create --internal`; repeated `--network` on `run` (egress); `--read-only` and
`--tmpfs` together; `--env-file` values taken literally (no quotes, no expansion);
`-p 127.0.0.1:8100:8000` on a container whose first network is `--internal`; `container exec -i`
and `container run -i` streaming stdin (roles, restore); `--dns` on `run`; exit codes of `network
inspect`, `volume inspect`, `image inspect`, `inspect` for a missing object; the `container
inspect` JSON (`status.networks[].network` / `ipv4Address`) used to find addresses; `image tag`,
`image rm`, `rm -f`, `volume rm`, `network rm`; whether containers on `zebra-int` reach each other
by IP (they do not by bare name, apple/container#1809), and whether egress resolves public names
(on Podman an internal network's DNS does not forward: `ZEBRA_WORK_EGRESS_DNS`).

### Linux/podman rehearsal

Run on the OCI CI host (aarch64, Oracle Linux 9, rootless Podman 5) on 2026-12-03, prefix `zwr`,
port 8137, never touching prod's `zebra-web` / `zebra-daemon` or their network. Repeat it with
`ZEBRA_WORK_REHEARSAL=1 uv run pytest tests/work_sandbox/test_rehearsal.py -v` (random prefix and
port, `uninstall --purge` at the end; 7 passed in 4 min 15 s on 2026-12-03).

| Check | Result |
|---|---|
| `up` from nothing (builds both images, creates network and volumes) | exit 0, `Healthy: http://127.0.0.1:8137/api/health/ 200`, then daemon started |
| second `up` | exit 0, health 200, Postgres kept, egress / web / daemon recreated |
| published port | `8000/tcp -> 127.0.0.1:8137` only |
| `vector` extension | `vector 0.8.7` in database `zebra` |
| DDL from inside `zwr-web` | connected as `zebra_app`; `CREATE TABLE` → `permission denied for schema public` |
| owner secret in web / daemon | 0 `ZEBRA_PG_MIGRATE_*` variables, owner password found 0 times |
| direct route out from web | `1.1.1.1:443` and the host's own address `:22`: `[Errno 101] Network is unreachable` |
| through `zwr-egress` | `CONNECT example.com:443` → 200; `example.org:443` → 403; `169.254.169.254:443` → 403; `httpx.get("https://example.com")` → 200 via `HTTPS_PROXY`, `example.org` → `ProxyError 403` |
| mounts of web and daemon | `data/library`, `data/commons-keys` host folders (bind); bind `bridge → /bridge rw=false`; nothing else; root read-only (`touch /app/probe`: Read-only file system); no `~/.aws` |
| networks | `zwr-int` `internal=true`; web and daemon on `zwr-int` only; egress on `zwr-int` + `podman` |
| daemon | `python zebra-agent-web/manage.py run_daemon` via `with-extra-ca.sh`, read-only root; it ran routines against Postgres as `zebra_app` (and, without a Bedrock token, failed a goal with the expected "AWS session expired" notice) |
| `upgrade` | rebuilt, migrated, healthy; `:previous` = old image; pre-upgrade backup written |
| `upgrade --image <entrypoint exits 1>` | `health check failed` → `ROLLBACK to zwr-app:previous` → healthy 200 → daemon started → exit 1 "rolled back"; `:current` unchanged |
| `backup` | folder 0700; `zebra.pgdump` (208 KB), `library.tar.gz`, `commons-keys.tar.gz` all 0600 |
| `restore` (pytest) | `django_migrations` row count equal after restore; health 200 |
| `down` then `up` | process rows 6 before, 6 after (data survives in the volumes) |
| `uninstall` | containers and network gone, 3 volumes kept |
| `uninstall --purge` | 0 containers, volumes, networks, images with the prefix; prod `zebra-web` / `zebra-daemon` still up |

Found and fixed during the rehearsal: Podman's DNS on an `--internal` network answers container
names only, so squid could not resolve allowlisted hosts (CONNECT → 503); egress now gets the
host's resolvers first (`ZEBRA_WORK_EGRESS_DNS`). `pg_restore --role=zebra_owner` cannot comment
on the superuser's `vector` extension; restore now skips the extension entries. Not shown on
Linux: anything about Apple `container` itself (section C above), and vector-ranked memory search
(#306).

## Egress proxy (`zebra-egress`, WZ3 #337)

The work Zebra's only way out. web, daemon and Postgres sit on an `--internal` network with no
route out; `zebra-egress` (squid) is attached to that network and the default one. Source:
`deploy/mac-container/egress/` (`Containerfile`, `squid.conf`, `entrypoint.sh`).

What it does: tunnels HTTPS (`CONNECT host:443`) to allowlisted domains and refuses everything
else: unlisted hosts, any other port, plain http, and any destination that resolves to loopback,
RFC1918, CGNAT, link-local (cloud metadata), ULA or multicast, even for an allowlisted name
(DNS rebinding). Clients see a 403 from the proxy.

### What zebra-work.sh (#336) passes

```
zebra-egress:  -e ZEBRA_EGRESS_ALLOW=<domains>  [-e ZEBRA_EGRESS_PARENT_PROXY=host:port]
               [-v <dir>/allowlist.d:/etc/squid/allowlist.d:ro]    # networks: zebra-int + default
web, daemon:   -e HTTPS_PROXY=http://zebra-egress:3128  -e HTTP_PROXY=http://zebra-egress:3128
               -e NO_PROXY=zebra-pg,localhost
               [-e ZEBRA_EXTRA_CA_FILE=/bridge/corp-ca.pem]    # when bridge/corp-ca.pem exists
```

(`zebra-work.sh` writes these into the generated env files; with Apple `container` the proxy and
Postgres are given by IP address, see WZ2.)

Port 3128 is never published on the host. Build: `container build -t zebra-egress deploy/mac-container/egress`
(or `podman build`, same Containerfile).

### The allowlist

`ZEBRA_EGRESS_ALLOW` is a comma or space separated list; files `*.txt` mounted in
`/etc/squid/allowlist.d/` (one domain per line, `#` comments) are added. `host.example.com`
matches that host only; `.example.com` also matches every subdomain. Anything that is not a plain
DNS name stops the container (so a typo never silently widens or empties the policy). An empty
list is valid and refuses everything.

Typical entries:

| Host | Why |
|---|---|
| `bedrock-runtime.<region>.amazonaws.com` | Bedrock LLM (#335) |
| the sync relay host (`ZEBRA_SYNC_RELAY`, e.g. `relay.example.com`) | private skill sync (#246); needs the CONNECT transport of #338 |
| `kagi.com`, `news.kagi.com` | Kagi search / extract / news |
| OpenRouter (`openrouter.ai`) | only if OpenRouter is used there |

**Adding a host:** add it to `ZEBRA_EGRESS_ALLOW` (or a file in `allowlist.d`), then restart
`zebra-egress` only (web and daemon keep running; their connections retry). It must be a name, not
an IP address.

### Reading the log

`container logs zebra-egress` (or `podman logs`). One line per decision:

```
2026-11-26T21:57:40 10.0.0.250 TCP_TUNNEL/200 CONNECT kagi.com:443        # allowed
2026-11-26T21:57:40 10.0.0.250 TCP_DENIED/403 CONNECT example.org:443     # not on the allowlist
2026-11-26T21:57:40 10.0.0.250 TCP_DENIED/403 CONNECT 169.254.169.254:443 # private destination
```

A new `TCP_DENIED/403` for a host you expect means: allowlist it (above), or the client is
reaching somewhere unexpected, which is the thing to investigate. `TCP_TUNNEL/503` is allowed but
unreachable (DNS or network); with a parent proxy check the parent first.

### Corporate proxy in front

`ZEBRA_EGRESS_PARENT_PROXY=proxy.corp.example:8080` makes squid send every tunnel to the corporate
proxy (`never_direct`), not straight out. The allowlist and the private-range refusal still
apply here first. The private-range check uses squid's own DNS; with a parent proxy, only the
domain allowlist is authoritative for names squid cannot resolve.

### Corporate TLS inspection: the CA

A TLS-inspecting proxy re-signs certificates with the company root. Export it from the Mac
keychain (the name is whatever `security find-certificate -a -c ""` lists for your company):

```
security find-certificate -a -p -c "<Corporate Root CA name>" /Library/Keychains/System.keychain > corp-ca.pem
```

Put `corp-ca.pem` in the bridge folder (`~/Library/Application Support/ZebraWork/bridge/`):
`zebra-work.sh` then sets `ZEBRA_EXTRA_CA_FILE=/bridge/corp-ca.pem` (the bridge is the only host
folder the sandbox sees). Run `zebra-work.sh up` after adding or replacing it. At start `docker/extra-ca.sh` (sourced by the web entrypoint; the daemon runs
through `docker/with-extra-ca.sh`) writes the system bundle plus that file to
`/tmp/zebra-ca-bundle.crt` and exports `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `AWS_CA_BUNDLE`,
`CURL_CA_BUNDLE` and the git bundle variable. A missing or non-PEM file stops the container.
Unset, nothing changes (prod). `zebra-egress` itself does not terminate or inspect TLS, so it needs
no CA, but with a parent proxy it passes the tunnel through untouched.

### Which clients use the proxy (audit, #337)

All httpx clients (OpenRouter through the OpenAI SDK, Kagi, webhook, `http_get` / `http_request`,
GitLab issue filing) honour `HTTPS_PROXY` / `NO_PROXY` by default, botocore does, and git
(subprocess) inherits the variables. A test pins this for each and a source scan fails on any new
client library or `trust_env=False`.

- `http_get` / `http_request`: behind a proxy the hostname is not resolved inside the sandbox
  (no public DNS there); the egress proxy refuses private destinations. IP literals and
  `NO_PROXY` hosts are still checked locally.
- **SMTP (`notify_email`) is not supported in the work sandbox.** SMTP cannot go through an HTTP
  proxy and a raw tunnel would defeat the allowlist. Use `notify_webhook` to an allowlisted host.
- The onboarding callback fetch deliberately ignores the proxy (SSRF-pinned) and onboarding is off
  in the sandbox.
- The nostr sync relay transport is separate (#338).

### Tests

`ZEBRA_SQUID_TEST=1 uv run pytest tests/egress` builds the image with Podman and drives it with
raw CONNECT requests (the `egress-squid` CI job). `tests/egress/test_extra_ca.py` covers the CA
bundle and an httpx call through a TLS-inspecting proxy stand-in.

## Bedrock token bridge (WZ6, #340)

Zebra in the sandbox never holds the owner's SSO session or `~/.aws`. A job on the **host**
turns the SSO session into a short-lived, Bedrock-only credential and writes it to a folder the
sandbox mounts read-only. Source: `deploy/mac-container/bedrock-token/` (`bedrock_token.py`,
`com.zebra.bedrock-token.plist`).

### Host dependencies

`uv` (the script is a `uv run --script` with inline deps `boto3` and `aws-bedrock-token-generator`,
fetched on first run) and a working SSO profile in `~/.aws/config` (`sso_session`). The AWS CLI v2
is needed only for `--mode session`.

### Install

```
mkdir -p ~/Library/Application\ Support/ZebraWork/bridge
chmod 700 ~/Library/Application\ Support/ZebraWork/bridge
aws sso login --profile <profile>
uv run --script deploy/mac-container/bedrock-token/bedrock_token.py --profile <profile> --region <region>   # try it once
sed -e "s|__UV__|$(command -v uv)|" -e "s|__SCRIPT__|$PWD/deploy/mac-container/bedrock-token/bedrock_token.py|" \
    -e "s|__AWS_PROFILE__|<profile>|" -e "s|__AWS_REGION__|<region>|" \
    deploy/mac-container/bedrock-token/com.zebra.bedrock-token.plist > ~/Library/LaunchAgents/com.zebra.bedrock-token.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.zebra.bedrock-token.plist
```

It runs at login and every 30 minutes; the log is `/tmp/zebra-bedrock-token.log`. Uninstall with
`launchctl bootout gui/$(id -u)/com.zebra.bedrock-token`. launchd has no shell PATH: the plist sets
`/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin`; add the AWS CLI's directory if it lives elsewhere.

### What zebra-work.sh (#336) passes

Mount the **directory** (a rename changes the file's inode, so never mount the file) read-only into
web and daemon, and point Zebra at the file:

```
web, daemon:  -v "$HOME/Library/Application Support/ZebraWork/bridge:/bridge:ro"
              -e ZEBRA_LLM_PROVIDER=bedrock  -e AWS_REGION=<region>
              -e ZEBRA_BEDROCK_TOKEN_FILE=/bridge/bedrock-token
              -e ZEBRA_BEDROCK_SSO_PROFILE=<profile>      # only names the profile in the error message
```

Do **not** mount `~/.aws` and do not pass `AWS_*` keys. Zebra re-reads the file when it changes, so
rotation needs no restart. `bedrock-runtime.<region>.amazonaws.com` must be on the egress allowlist.

### Daily routine

SSO sessions last hours (set by your organisation), so once a day: `aws sso login --profile <profile>`.
The next job run (within 30 minutes; or force one with
`launchctl kickstart gui/$(id -u)/com.zebra.bedrock-token`) writes a fresh token.

When the session has expired the job writes nothing, leaves the previous file in place, logs
"run `aws sso login --profile X`" and exits 1. Zebra keeps working until the old token's own
expiry, then a goal's LLM call fails with "AWS session expired — run `aws sso login --profile X`"
and the owner notice (WZ1) goes out.

### Checking the token's age

```
ls -l ~/Library/Application\ Support/ZebraWork/bridge/bedrock-token    # mtime = last refresh; mode -rw-------
grep -o '"expires_at": "[^"]*"\|"Expiration": "[^"]*"' ~/Library/Application\ Support/ZebraWork/bridge/bedrock-token
tail /tmp/zebra-bedrock-token.log
```

In key mode `expires_at` is the earlier of 12 hours after the last run and the SSO credentials'
expiry; in session mode `Expiration` is the exported session's. A file mtime older than about an
hour while you are logged in means the job is not running (check `launchctl list | grep zebra`).

### Switching mode

Default `--mode key`: a Bedrock **API key**, signed by your SSO credentials but only good for
Bedrock. If organisation policy disables Bedrock API keys (the key is rejected, or minting fails
with an access error), use `--mode session`: change `key` to `session` in the installed plist's
`ProgramArguments`, then `launchctl bootout` and `bootstrap` it again. `--region` is ignored in
session mode. Zebra picks the change up on the next write; no restart.

**Session mode is weaker isolation.** The file then holds a full-scope short-term session
(`AccessKeyId`, `SecretAccessKey`, `SessionToken`): anything that can read the file, i.e. the
sandbox, can call any AWS API your role permits until it expires, not only Bedrock. Prefer key
mode; with session mode keep the role narrow and rely on the egress allowlist (it only lets the
sandbox reach the hosts you list).

### Tests

`uv run pytest tests/bedrock_token` (Linux CI, unit job): commands injected; the file the script
writes is parsed by the real `zebra_tasks.llm.bedrock` reader. The live checks (sandbox has no
`~/.aws`, the `aws sso logout` message) need the Mac and are done in WZ5 (#339).

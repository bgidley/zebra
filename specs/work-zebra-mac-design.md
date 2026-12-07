# Work Zebra on a corporate Mac (#334)

A *work Zebra* is the owner's own Zebra for work, on the corporate Mac: a related instance
(sphere `work`, `observed`) of the home Zebra. Only workflows cross, over the private sync relay.
It runs sandboxed in Apple `container`, uses AWS Bedrock for LLM calls and Postgres + pgvector for
storage. OCI prod is unchanged; everything is opt-in by config. The decisions, topology and ticket
order are on the tracking issue #334. This file holds the technical detail, one section per ticket.

| Ticket | Issue | Status |
|---|---|---|
| WZ1 Bedrock LLM provider | #335 | Implemented, unit-tested; live check in WZ5 |
| WZ2 sandbox on Apple container | #336 | Roles, `zebra-work.sh` and a Linux/podman rehearsal done; macOS spike and Mac `up` are owner checks; embeddings wait for #306 |
| WZ3 egress allowlist proxy | #337 | Implemented; squid-tested in CI (`egress-squid`) |
| WZ4 sync relay through CONNECT | #338 | Implemented; squid-tested locally (gated), live check in WZ5 |
| WZ5 pair the work Mac, live E2E | #339 | Owner setting, cross-provider tests, runbook done; live E2E open |
| WZ6 host-side Bedrock token bridge | #340 | Implemented, unit-tested; live check in WZ5 |

## WZ1: Bedrock LLM provider (#335)

### Goal and scope
Zebra can use AWS Bedrock instead of OpenRouter, chosen by `ZEBRA_LLM_PROVIDER`, with tiers, tool
use, cost tracking, the daily budget and cost caps working as they do on OpenRouter. Not in scope:
streaming, prompt caching, Bedrock guardrails, embeddings, and running against live Bedrock (WZ5).

### Data model
No new tables or migrations. `TokenUsage.cost_usd` is computed from tokens instead of reported, so
`__total_cost__`, `__token_history__` and the spend ledger (`LLMSpendModel`, model = the Bedrock
model ID) are filled as before.

### Interfaces
- `zebra_tasks/llm/bedrock.py`: `BedrockLLM(LLMProvider)` on the Converse API (boto3
  `bedrock-runtime`, called in `asyncio.to_thread`).
  - `Message` → Converse: system messages become `system` text blocks; tool results become
    `toolResult` blocks in a user turn; assistant tool calls become `toolUse` blocks; consecutive
    same-role turns are merged (Converse wants them alternating). With no tools on the request,
    tool history is written as text (Converse refuses tool blocks without a `toolConfig`; the
    `llm_agent` tool-budget answer does this).
  - `ToolDefinition` → `toolConfig.tools[].toolSpec` with `inputSchema.json`, `toolChoice: auto`.
  - Response: `text` blocks joined, `toolUse` → `ToolCall`, `reasoningContent` dropped;
    `finish_reason` = Converse `stopReason` (`max_tokens` is already read as truncation).
  - `maxTokens` = requested + 4096 reasoning headroom (as #204). `temperature` is left out for
    models that refuse sampling parameters (Fable, Mythos, Opus 5+, Sonnet 5+, Haiku 5+, Opus 4.7/4.8).
- `zebra_tasks/llm/models.py`: `llm_provider()`; `normalize_model()` accepts a Bedrock ID
  (`[geo.]vendor.model[:n]`) or ARN on Bedrock; an OpenRouter `vendor/model` slug maps to its tier
  with a warning (haiku/kimi → low, sonnet → medium, opus → high, else medium). On OpenRouter a
  Bedrock ID is read as its tier the same way.
- `zebra_tasks/llm/client.py`: `get_llm()` builds `BedrockLLM` when the provider is `bedrock`;
  `set_llm_factory` still wins.
- `zebra_tasks/llm/base.py`: `LLMProviderAuthError`.
- `zebra_tasks/notifications/owner.py`: `notify_owner(key, subject, body)`.

### Credentials and the token file (for WZ6)
Without `ZEBRA_BEDROCK_TOKEN_FILE` the standard boto3 chain is used (`AWS_PROFILE`, env keys, SSO,
`AWS_BEARER_TOKEN_BEDROCK`). With it, the file is read on every call when its mtime changes (a
client per file version is cached), in one of three formats:

1. **Bare Bedrock API key**: the whole file, whitespace stripped. Sent as
   `Authorization: Bearer <key>` (the client is unsigned, no SigV4).
2. **API key with expiry** (preferred for WZ6 `--mode key`):
   `{"token": "<bedrock api key>", "expires_at": "2026-11-26T18:00:00Z"}`.
3. **Session credentials** (WZ6 `--mode session`): exactly what
   `aws configure export-credentials --profile X --format process` prints:
   `{"Version": 1, "AccessKeyId": "…", "SecretAccessKey": "…", "SessionToken": "…",
   "Expiration": "2026-11-26T18:00:00+00:00"}`. Signed with SigV4.

The writer should replace the file atomically (write a temp file, then rename). An expiry in the
past fails the call before it is made. A missing, empty or unparseable file, an expired expiry, a
botocore `NoCredentialsError` / `CredentialRetrievalError` / `TokenRetrievalError` / `SSOError`,
or a `ClientError` with an auth code (`ExpiredToken*`, `UnrecognizedClientException`,
`InvalidSignatureException`, HTTP 401, or `AccessDeniedException` mentioning a token or expiry)
raises `LLMProviderAuthError`:

> AWS session expired — run `aws sso login --profile <ZEBRA_BEDROCK_SSO_PROFILE or AWS_PROFILE>` (detail)

`llm_call` / `llm_agent` fail the task with it, so the goal fails with that message. The provider
then calls `notify_owner("bedrock-auth", …)`: logged at ERROR, POSTed as `{"subject", "body"}` to
`ZEBRA_NOTIFY_WEBHOOK_URL` and emailed to `ZEBRA_NOTIFY_EMAIL_TO` (via `ZEBRA_SMTP_*`) when set, at
most once an hour.

### Cost
`DEFAULT_PRICES` in `bedrock.py` maps model-ID fragments to USD per 1M input / output tokens
(Anthropic list prices; the longest matching fragment wins). `ZEBRA_BEDROCK_PRICES` (JSON
`{"<fragment>": {"input": x, "output": y}}` or `[x, y]`) adds or replaces entries; set it to the
account's real rates (regional profiles cost more than `global.`). A model with no entry is charged
the highest rate in the table, with a warning, so it never counts as free.

### Timeouts and retries
botocore `Config(read_timeout=llm_request_timeout(), connect_timeout=10,
retries={"total_max_attempts": LLM_MAX_RETRIES + 1, "mode": "standard"})`: 180 s per attempt,
3 attempts (#183). Standard mode retries throttling and 5xx; after that the `ClientError` fails the
task. A read / connect timeout is raised as `TimeoutError`. botocore honours `HTTPS_PROXY` /
`NO_PROXY`, so calls go through the WZ3 egress proxy (`bedrock-runtime.<region>.amazonaws.com` is
on its allowlist; `test_egress_proxy_clients.py` checks Bedrock and the owner webhook).

### Configuration
`ZEBRA_LLM_PROVIDER` (`openrouter` default / `bedrock`), `AWS_REGION` (default `us-east-1`),
`ZEBRA_BEDROCK_MODEL_LOW|MEDIUM|HIGH|MAX` (defaults `global.anthropic.claude-haiku-5-5`,
`…sonnet-5-5`, `…opus-5-5`, `…opus-5-5`), `ZEBRA_BEDROCK_PRICES`, `ZEBRA_BEDROCK_TOKEN_FILE`,
`ZEBRA_BEDROCK_SSO_PROFILE`. Dependency: `boto3` (pure Python, arm64 / macOS fine).

### Open questions and risks
- Which models / inference profiles (`global.` / `us.` / `eu.`) the corporate account enables, and
  their prices: set the tier map and `ZEBRA_BEDROCK_PRICES` in WZ5.
- Thinking models on Converse: their `reasoningContent` is not replayed in a multi-turn tool loop.
  If Bedrock insists on it, `Message` will need to carry the blocks (check live in WZ5).
- Only unit-tested with botocore `Stubber`; the live call and `aws sso logout` check are in WZ5.

## WZ2: Sandboxed work Zebra on Apple container (#336)

### Goal and scope
One script, `deploy/mac-container/zebra-work.sh`, brings up web, daemon, Postgres (pgvector) and
the egress proxy as a sandbox: no host access beyond `127.0.0.1:8100` and the read-only bridge
folder, and a database role that cannot change the schema. Apple `container` (macOS 26) by
default; Podman with the same script (`ZEBRA_WORK_RUNTIME=podman`) as the fallback and for the
Linux rehearsal. Not in scope: pgvector embeddings (#306, not implemented yet), the macOS spike and
a fresh-Mac `up` (owner checks), pairing (WZ5). OpenSpec: `work-zebra-sandbox`.

### Data model: least-privilege roles
`deploy/mac-container/pg/roles.sql` (psql, idempotent, run by the superuser; passwords as `\set`
lines on stdin) creates `zebra_owner` (owns database and `public` schema) and `zebra_app`
(`CONNECT`; `USAGE` on the schema; `SELECT/INSERT/UPDATE/DELETE` on tables and `USAGE/SELECT` on
sequences, existing and by `ALTER DEFAULT PRIVILEGES FOR ROLE zebra_owner`; no `CREATE`, no
`TEMPORARY`, not in `pg_execute_server_program` / `pg_read_server_files` /
`pg_write_server_files`). It runs `CREATE EXTENSION IF NOT EXISTS vector` as the superuser. No
Django model or migration changes. Runtime DDL audit: on Postgres only `migrate` does DDL
(`load_embedding_model` is Oracle-only; no cache table, no `schema_editor` outside migrations).

### Interfaces
- `db_config.database_config(env, path, ddl=False)`, `is_ddl_command(argv)` (`migrate` only):
  with `ZEBRA_PG_MIGRATE_USER` set, `migrate` connects as it (`ZEBRA_PG_MIGRATE_PASSWORD`);
  everything else as `PGUSER`. Settings pass `ddl=is_ddl_command(sys.argv)`.
- `docker/entrypoint.sh`: `ZEBRA_SKIP_SETUP=1` skips migrate, `load_embedding_model` and
  `collectstatic` (static files as built). Settings: `ZEBRA_LOG_FILES=0` logs to the console only.
- Tests: `ZEBRA_TEST_DB_ENGINE=postgresql ZEBRA_TEST_DB_EXISTING=1` runs the unit suite in the
  migrated `PGDATABASE` as `PGUSER` (no test database; `transaction=True` flush uses `DELETE`).
- `zebra-work.sh up|down|restart [daemon]|upgrade [--image REF]|status|backup [DIR]|restore DIR|uninstall [--purge]`;
  `com.zebra.work.plist` (`up` at login); `work.env.example`.

### Control flow
```
up:  system start (container) → dirs (0700) → db.env (generated once, 0600) → images
     ($P-app:current built from the checkout, $P-egress:current, pgvector pg17 by digest)
     → network $P-int --internal, volume $P-pgdata, host folders data/library and data/commons-keys
     → $P-pg (kept if running; PGDATA in a subfolder) → roles.sql
     → $P-egress (recreated; $P-int + default; only ZEBRA_EGRESS_* env)
     → env files (app.env, migrate.env) with pg / egress addresses
     → stop daemon, web → port free? → $P-migrate (owner, one-shot) → $P-embed (app, one-shot)
     → $P-web (127.0.0.1:$PORT) → health 200 → $P-daemon (with-extra-ca.sh run_daemon)
upgrade: build/--image → :candidate; :current → :previous; prepare; backup pre-upgrade-<ts>;
     stop daemon, web; :candidate → :current; migrate; embed; web; health → daemon
     | fail → :previous → :current; web; health; daemon; exit 1
```
App containers (web, daemon, migrate, embed): `--rm`, `--read-only`, `--tmpfs /tmp`,
`--tmpfs /app/workspace`, `--network $P-int` only, one `--env-file`, `-v bridge:/bridge:ro`, the
library and keys host folders (bind mounts; a named volume cannot be attached to web and daemon at once on Apple `container`) at `/root/.zebra/workflows` and `/root/.zebra-agent/commons-keys`.
Addresses: Podman resolves names; Apple `container` does not resolve bare names on a custom network
(apple/container#1809), so `PGHOST` and `HTTPS_PROXY` use the IPv4 address from `container
inspect`. Health is polled from the host (Apple `container` has no health-check flags).
Sleep: the containers pause with the Mac. A goal running at that moment continues on wake; one
interrupted by a restart is resumed by the daemon's recovery (#130). Whether a long sleep counts
against `GOAL_TIMEOUT_SECONDS` depends on the guest clock after wake (spike item).

### Configuration
Script: `ZEBRA_WORK_RUNTIME`, `ZEBRA_WORK_PREFIX` (`zebra`), `ZEBRA_WORK_PORT` (8100),
`ZEBRA_WORK_HOME` (`~/Library/Application Support/ZebraWork`), `ZEBRA_WORK_ENV`,
`ZEBRA_WORK_BRIDGE`, `ZEBRA_WORK_SRC`, `ZEBRA_WORK_EXT_NETWORK`, `ZEBRA_WORK_HEALTH_TIMEOUT`
(180), `ZEBRA_WORK_EMBED_CMD` (`load_embedding_model`), `ZEBRA_WORK_EGRESS_DNS` (Podman: the
host's resolvers, because DNS on an internal network does not forward). The script sets in
`app.env`: `ZEBRA_DB_ENGINE=postgresql`, `PG*` as `zebra_app`, `DJANGO_DEBUG=0`,
`DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1`, `CSRF_TRUSTED_ORIGINS` / `WEBAUTHN_ORIGIN`
`http://localhost:$PORT`, `WEBAUTHN_RP_ID=localhost`, `ZEBRA_DAEMON_AUTO_START=0`,
`ZEBRA_SKIP_SETUP=1`, `ZEBRA_LOG_FILES=0`, `HTTPS_PROXY` / `NO_PROXY`,
`ZEBRA_BEDROCK_TOKEN_FILE=/bridge/bedrock-token`, `ZEBRA_EXTRA_CA_FILE=/bridge/corp-ca.pem` when
that file exists (#341 item 3: the daemon runs through `with-extra-ca.sh`).

### Embedding model (#306)
Not baked in: #306 is not implemented, and a 127 MB model in the shared image would bloat prod,
which embeds in Oracle. When #306 lands, the simplest option is a build arg adding a
checksum-pinned model layer only when `zebra-work.sh` builds (download-at-start is impossible
without egress to model hosts). `up` already runs the embed step as the app role, so #306 must
provide a DML-only backfill command (`ZEBRA_WORK_EMBED_CMD`).

### Open questions and risks
- Apple's `--internal` is documented as "host-only": the host itself may be reachable from the
  sandbox. The spike decides; the fallback is Podman with the machine's home share disabled.
- Flags not verified on a Mac (from the docs only) are listed in the runbook's spike checklist.
- Addresses are resolved at `up`; restarting `pg` or `egress` by hand needs a new `up`.
- Migrations are forward-only; `upgrade`'s pre-upgrade backup + `restore` is the way back.

## WZ4: Sync relay through an HTTP CONNECT proxy (#338)

**Goal.** The private sync relay (`wss://…/relay/sync`, #246) is reachable through the WZ3 egress
squid and a corporate proxy beyond it. Out of scope: SOCKS proxies, a custom CA for direct relay
connections.

**Spike (nostr-sdk 0.45.1).** nostr-sdk's `Proxy` is SOCKS5 only, and its rustls uses compiled-in
roots, so it ignores `SSL_CERT_FILE`. Its `CustomWebSocketTransport` hook lets Python open the socket.
Full table: `openspec/changes/archive/2026-12-01-relay-connect-proxy/design.md`.

**Interfaces.** `zebra_agent/commons/relay_proxy.py` `relay_proxy(url, env)`: `ZEBRA_SYNC_PROXY`
(`off` / `none` / `direct` = direct), else `HTTPS_PROXY` / `https_proxy`, with the relay host in
`NO_PROXY` meaning direct. Only `http(s)://` proxies, `user:pass@` allowed. With a proxy,
`NostrSdkTransport` installs `ProxiedWebSocketTransport` (`nostr.py`, on `websockets`): it tunnels with
CONNECT, and Python `ssl` checks TLS, so the WZ3 combined bundle in `SSL_CERT_FILE` is trusted.
nostr-sdk still runs the protocol. With no proxy, nostr-sdk's own transport is used, as before. The
proxy applies to every relay connection: private sync, public Commons and the receipt signer.

**Control flow.** A refused CONNECT (403 or 407) or a dead proxy is a `RelayUnavailable`. Events stay
in the outbox and are never sent direct. Sockets are closed before the client shuts down.

**Configuration / ops.** The relay host must be on the WZ3 egress allowlist (`CONNECT <host>:443`)
and on the corporate allowlist. Runbook: `specs/commons-sync-relay-runbook.md` § "Behind an HTTP
CONNECT proxy". Dependency: `websockets`.

**Risks.** Python callbacks run on the event loop bound by `uniffi_set_event_loop`; a socket that
outlives its loop is rebuilt by the reset path. The squid integration test is gated
(`ZEBRA_SYNC_RELAY_IT`) and is not run in CI. The CI unit tests use an in-process CONNECT proxy.

## WZ6: Host-side Bedrock token bridge (#340)

### Goal and scope
The sandbox calls Bedrock with a short-lived, Bedrock-only credential, never the SSO session or
`~/.aws`. A job on the macOS host writes it to a folder the sandbox mounts read-only. Not in scope:
wiring into the launcher (WZ2, #336), live verification on the Mac (WZ5, #339).

### Data model
None. One file, `~/Library/Application Support/ZebraWork/bridge/bedrock-token` (0600), in a WZ1
format: key mode `{"token": "<bedrock api key>", "expires_at": "<ISO-8601 Z>"}`, session mode the
`credential_process` JSON.

### Interface
`deploy/mac-container/bedrock-token/bedrock_token.py` (`uv run --script`; deps `boto3`,
`aws-bedrock-token-generator>=1.1.0`; `aws` CLI v2 only for session mode):
`--mode key|session` (default key), `--profile` (else `AWS_PROFILE`), `--region` (else
`AWS_REGION`; key mode), `--out` (default the path above). Exit 0 written, 1 SSO unusable, 2 usage.
`run(mode, profile, region, out, mint=, export=, now=)` takes its commands as arguments (tests).
`com.zebra.bedrock-token.plist`: `RunAtLoad` + `StartInterval` 1800, placeholders filled by `sed`.

### Control flow
Key mode: `boto3.Session(profile)` resolves the SSO credentials (a fetch or refresh happens here),
`provide_token(expiry=12h)` signs a presigned-URL key with them; `expires_at` = min(now + 12 h,
credentials expiry) because a presigned request is not valid past its signing credentials. Session
mode runs `aws configure export-credentials --format process` and validates the JSON and its
`Expiration`. Any botocore / CLI failure or an already-expired result is `SessionExpired`: nothing
is written, the previous file stays (Zebra then sees its expiry and raises the WZ1 auth error and
owner notice) and the job logs "run `aws sso login --profile X`". Writing: temp file in the same
directory, `fchmod 0600`, `fsync`, `os.replace`; a failure removes the temp file and keeps the old
one. Zebra re-reads on mtime change, so rotation needs no restart. Mount the directory, not the file.

### Configuration
Sandbox: `ZEBRA_BEDROCK_TOKEN_FILE=/bridge/bedrock-token`, `ZEBRA_BEDROCK_SSO_PROFILE`, bridge
folder mounted `:ro` (to be wired by WZ2; runbook has the exact flags).

### Open questions and risks
- `credentials._expiry_time` (botocore) is private; without it the cap is 12 h and the signature's
  own validity still bounds the key.
- Organisation policy may disable Bedrock API keys: `--mode session` is a full-scope short-term
  session in the sandbox's reach (weaker isolation; stated in the runbook).
- The launchd `PATH` is minimal; `uv` is given as an absolute path and `aws` found via the plist PATH.
- Live checks (no `~/.aws` in the container, `aws sso logout` message): WZ5.

## WZ5: Pair the work Mac as a work / observed device (#339)

**Goal and scope.** The Mac Zebra is a certified `work` / observed device of the home Zebra and
only workflows sync (`SKILL` events). Delivered here: a deterministic Commons owner, cross-provider
model handling for synced workflows, and the runbook. Not delivered: the live pairing and E2E, which
need the owner's Mac and stay open on #339.

**Interfaces.** `ZEBRA_COMMONS_OWNER_USERNAME` (`COMMONS_OWNER_USERNAME`): when set, that user is the
Commons owner (`commons_identity.get_owner_id()`, persisted to `SystemStateModel`; and the library's
`resolve_commons_owner()`). If the user does not exist the error is logged and there is no owner;
it never falls back to the first user. Unset = first user, as before (prod unchanged).

**Cross-provider.** A synced workflow's `model` property goes `model_for` -> `normalize_model` ->
provider. OpenRouter slug on Bedrock -> its tier (legacy-name match, else medium; warning). Bedrock
ID or ARN on OpenRouter -> its tier. Fix: a Bedrock ARN contains `/` and was passed to OpenRouter as
a slug; it now reads as a tier. Tests: `zebra-tasks/tests/test_llm_client.py` (both directions, through
`model_for`, `get_llm` and the `llm_call` action with a stub factory).

**Configuration.** Work profile block (Commons on, owner, relay, receipt key, direction, confidential
patterns, `ZEBRA_COMMONS_RELAYS` unset): `specs/commons-sync-relay-runbook.md` section 6, "The work
Mac". WZ2's `work.env.example` should carry it.

**Open.** Live E2E checklist (both directions with one hash, genealogy, confidential block, revoke,
relay holds only `SKILL` / `DEVICE_CERT` / `DEVICE_REVOKE` / `RECEIPT`) is the owner's, on #339.

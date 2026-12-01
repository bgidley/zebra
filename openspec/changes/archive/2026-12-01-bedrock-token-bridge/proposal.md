## Why

The work Zebra (#334) must call Bedrock with a short-lived, Bedrock-only credential, never the
owner's SSO session or `~/.aws` (#340, WZ6). The WZ1 provider already reads a token file; nothing
writes it yet.

## What Changes

- `deploy/mac-container/bedrock-token/bedrock_token.py`: a host-side `uv run --script` job
  (boto3 + `aws-bedrock-token-generator`). `--mode key` (default) mints a Bedrock API key of at most
  12 h, capped at the SSO credentials' expiry, written as `{"token", "expires_at"}`;
  `--mode session` writes `aws configure export-credentials --format process` output.
- Atomic write (same-dir temp file, 0600, rename) to
  `~/Library/Application Support/ZebraWork/bridge/bedrock-token`.
- Expired SSO: nothing is written, the old file is left alone, the job logs
  "run `aws sso login --profile X`" and exits 1.
- `com.zebra.bedrock-token.plist` (launchd: at login and every 30 minutes).
- Runbook section: install, daily `aws sso login`, token age, switching mode, the mount and env
  for `zebra-work.sh` (WZ2), weaker isolation of session mode.
- Tests (`tests/bedrock_token/`) with injected commands, round-tripped through the real WZ1 reader.

## Non-goals

`zebra-work.sh` wiring (WZ2, #336); the live Mac checks (WZ5, #339).

## Outcomes

| # | Outcome | How we'll know |
|---|---------|----------------|
| O1 | Bedrock calls from the sandbox work with only the bridge token; the container has no `~/.aws` and no general AWS credentials | Needs the Mac: live check by the owner in WZ5 (#339): `aws sts get-caller-identity` fails inside the container and a goal's LLM call succeeds. In CI: the key written by the script is parsed by `bedrock.py` and sent as `Authorization: Bearer` with no SigV4 and no other credentials (`tests/bedrock_token`) |
| O2 | Token rotation needs no restart: the daemon picks up a new token | test: file replaced by the script mid-run, the next `BedrockLLM.complete` on the same provider object sends the new token (two transitions asserted: `Bearer key-one` then `Bearer key-two`; `Bearer key-one` then a SigV4 `Credential=AKIAEXAMPLE/` signature after a switch to session mode) |
| O3 | An expired session gives a clear, actionable failure | Script side in CI: expired SSO writes nothing, keeps the old file, logs the exact line "run `aws sso login --profile X`", exits 1; an expired file makes `get_client` raise `LLMProviderAuthError` with that message. The `aws sso logout` end-to-end check needs the Mac (WZ5, #339) |
| O4 | A key never outlives its SSO session, is written atomically and is readable only by the owner | tests: `expires_at` = min(now + 12 h, credentials expiry); rename-time content complete and 0600; failed write leaves the old file and no temp file; the mint was also run by hand once against a static-credentials profile (`AWS_CONFIG_FILE=<cfg> uv run --script bedrock_token.py --profile t --region eu-west-1 --out <file>` writes a 0600 file with `expires_at` 12 h ahead), not in CI |

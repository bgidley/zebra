## Context

WZ1 reads `ZEBRA_BEDROCK_TOKEN_FILE` (mtime re-read, three formats). WZ6 is the host-side writer.
Design detail: `specs/work-zebra-mac-design.md` (WZ6 section).

## Decisions

- One Python file as a `uv run --script` (inline deps), not bash: it needs boto3's SSO credential
  resolution and the token generator, and its commands (`mint`, `export`, `now`) are injectable
  so Linux CI tests it. The AWS CLI is needed only for `--mode session`.
- Key mode uses `aws-bedrock-token-generator`'s `provide_token(region, provider, expiry=12h)`. The
  key is a presigned URL, so it is valid for at most the signing credentials' remaining life;
  `expires_at` is therefore `min(now + 12 h, credentials expiry)`.
- Expired SSO writes nothing: Zebra then sees the old file's expiry and raises its own auth error
  and owner notice (WZ1). Not overwriting avoids replacing a still-valid token with junk.
- Atomic write: temp file in the same directory, `fchmod(0600)` before content, `fsync`,
  `os.replace`.
- The bridge folder is mounted read-only; mount the directory, never the file (the rename changes
  the inode).

## Risks

- `credentials._expiry_time` is botocore-private; if it vanishes the cap falls back to 12 h and
  the key's own SigV4 expiry still bounds validity.
- Org policy may disable Bedrock API keys: `--mode session`, with weaker isolation.

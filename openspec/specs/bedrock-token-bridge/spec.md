# bedrock-token-bridge Specification

## Purpose
TBD - created by archiving change bedrock-token-bridge. Update Purpose after archive.

## Requirements

### Requirement: Short-lived key written atomically
The bridge SHALL, in key mode, write `{"token", "expires_at"}` to the bridge file where `expires_at` is the earlier of 12 hours from now and the SSO credentials' expiry, replacing the file atomically with mode 0600.

#### Scenario: Key mode
- **WHEN** the job runs with a valid SSO session
- **THEN** the file holds a Bedrock API key that `ZEBRA_BEDROCK_TOKEN_FILE` readers parse, with mode 0600 and no temp file left

### Requirement: Session mode
The bridge SHALL, with `--mode session`, write the `aws configure export-credentials --format process` JSON after validating it.

#### Scenario: Session mode
- **WHEN** the job runs with `--mode session`
- **THEN** the file holds `AccessKeyId`, `SecretAccessKey`, `SessionToken` and `Expiration`, and Zebra signs with SigV4

### Requirement: Expired session
The bridge SHALL, when the SSO session cannot supply credentials, write nothing, leave any existing file, log "run `aws sso login --profile X`" and exit non-zero.

#### Scenario: SSO expired
- **WHEN** credentials cannot be fetched
- **THEN** the existing token file is unchanged and the exit code is 1

### Requirement: Rotation without restart
A token file replaced by the bridge SHALL be used by the next Bedrock call without a restart.

#### Scenario: Rotated
- **WHEN** the bridge replaces the file between two calls on one provider
- **THEN** the second call sends the new token

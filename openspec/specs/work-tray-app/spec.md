# work-tray-app Specification

## Purpose
TBD - created by archiving change work-tray-app. Update Purpose after archive.
## Requirements
### Requirement: Supervised work stack
The Zebra Work app SHALL run the host proxy and the Bedrock token refresher as its own children, poll the container stack, and restart a failed child.

#### Scenario: Proxy dies
- **WHEN** the host proxy process exits or fails its health probe
- **THEN** the menu shows the proxy as down within 60 s and the app restarts it

### Requirement: Accurate state
The menu and status icon SHALL reflect stack, Bedrock and proxy state.

#### Scenario: Container stopped
- **WHEN** a stack container stops
- **THEN** the overall state becomes degraded within 60 s

### Requirement: One-click AWS login
When the Bedrock token cannot be refreshed because the SSO session expired, the app SHALL notify the owner and offer Log in, which runs `aws sso login` and then refreshes the token at once.

#### Scenario: Expired SSO
- **WHEN** the refresher exits with the SSO-expired code
- **THEN** the state is bedrockExpired, a notification with a Log in action is posted, and a successful login triggers an immediate refresh

### Requirement: Safe quit
Quit SHALL stop the proxy and the refresher and ask whether to stop the container stack.

#### Scenario: Quit
- **WHEN** the owner quits
- **THEN** the children stop; the stack stops only if the owner agrees

### Requirement: Host proxy allowlist
The host proxy SHALL tunnel only to allowlisted hosts (file merged with `ZEBRA_EGRESS_ALLOW`) and refuse private destinations.

#### Scenario: Non-allowlisted host
- **WHEN** a client sends CONNECT to a host not on the list
- **THEN** the proxy answers 403


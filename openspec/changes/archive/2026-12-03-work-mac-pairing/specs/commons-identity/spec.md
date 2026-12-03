## ADDED Requirements

### Requirement: Configured Commons owner
When `ZEBRA_COMMONS_OWNER_USERNAME` is set the Commons owner SHALL be the user with that username. If
no such user exists the system SHALL log an error and have no Commons owner; it SHALL NOT fall back to
the first user. When unset the owner SHALL be the first user, as before.

#### Scenario: Configured user owns
- **WHEN** the setting names a user who is not the first user
- **THEN** that user is the owner

#### Scenario: Missing user
- **WHEN** the setting names a user that does not exist
- **THEN** an error is logged and there is no owner

#### Scenario: Unset
- **WHEN** the setting is unset
- **THEN** the first user is the owner

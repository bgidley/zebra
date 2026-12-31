## ADDED Requirements

### Requirement: Spend belongs to the goal's user
Each ledger entry SHALL carry the user of its process's root process, or none when the root has no user. A failed user lookup SHALL NOT lose the entry. Existing entries SHALL be given a user only where their root process still exists and has one.

#### Scenario: Spend in a subflow
- **WHEN** a subflow of A's goal makes an LLM call
- **THEN** the ledger entry's user is A

#### Scenario: Process gone
- **WHEN** an old entry's process no longer exists
- **THEN** the entry keeps no user and still counts towards the budget

#### Scenario: Budget
- **WHEN** the daily budget is checked
- **THEN** the spend of every user counts, since the Zebra has one budget

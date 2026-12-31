## ADDED Requirements

### Requirement: The Zebra's owner reviews every report
The "Review Bug Report" task SHALL be `owner_only`. `/bugs/` SHALL show the Zebra's owner every report and any other user only their own, with the review link shown only to the owner. The technical context SHALL NOT include the state of a process, task or run the reporter may not see.

#### Scenario: Another user reports a bug
- **WHEN** user B submits a report
- **THEN** the owner sees it on `/bugs/` and in `/tasks/` and can review it, and a third user sees neither

#### Scenario: Report from another user's page address
- **WHEN** user B submits a report whose page URL names user A's process
- **THEN** the linked state says the process was not found

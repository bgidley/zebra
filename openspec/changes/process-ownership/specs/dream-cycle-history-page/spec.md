## MODIFIED Requirements

### Requirement: Dream cycle history page
The web UI SHALL provide a `/dreams/` page that lists the most recent Dream Cycle processes (at most 20), newest first. It SHALL include only top-level processes of the "Dream Cycle" workflow (any version). The Zebra's owner SHALL see all of them, whichever user, if any, owns them; any other user SHALL see only their own. The same SHALL apply to the improvement requests on the page.

#### Scenario: Only dream cycles are listed
- **WHEN** the store holds Dream Cycle processes and other workflows' processes
- **THEN** the page lists only the Dream Cycle processes, newest first

#### Scenario: No cycles yet
- **WHEN** no Dream Cycle process exists
- **THEN** the page shows an empty state saying no dream cycles have run yet

#### Scenario: Not the owner
- **WHEN** a user who is not the Zebra's owner opens the page
- **THEN** it lists no cycle or improvement request that is not theirs

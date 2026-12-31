## ADDED Requirements

### Requirement: Routing conditions are known on save
`WorkflowLibrary.save` SHALL raise `WorkflowContractError` for a routing whose `condition` is not a
registered condition name, naming the routing and the condition. Stored workflows SHALL still load.

#### Scenario: Expression condition refused
- **WHEN** a workflow with the condition `{{check.status}} == 'valid'` is saved
- **THEN** the error names the routing and the condition and no file is written

#### Scenario: Known or absent condition
- **WHEN** a routing has `route_name` or no condition
- **THEN** the workflow is saved

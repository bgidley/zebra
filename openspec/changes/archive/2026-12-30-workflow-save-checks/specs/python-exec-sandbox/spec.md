## ADDED Requirements

### Requirement: Workflow data is read from props
`WorkflowLibrary.save` SHALL refuse literal `python_exec` code that uses `globals` or `locals` without
binding the name itself, and the error SHALL point to `props`.

#### Scenario: globals lookup refused
- **WHEN** a task's code contains `globals().get('news')`
- **THEN** `WorkflowContractError` names the task and `props` and no file is written

### Requirement: Code runs in one namespace
`python_exec` SHALL run code so that its functions and comprehensions can use its top-level names.

#### Scenario: Function reads a top-level name
- **WHEN** code defines `by_id` and a function or generator expression that reads it
- **THEN** the code runs without a `NameError`

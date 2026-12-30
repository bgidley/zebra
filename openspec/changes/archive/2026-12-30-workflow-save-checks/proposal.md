## Why

The daily news goal fails every day (#373). The dream cycle rewrote Daily News Reading into a version
that looks for `python_exec` data in `globals()` and branches on expression conditions. The sandbox
only provides `props`, and the engine treats an unknown condition as true. Nothing refused it.

## What Changes

- Built-in Daily News Reading ships as v12, content otherwise unchanged, so it replaces v11 (#224).
- `WorkflowLibrary.save()` refuses unknown routing conditions and `globals()` / `locals()` in
  `python_exec` code.
- `python_exec` runs code in one namespace.
- The sandbox contract and the workflow-writer prompt state these rules.

## Non-goals

Branching for automated tasks, and repairing stored workflows that use expression conditions (#374).

## Capabilities

### Modified Capabilities
- `python-exec-sandbox`: namespace rule, save-time `globals()` / `locals()` check
- `workflow-contracts`: routing conditions checked on save

## Outcomes

| # | Outcome | How we'll know |
|---|---|---|
| O1 | The daily news goal works again in prod | After deploy the active Daily News Reading is built-in v12 (v11 retired); a retried goal completes with a 5-story digest |
| O2 | A workflow whose routing condition the engine does not know (e.g. `{{x.status}} == 'valid'`) cannot be saved | Unit test: `save()` raises `WorkflowContractError` naming the routing and condition, nothing written; `route_name` and no condition still save |
| O3 | `python_exec` code that looks for workflow properties in `globals()` / `locals()` cannot be saved, and the error points to `props` | Unit test on `save()` |
| O4 | `python_exec` functions and comprehensions can use names defined at the top of the code | Unit test: a function, a recursive function and a nested comprehension read top-level names |
| O5 | Stored workflows keep loading and running as before | No run-time behaviour change for unknown conditions; full test suite green |

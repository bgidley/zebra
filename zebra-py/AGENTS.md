# AGENTS.md - zebra-py (Core Workflow Engine)

This file provides coding agent guidelines specific to the `zebra-py` package - the core workflow engine.

> **Note**: For project-wide guidelines (code style, testing patterns, important rules), see the [root AGENTS.md](../AGENTS.md).

## Package Overview

`zebra-py` is the core workflow engine package containing:
- **Workflow Engine**: Process lifecycle, task state transitions, routing evaluation
- **Storage Layer**: Persistence abstractions (SQLite, In-Memory)
- **Definition Loader**: YAML/JSON workflow parsing

## Core Concepts

### State Machines

**ProcessState**: `created → running → complete` (optionally `paused` or `failed`)  
**TaskState**: `pending → awaiting_sync → ready → running → complete` (or `failed`)

Manual tasks wait in `ready` state until explicitly transitioned. Auto tasks execute immediately.

**Suspend on subflow (#146)**: an action may return `TaskResult.suspend([child_process_ids])` for children it created (`create_process(..., parent_process_id=, parent_task_id=)`, left `CREATED`). The task waits in `awaiting_subflow`; the engine starts the children after releasing the parent's lock and re-runs the action with `context.subflow_results` once all are COMPLETE/FAILED. Pass the parent link to `create_process` itself, never set it after: an unlinked CREATED process is a queued goal to the daemon, which starts it a second time (#227). A child may also be started by the action itself before it suspends (`execute_goal_workflow`, #185); the engine resumes the task as soon as it unlocks if the child is already terminal. A finished child resumes its `parent_task_id` and any other suspended task of its parent process waiting on it (`_tasks_waiting_on`, #181 — e.g. `wait_subworkflow`). `fail_process` fails every live child linked by `parent_process_id` (`StateStore.list_child_processes()`). Never resume a task nested inside its own process's transition: locks are re-entrant per engine and the inner release drops the outer lock. See `specs/llm-agent-tools-design.md`.

### Flow of Execution (FOE)

FOE tracks parallel execution branches. Serial routings inherit the parent FOE; parallel routings create new FOEs. Synchronized tasks wait for all incoming FOEs before executing (join point).

### TaskAction Interface

Custom actions implement: `async def run(task: TaskInstance, context: ExecutionContext) -> TaskResult`

Register actions by name in `ActionRegistry`. Actions access task properties, resolve templates, and manipulate process state through the context.

### StateStore Interface

Abstracts persistence layer. Implementations:
- `InMemoryStore` - For testing and simple workflows
- `SQLiteStore` - For production with persistent state

**Step journal (#184)**: the engine records a `ProcessEvent` per lifecycle step with the
process-property diff since the last one (`zebra/core/journal.py`: `property_diff`, `replay`).
Stores implement `save_process_event` / `load_process_events` / `list_child_processes`; the
base-class defaults are a no-op journal and a scan, so a custom store works without history.
Journal writes never fail a workflow. See `specs/run-trace-design.md`.

**Replay (#170)**: `engine.create_replay(process_id, live=[...], definition=None, continue_live=False)`
creates a process marked `__replay__` whose steps are served from the original's journal
(`zebra/core/replay.py`) instead of running actions. Gate "does this task run without a person"
on `await self._runs_itself(task_def, process)`, never on `task_def.auto` alone, or replayed human
steps will wait. See `specs/replay-debugger-design.md`.

## File Locations

| Directory | Purpose |
|-----------|---------|
| `zebra/core/` | Engine, models, exceptions |
| `zebra/core/engine.py` | Main WorkflowEngine class |
| `zebra/core/models.py` | Pydantic models (ProcessInstance, TaskInstance, etc.) |
| `zebra/core/exceptions.py` | Custom exception hierarchy |
| `zebra/storage/` | StateStore implementations |
| `zebra/storage/viewer.py` | `viewer` / `system` on store reads (#242): `check_viewer`, `UNOWNED` |
| `zebra/storage/memory.py` | InMemoryStore |
| `zebra/storage/sqlite.py` | SQLiteStore |
| `zebra/definitions/` | Workflow definition loading |
| `zebra/definitions/loader.py` | YAML/JSON parser |
| `zebra/tasks/` | TaskAction base classes and registry |
| `zebra/tasks/base.py` | TaskAction, ExecutionContext |
| `zebra/tasks/registry.py` | ActionRegistry |
| `zebra/tasks/actions/` | Built-in actions (shell) |
| `zebra/templates/` | Example workflow definitions |
| `tests/` | Test suite |

## Module-Specific Commands

```bash
# Run tests for this package only
uv run pytest zebra-py/tests/ -v

# Run single test file
uv run pytest zebra-py/tests/test_engine.py -v

# Run single test function
uv run pytest zebra-py/tests/test_engine.py::test_simple_workflow -v
```

## Common Tasks

### Add a New Task Action

1. Create class in `zebra/tasks/actions/` (or in `zebra-tasks` for reusable actions)
2. Inherit from `TaskAction`
3. Implement `async def run(task, context) -> TaskResult`
4. Register in workflow or `ActionRegistry`
5. Add tests in `tests/`

**Example with template resolution and property access:**

```python
from zebra.core.models import TaskInstance, TaskResult
from zebra.tasks.base import ExecutionContext, TaskAction

class MyAction(TaskAction):
    async def run(self, task: TaskInstance, context: ExecutionContext) -> TaskResult:
        # Access task properties
        value = task.properties.get("my_key")
        
        # Resolve templates from process properties
        resolved = context.resolve_template("{{my_var}}")
        
        # Set process properties for downstream tasks
        # Note: values must be JSON-serializable (str, int, float, bool, list, dict, None)
        context.set_process_property("output_key", result)
        
        # TaskResult.output is stored into process properties, so must also be JSON-serializable
        return TaskResult.ok(output={"result": result})
```

### ExecutionContext and Dependency Injection

The `ExecutionContext` passed to task actions provides access to the workflow engine, storage, and process state. It also includes an `extras` dict for passing non-serializable dependencies (like service instances) that shouldn't be persisted in process properties:

```python
async def run(self, task: TaskInstance, context: ExecutionContext) -> TaskResult:
    # Access engine and store
    engine = context.engine
    store = context.store
    
    # Access process properties (JSON-serializable only)
    value = context.get_process_property("my_key")
    
    # Access extras (non-serializable dependencies)
    # These are set when creating the WorkflowEngine:
    # engine = WorkflowEngine(store, registry, extras={"service": my_service})
    service = context.extras.get("service")
    
    # Resolve template variables
    resolved = context.resolve_template("{{task_id.output}}")
```

**Configuring Engine Extras:**

```python
from zebra.core.engine import WorkflowEngine

# Create engine with extras for dependency injection
engine = WorkflowEngine(
    store=store,
    action_registry=registry,
    extras={
        "llm_provider": provider,
        "custom_service": service,
    }
)

# All task actions will receive these extras in their ExecutionContext
```

### Add a New Test

1. Create test file in `tests/` directory
2. Use pytest fixtures for setup
3. Test async code with `async def test_*`
4. Run: `uv run pytest zebra-py/tests/test_file.py -v`

### Debug a Workflow

1. Check process state: `process.state`
2. Check task states: `process.tasks[task_id].state`
3. Review logs: `logger.debug()` statements throughout engine
4. Use `InMemoryStore` for simpler debugging (no DB)

## Extension Points

### Custom TaskActions

Implement the `TaskAction` base class and register with `ActionRegistry`:

```python
from zebra.core.models import TaskInstance, TaskResult
from zebra.tasks.base import ExecutionContext, TaskAction

class CustomAction(TaskAction):
    async def run(self, task: TaskInstance, context: ExecutionContext) -> TaskResult:
        # Your logic here
        return TaskResult.ok(output=result)

# Register
registry.register_action("custom_action", CustomAction)
```

### Human Tasks (Convention-Based auto:false Pattern)

Human/manual tasks use a convention-based approach with `auto: false`. No special action class is needed. The task definition's `properties.schema` contains a standard JSON Schema that defines form fields:

```yaml
get_user_input:
  name: "Get User Input"
  auto: false
  properties:
    schema:
      type: object
      title: "User Information"
      required: [name, severity]
      properties:
        name:
          type: string
          title: "Full Name"
          minLength: 2
        severity:
          type: string
          title: "Severity"
          enum: [low, medium, high, critical]
        description:
          type: string
          title: "Description"
          format: multiline
```

**How it works:**

1. Engine creates the task in READY state (does not call any action)
2. External caller uses `engine.get_pending_tasks(process_id)` to find tasks in READY state
3. External caller reads `task_def.properties["schema"]` to get JSON Schema
4. `schema_to_form(schema)` from `zebra.forms` converts it to renderable `FormSchema`
5. `coerce_form_data(schema, raw_data)` converts HTML form strings to proper types
6. `validate_form_data(schema, data)` validates against JSON Schema constraints
7. External caller submits via `engine.complete_task(task_id, TaskResult.ok(output=coerced_data))`
8. Engine stores the result in process properties as `__task_output_{task_definition_id}`
9. Downstream tasks can reference the output via template: `{{task_def_id.output}}`

**Form Utilities** (`zebra.forms` module):

| Function | Purpose |
|----------|---------|
| `schema_to_form(schema)` | JSON Schema dict -> `FormSchema` with renderable `FormField` list |
| `validate_form_data(schema, data)` | Returns list of `ValidationError` (field + message) |
| `coerce_form_data(schema, raw_data)` | Converts HTML form strings to int/float/bool/list |
| `get_routes_from_definition(task_def_id, routings)` | Extracts route names for conditional routing UI |
| `resolve_task_schema(schema, process_properties)` | Static schema dict, or resolve a `"{{reference}}"` schema to a JSON Schema generated at runtime (#179); `None` if unusable |
| `resolve_schema_templates(schema, process_properties)` | Copy of a schema with `{{…}}` filled in its `title` / `description` and each field's `title` / `description` / string `default` (#231); `resolve_template_text(text, props)` for one string |

**Supported output types:** Any JSON-serializable value (string, dict, list, etc.)

### Custom ConditionActions

Implement `ConditionAction` for routing conditions that evaluate to boolean.

### Custom Storage Backends

Implement the `StateStore` abstract base class to create custom persistence layers beyond SQLite and in-memory storage.

## Related Documentation

- **[workflows.md](workflows.md)** - Workflow Control-Flow Patterns (43 patterns mapped)
- **[README.md](README.md)** - Python usage guide and YAML definition reference
- **[../DESIGN.md](../DESIGN.md)** - Original Java architecture and design patterns

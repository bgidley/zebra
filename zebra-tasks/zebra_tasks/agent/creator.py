"""Workflow creator action - uses LLM to create new workflow definitions."""

import logging
import re

from zebra.core.models import ProcessDefinition, TaskInstance, TaskResult
from zebra.definitions.loader import load_definition_from_yaml, validate_definition
from zebra.forms import SCHEMA_REF
from zebra.tasks.base import ExecutionContext, ParameterDef, TaskAction

from zebra_tasks.agent.followup import with_previous_run
from zebra_tasks.agent.leak_guard import LeakGuard, apply_guard
from zebra_tasks.agent.project_context import with_project_context
from zebra_tasks.llm.base import LLMResponse, Message
from zebra_tasks.llm.client import get_llm

logger = logging.getLogger(__name__)

# Generated workflows embed JSON Schemas for human forms, so they are long. A slow
# model writes ~85 tokens/s, so this stays inside the 180s per-attempt LLM timeout (#188).
GENERATED_WORKFLOW_MAX_TOKENS = 12000

TRUNCATED_FINISH_REASONS = {"max_tokens", "length"}

COMPACT_RETRY_PROMPT = (
    "A previous attempt at this workflow was cut off at the output limit. Return the "
    "complete workflow as YAML only, but shorter: keep prompts brief, do not copy "
    "previous-run content or long examples into the YAML (tasks receive it at runtime "
    "via {{goal}}), and drop any task the goal does not need."
)


def extract_workflow_yaml(content: str) -> str:
    """Return the YAML from an LLM reply, removing markdown code blocks."""
    for pattern in (r"```yaml\s*(.*?)\s*```", r"```yml\s*(.*?)\s*```", r"```\s*(.*?)\s*```"):
        match = re.search(pattern, content, re.DOTALL)
        if match:
            return match.group(1).strip()
    return content.strip()


async def _generate_once(
    provider, messages: list[Message], temperature: float
) -> tuple[str, ProcessDefinition | None, str | None, bool]:
    response = await provider.complete(
        messages=messages, temperature=temperature, max_tokens=GENERATED_WORKFLOW_MAX_TOKENS
    )
    yaml_content = extract_workflow_yaml(response.content or "")
    truncated = response.finish_reason in TRUNCATED_FINISH_REASONS
    try:
        definition = load_definition_from_yaml(yaml_content)
    except Exception as e:
        return yaml_content, None, f"YAML did not load: {e}", truncated
    return yaml_content, definition, check_generated_workflow(response, definition), truncated


async def generate_workflow(
    provider, messages: list[Message], temperature: float
) -> tuple[str, ProcessDefinition | None, str | None]:
    """Ask the LLM for a workflow, check it, and give it one chance to fix it.

    A truncated reply is re-requested with an instruction to be more compact; any
    other problem is shown back to the LLM with its YAML for repair.

    Returns:
        (yaml, definition, problem) — ``problem`` is None when the workflow is valid.
    """
    yaml_content, definition, problem, truncated = await _generate_once(
        provider, messages, temperature
    )
    if problem is None:
        return yaml_content, definition, None
    if truncated:
        # Ask again without the cut-off YAML, which would only bloat the context.
        logger.warning(
            "Generated workflow truncated at max_tokens=%d", GENERATED_WORKFLOW_MAX_TOKENS
        )
        last = messages[-1]
        messages = messages[:-1] + [Message.user(f"{last.content}\n\n{COMPACT_RETRY_PROMPT}")]
    else:
        messages = messages + [
            Message.assistant(yaml_content),
            Message.user(
                f"That workflow is invalid: {problem}\nReturn the corrected workflow as YAML only."
            ),
        ]
    yaml_content, definition, problem, _ = await _generate_once(provider, messages, temperature)
    return yaml_content, definition, problem


def goal_exposure(goal: str, goal_text: str) -> tuple[list[str], list[str]]:
    """Split a writer's goal prompt into leak-guard (run_texts, goal_texts) (#237).

    ``goal_text`` is the goal after ``with_previous_run()`` and ``with_project_context()``:
    anything after the goal is the previous run's context (comment, outputs, earlier goals)
    or the project's texts (#361), which are run content.
    """
    previous = goal_text[len(goal) :] if goal_text.startswith(goal) else goal_text
    return ([previous] if previous.strip() else []), [goal]


def writer_exposure(
    context: ExecutionContext,
    run_texts: list[str],
    goal_texts: list[str],
    allow_text: str,
):
    """The ``Exposure`` a goal-time writer saves with (#229).

    The writer saw this goal and its previous run, both the goal's user's, so the
    user ids are the process's ``__user_id__``. Leak-guard hits are kept (the
    user's own words), so ``reject`` is false.
    """
    from zebra_agent.provenance import Exposure, user_ids

    return Exposure(
        run_texts=list(run_texts),
        goal_texts=[t for t in goal_texts if isinstance(t, str)],
        allow_text=allow_text,
        user_ids=user_ids([context.process.properties.get("__user_id__")]),
        reject=False,
    )


def selection_reason(context: ExecutionContext) -> dict[str, str] | None:
    """Why the selector asked for a new workflow, as it recorded it (#238).

    The process ``selection``'s first-person ``voice`` line (kind ``voice``), else its
    ``reasoning`` (kind ``reasoning``); None when it recorded neither. Never invented.
    """
    selection = context.process.properties.get("selection")
    if not isinstance(selection, dict):
        return None
    for key, kind in (("voice", "voice"), ("reasoning", "reasoning")):
        text = selection.get(key)
        if isinstance(text, str) and text.strip():
            return {"text": text.strip(), "kind": kind, "source": "selector"}
    return None


async def generate_guarded_workflow(
    provider,
    messages: list[Message],
    temperature: float,
    guard: LeakGuard | None,
) -> tuple[str, ProcessDefinition | None, str | None, dict | None]:
    """``generate_workflow``, then the leak guard (#237).

    On a hit the LLM rewrites the workflow once with the specifics listed. Hits that
    remain are kept and recorded, not rejected: this is the user's own goal, and a
    goal must not fail over its own words.

    Returns:
        (yaml, definition, problem, leak_record) — ``leak_record`` is None without hits.
    """
    yaml_content, definition, problem = await generate_workflow(provider, messages, temperature)
    if problem:
        return yaml_content, definition, problem, None
    rewritten: dict[str, ProcessDefinition] = {}

    async def regenerate(instruction: str) -> tuple[str | None, str | None]:
        retry = messages + [Message.assistant(yaml_content), Message.user(instruction)]
        new_yaml, new_definition, new_problem = await generate_workflow(
            provider, retry, temperature
        )
        if new_problem:
            return None, new_problem
        rewritten[new_yaml] = new_definition
        return new_yaml, None

    final_yaml, problem, record = await apply_guard(guard, yaml_content, regenerate, reject=False)
    if problem:
        return yaml_content, None, problem, record
    return final_yaml, rewritten.get(final_yaml, definition), None, record


def check_generated_workflow(response: LLMResponse, definition: ProcessDefinition) -> str | None:
    """Return an error if a generated workflow is truncated or structurally broken.

    A truncated YAML response can still parse (e.g. the ``routings`` block is
    cut off), yielding a definition whose first task has no outbound routes —
    the process then completes after one task. Catch that before it runs.
    """
    if response.finish_reason in TRUNCATED_FINISH_REASONS:
        return "LLM output was truncated (hit max_tokens)"
    errors = validate_definition(definition)
    # llm_call never sets next_route, so a route_name routing from it can never fire.
    for routing in definition.routings:
        source = definition.tasks.get(routing.source_task_id)
        if routing.condition == "route_name" and source and source.action == "llm_call":
            errors.append(
                f"Routing from '{routing.source_task_id}' uses condition route_name, "
                "but llm_call tasks never choose a route"
            )
    # A runtime-built form schema must be a single {{reference}} (#179).
    for task_id, task_def in definition.tasks.items():
        schema = task_def.properties.get("schema")
        if isinstance(schema, str) and not SCHEMA_REF.match(schema):
            errors.append(
                f"Task '{task_id}' schema must be a JSON Schema object or a "
                "single {{reference}} to one"
            )
    # Commons plumbing (adopt, supervised run, judge) runs only in its own system
    # workflows; a generated workflow naming it could adopt or run unapproved (#230).
    from zebra_tasks.agent.definition_actions import describe
    from zebra_tasks.commons.guard import internal_actions_used

    for defined in internal_actions_used(definition):
        errors.append(
            f"{describe(defined)} uses '{defined.action}', which only the Commons "
            "system workflows may run"
        )
    if errors:
        return "; ".join(errors)
    return None


class WorkflowCreatorAction(TaskAction):
    """
    Use LLM to create a new workflow definition in YAML format.

    Properties:
        goal: The user's goal that the workflow should achieve
        suggested_name: Suggested name for the workflow (optional)
        existing_workflows: List of existing workflow summaries for reference (optional)
        model: LLM model name (optional)

    Output:
        Dictionary with 'yaml' (string) and 'name' (string)
    """

    # #245: writes outside this run; judged at runtime, refused by strict gym
    reversibility_hint = "context_dependent"

    description = "Use LLM to create a new workflow definition in YAML format."

    inputs = [
        ParameterDef(
            name="goal",
            type="string",
            description="The user's goal that the workflow should achieve",
            required=True,
        ),
        ParameterDef(
            name="suggested_name",
            type="string",
            description="Suggested name for the workflow",
            required=False,
        ),
        ParameterDef(
            name="existing_workflows",
            type="list",
            description="List of existing workflow summaries for reference",
            required=False,
        ),
        ParameterDef(
            name="model",
            type="string",
            description="LLM model name",
            required=False,
        ),
        ParameterDef(
            name="output_key",
            type="string",
            description="Process property key to store the creation result",
            required=False,
            default="created_workflow",
        ),
    ]

    outputs = [
        ParameterDef(
            name="yaml",
            type="string",
            description="The generated workflow YAML",
            required=True,
        ),
        ParameterDef(
            name="name",
            type="string",
            description="Name of the created workflow",
            required=True,
        ),
        ParameterDef(
            name="definition_id",
            type="string",
            description="ID of the workflow definition",
            required=True,
        ),
    ]

    # Split into header + footer; the Available Actions section is injected
    # dynamically at runtime from the action registry so new actions registered
    # as entry points are automatically visible without editing this file.
    _PROMPT_HEADER = """You are a workflow designer for the Zebra workflow engine.
Create workflow definitions in YAML format.

## Workflow Structure

```yaml
name: "Topic Briefing"
description: "Research a topic on the web and write a short briefing"
tags: ["research", "summary"]
version: 1
first_task: search
result_key: briefing   # output_key of the task whose value is the main result

tasks:
  search:
    name: "Search the Web"
    action: kagi_search
    auto: true
    properties:
      query: "{{goal}}"
      limit: 5
      output_key: search_results

  write_briefing:
    name: "Write Briefing"
    action: llm_call
    auto: true
    properties:
      system_prompt: "You write concise, well-sourced briefings in markdown."
      prompt: |
        Goal: {{goal}}

        Search results:
        {{search_results}}

        Write a one-page briefing that answers the goal, citing URLs.
      output_key: briefing

routings:
  - from: search
    to: write_briefing
```

## Data Flow

- `{{goal}}` is the user's goal text.
- A task's `output_key` names the process property holding the action's main
  value. Later tasks read it with `{{output_key}}`. The main value is
  `llm_call`'s response text (or the parsed object with `response_format: json`),
  the result list for searches, file content for `file_read`, and so on.
- Every task's full result — the fields listed under "Outputs" below — is stored
  as `__task_output_<task_id>`. Read one field with
  `{{__task_output_<task_id>.<field>}}` (e.g. `{{__task_output_search.total}}`).
  If the main value is itself an object, `{{output_key.field}}` also works.
- Human tasks ignore `output_key`: read their form fields with
  `{{__task_output_<task_id>.<field>}}`, or the whole form with `{{<task_id>.output}}`.
- When the user continues an earlier run, `{{prior_outputs.<output_key>}}` is that
  run's value of `<output_key>` (empty otherwise), so a refinement can reuse work
  instead of redoing it. An input can bind to it: under `inputs.properties`,
  `prior_brief: {type: string, from_prior: research_brief}`.

## Routing

- Routings run when the `from` task completes. Serial routings (the default)
  stop at the first one that fires: two plain routings from one task go to the
  first `to` only.
- Use `parallel: true` on each routing to run branches at the same time, and
  `synchronized: true` on the task where they meet so it waits for all of them.
- `condition: route_name` routings fire only when the task picks that route
  `name`. Only human tasks (auto: false) can pick a route: each route name is
  shown to the user as a button. Never put `route_name` routings after an
  automated task such as `llm_call`; they will never fire and the workflow fails.
- `route_name` is the only condition. Expressions such as `x.status == 'ok'` are not
  supported and the workflow is refused; let the next task handle each case instead.
- A task with no outgoing routings ends the workflow.

"""

    _PROMPT_FOOTER = """
## Model tiers for llm_call
The optional `model` property on any `llm_call` task accepts these tiers:
- "low" — fastest and cheapest, good for simple extraction or classification
- "medium" — balanced quality and speed (default if omitted)
- "high" — more capable, for complex reasoning or creative writing
- "max" — the best available, only for the hardest tasks
Only set `model` when a task has clearly different requirements from the default.

## Human input task (auto: false) — Pause for user input via a web form
Set `auto: false` on the task (no action field). Define form fields in
`properties.schema` using standard JSON Schema. The engine pauses the workflow
and the web UI renders a form for the user to fill in.

Supported field types:
- `type: string` — text input; add `format: multiline` for textarea, `enum: [...]` for dropdown
- `type: boolean` — checkbox
- `type: integer` or `type: number` — number input
- `type: string` + `format: email` — email input

Use `required: [field1, field2]`, `minLength`, `maxLength`, `minimum`, `maximum`, `description`.

Example:
```yaml
  get_input:
    name: "Get User Input"
    auto: false
    properties:
      schema:
        type: object
        title: "Provide Information"
        required: [description]
        properties:
          description:
            type: string
            title: "Description"
            format: multiline
            minLength: 10
          priority:
            type: string
            title: "Priority"
            enum: [low, medium, high]
            default: medium
```

For yes/no (or any multi-way) decisions, give the human task `route_name`
routings. Each routing `name` becomes a button on the form; the button the user
clicks decides the route. Do not add a form field for the decision itself:
```yaml
routings:
  - from: review
    to: approved_task
    condition: route_name
    name: "yes"
  - from: review
    to: rejected_task
    condition: route_name
    name: "no"
```

### Generated forms (follow-up questions)
When the questions to ask depend on earlier answers, let an `llm_call` with
`response_format: json` write the form, and set the human task's `schema` to a
reference to it: `schema: "{{output_key}}"`. The form then has one field per
question. Never put questions in a description with a single "answer by number"
field. The LLM must return a JSON Schema object: `title`, a markdown
`description` (e.g. what it has understood so far), `required`, and
`properties`, one string field per question with `title` = the question and
`description` = why it matters. If the reference does not resolve to a schema
the user gets a single free-text field.
```yaml
  prepare_followups:
    name: "Prepare Follow-up Questions"
    action: llm_call
    auto: true
    properties:
      response_format: json
      prompt: |
        Answers so far: {{first_form.output}}
        Return ONLY a JSON Schema object for a form with at most 6 follow-up
        questions: {"type": "object", "title": "...", "description": "...",
        "required": ["q1"], "properties": {"q1": {"type": "string",
        "title": "<question>", "description": "<why it matters>",
        "format": "multiline"}}}
      output_key: followup_form

  followups:
    name: "Follow-up Questions"
    auto: false
    properties:
      schema: "{{followup_form}}"
```
Later tasks read the answers with `{{followups.output}}`.

## Guidelines

1. Use descriptive task IDs (e.g., "analyze", "generate", "refine", "review")
2. Always include description and tags for discoverability
3. Use {{goal}} to reference the user's input
4. Chain tasks through `output_key` values as described in "Data Flow"
5. Keep workflows focused - do one thing well
6. For multi-step workflows, use routings to connect tasks; every task except
   `first_task` must be the `to` of at least one routing
7. Use human input tasks (auto: false) when the workflow needs information from
   the user, a review/approval step, or any decision that should not be automated
8. Prefer human input tasks over llm_call when the user should provide or verify
   the data themselves (e.g., describing a bug, reviewing a plan, approving output)
9. Always set `result_key` to the output_key of the final task that produces the
   main human-readable result (the answer, recommendation, plan, etc.). This is
   what the UI displays as the workflow output — it should be a clear, readable
   string (markdown is fine), not a raw dict or intermediate value.
10. Only use actions that change things outside the workflow (file_write,
    file_move, file_copy, file_delete, python_exec, notifications, http_request) when the goal
    explicitly asks for that effect. Put a human review task before any step
    that deletes, overwrites or sends something.
11. Never copy names, companies, emails, numbers or text from the goal or a
    previous run into the YAML. Write a reusable workflow: tasks receive the
    specifics at runtime via {{goal}} or an earlier task's output.

## Output

Return ONLY valid YAML, no explanations or markdown code blocks."""

    async def run(self, task: TaskInstance, context: ExecutionContext) -> TaskResult:
        """Execute workflow creation."""
        goal = task.properties.get("goal")
        if not goal:
            return TaskResult.fail("No goal provided")

        # Resolve template variables
        if isinstance(goal, str) and "{{" in goal:
            goal = context.resolve_template(goal)

        suggested_name = task.properties.get("suggested_name")
        if isinstance(suggested_name, str) and "{{" in suggested_name:
            suggested_name = context.resolve_template(suggested_name)
            # Handle empty string after resolution
            if not suggested_name:
                suggested_name = None

        existing_workflows = task.properties.get("existing_workflows", [])
        if isinstance(existing_workflows, str) and "{{" in existing_workflows:
            import ast
            import json

            resolved = context.resolve_template(existing_workflows)
            try:
                existing_workflows = json.loads(resolved)
            except json.JSONDecodeError:
                try:
                    existing_workflows = ast.literal_eval(resolved)
                except (ValueError, SyntaxError):
                    existing_workflows = []

        # Get LLM provider
        model = task.properties.get("model")

        try:
            provider = get_llm(model, context)
        except Exception as e:
            return TaskResult.fail(f"Failed to get LLM provider: {e}")

        # Emit progress event: creating workflow
        callback = context.extras.get("__progress_callback__")
        if callback:
            await callback("creating_workflow", {"suggested_name": suggested_name})

        # Build prompt (F116: previous run context for follow-up goals; #361: project)
        props = context.process.properties
        goal_text = with_project_context(with_previous_run(goal, props), props)
        prompt = f"Create a workflow for this goal: {goal_text}\n"

        if suggested_name:
            prompt += f"\nSuggested workflow name: {suggested_name}\n"

        library_section = ""
        if existing_workflows:
            library_section = "\nExisting workflows for reference (use similar patterns):\n"
            for w in existing_workflows[:5]:  # Limit to 5 examples
                if isinstance(w, dict):
                    name = w.get("name", "Unknown")
                    desc = w.get("description", "")
                    library_section += f"- {name}: {desc}\n"
                else:
                    library_section += f"- {w}\n"
        prompt += library_section

        try:
            actions_section = context.engine.actions.format_for_prompt(user_facing_only=True)
            system_prompt = self._PROMPT_HEADER + actions_section + self._PROMPT_FOOTER
            messages = [Message.system(system_prompt), Message.user(prompt)]
            run_texts, goal_texts = goal_exposure(goal, goal_text)
            guard_goals = goal_texts + [suggested_name or ""]
            guard_allow = system_prompt + library_section
            guard = LeakGuard(run_texts=run_texts, goal_texts=guard_goals, allow_text=guard_allow)
            # Structured output; creativity lives in the workflow's own tasks
            yaml_content, definition, problem, leak = await generate_guarded_workflow(
                provider, messages, temperature=0.3, guard=guard
            )
            if problem:
                return TaskResult.fail(f"Generated invalid workflow: {problem}")

            # Add workflow to library if available (via context.extras - engine-level injection)
            library = context.extras.get("__workflow_library__")
            if library is not None:
                try:
                    library.add_workflow(
                        yaml_content,
                        llm_defined=True,
                        writer="creator",
                        exposure=writer_exposure(context, run_texts, guard_goals, guard_allow),
                        reason=selection_reason(context),
                        leak=leak,
                    )
                except Exception as e:
                    # Log but don't fail - workflow is still valid
                    logger.warning("Could not save created workflow: %s", e)

            # Emit progress event: workflow created/selected
            if callback:
                await callback(
                    "workflow_selected",
                    {
                        "workflow_name": definition.name,
                        "reasoning": f"Created new workflow: {definition.name}",
                        "created_new": True,
                    },
                )

            # Store creation result and set workflow_name for downstream tasks
            output_key = task.properties.get("output_key", "created_workflow")
            output_data = {
                "yaml": yaml_content,
                "name": definition.name,
                "definition_id": definition.id,
            }
            if leak:
                output_data["leak_guard"] = leak
            context.set_process_property(output_key, output_data)

            # Set workflow_name for the execute step
            context.set_process_property("workflow_name", definition.name)
            context.set_process_property("created_new", True)

            return TaskResult.ok(output=output_data)

        except Exception as e:
            return TaskResult.fail(f"Workflow creation failed: {e}")

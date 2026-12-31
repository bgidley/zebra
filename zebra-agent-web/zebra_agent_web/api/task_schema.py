"""What a human task shows: its form's JSON Schema, and what earlier tasks produced."""

from __future__ import annotations

from typing import Any

from zebra.core.models import ProcessDefinition, TaskDefinition
from zebra.forms import resolve_schema_templates, resolve_task_schema


def task_schema(task_def: TaskDefinition, process_properties: dict[str, Any]) -> dict[str, Any]:
    """The task's schema with its templates filled in from the process.

    Resolves a runtime ``{{reference}}`` schema (#179), falls back to a single
    response field when there is none, and resolves ``{{template}}`` titles,
    descriptions and defaults.
    """
    schema = resolve_task_schema(task_def.properties.get("schema"), process_properties)
    return resolve_schema_templates(schema or _fallback_schema(task_def.name), process_properties)


def _fallback_schema(task_name: str) -> dict[str, Any]:
    """One free-text response field, for tasks without a JSON Schema definition."""
    return {
        "type": "object",
        "title": task_name,
        "required": ["response"],
        "properties": {
            "response": {
                "type": "string",
                "title": "Response",
                "format": "multiline",
            },
        },
    }


def prior_outputs(
    definition: ProcessDefinition, task_def: TaskDefinition, process_properties: dict[str, Any]
) -> dict[str, Any]:
    """What earlier tasks produced, by task name, for a person to read before answering.

    Empty for a task whose form already shows what matters (``show_prior_outputs:
    false``, #215).
    """
    if task_def.properties.get("show_prior_outputs", True) is False:
        return {}
    outputs: dict[str, Any] = {}
    for key, value in process_properties.items():
        if not key.startswith("__task_output_"):
            continue
        source_id = key[len("__task_output_") :]
        source = definition.tasks.get(source_id)
        # LLM actions wrap their text in "response"
        if isinstance(value, dict) and "response" in value:
            value = value["response"]
        # A generated form schema (#179) is rendered as the form, not shown raw
        if isinstance(value, dict) and isinstance(value.get("properties"), dict):
            continue
        outputs[source.name if source else source_id] = value
    return outputs

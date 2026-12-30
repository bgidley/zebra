"""The JSON Schema a human task's form is rendered from and validated against."""

from __future__ import annotations

from typing import Any

from zebra.core.models import TaskDefinition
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

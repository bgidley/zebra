"""What a human task asks, so tasks asking the same thing can be answered together (#372)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from zebra.core.models import ProcessDefinition, TaskDefinition
from zebra.forms import get_routes_from_definition

from zebra_agent_web.api.task_schema import task_schema


@dataclass(frozen=True)
class Question:
    """A human task's form, split into what it shows and what it asks.

    ``key`` is equal for two tasks when one answer means the same for both: same
    workflow and task, same editable fields with the same choices and prefilled
    values, same routes. Read-only fields are what differs, so they are left out.
    """

    key: str
    task_id: str
    schema: dict[str, Any]
    routes: tuple[str, ...]

    @property
    def editable_schema(self) -> dict[str, Any]:
        """The schema with only the fields a person fills in."""
        fields = {n: p for n, p in self._fields().items() if not p.get("readOnly")}
        return {
            **self.schema,
            "properties": fields,
            "required": [n for n in self.schema.get("required", []) if n in fields],
        }

    @property
    def read_only(self) -> dict[str, Any]:
        """The read-only fields, by name."""
        return {n: p for n, p in self._fields().items() if p.get("readOnly")}

    def _fields(self) -> dict[str, Any]:
        return self.schema.get("properties", {})


def question_for(
    definition: ProcessDefinition, task_def: TaskDefinition, process_properties: dict[str, Any]
) -> Question:
    """The question *task_def* asks on a process with these properties."""
    routes = tuple(
        get_routes_from_definition(
            task_def.id,
            [
                {"from": r.source_task_id, "condition": r.condition, "name": r.name}
                for r in definition.routings
            ],
        )
    )
    question = Question("", task_def.id, task_schema(task_def, process_properties), routes)
    editable = question.editable_schema
    asked = [
        definition.name,
        task_def.id,
        list(editable["properties"].items()),
        sorted(editable["required"]),
        routes,
    ]
    digest = hashlib.sha256(json.dumps(asked, sort_keys=True, default=str).encode()).hexdigest()
    return Question(digest[:16], task_def.id, question.schema, routes)

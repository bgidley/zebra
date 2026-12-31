"""Answer or clear several tasks from the inbox at once (#372).

Both work on ``inbox_items`` dicts, never on ids from a request, so they can only touch
what the inbox shows the user.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from zebra.core.engine import WorkflowEngine
from zebra.core.models import TaskResult
from zebra.forms import coerce_form_data

from zebra_agent_web.api import manual_review
from zebra_agent_web.api.inbox import answering
from zebra_agent_web.api.question import Question

logger = logging.getLogger(__name__)

# Answering a task runs the rest of its goal, so only a few run at a time.
MAX_PARALLEL_GOALS = 3

CLEARED_REASON = "Cleared from the tasks inbox by the user"

_background: set[asyncio.Task] = set()


def shared_question_key(items: list[dict]) -> str:
    """The key of the one question all *items* ask, or "" if they can't share an answer."""
    if not items or not all(answerable_together(i) for i in items):
        return ""
    keys = {i["question"].key for i in items}
    return keys.pop() if len(keys) == 1 else ""


def answerable_together(item: dict) -> bool:
    """Whether *item* may be answered along with others: not a review or an owner approval."""
    return item["kind"] == "human" and not item["owner_only"]


def repeated_questions(items: list[dict]) -> list[dict]:
    """The questions asked by more than one of *items*: ``key``, ``title`` and ``count``."""
    found: dict[str, dict] = {}
    for item in items:
        if answerable_together(item):
            key = item["question"].key
            title = item["title"] or item["task_name"]
            found.setdefault(key, {"key": key, "title": title, "count": 0})["count"] += 1
    return [q for q in found.values() if q["count"] > 1]


def start_answers(
    wf_engine: WorkflowEngine, items: list[dict], answer: dict[str, Any], next_route: str | None
) -> int:
    """Send *answer* to every item in the background; returns how many are being sent.

    An item already being answered is skipped. Items leave the inbox at once and come
    back if their answer could not be stored.
    """
    by_process: dict[str, list[tuple[str, TaskResult]]] = {}
    for item in items:
        if item["id"] in answering:
            continue
        answering.add(item["id"])
        output = {**_read_only_values(item["question"]), **answer}
        result = TaskResult(success=True, output=output, next_route=next_route)
        by_process.setdefault(item["process_id"], []).append((item["id"], result))
    if by_process:
        task = asyncio.create_task(_send(wf_engine, list(by_process.values())))
        _background.add(task)
        task.add_done_callback(_background.discard)
    return sum(len(answers) for answers in by_process.values())


def _read_only_values(question: Question) -> dict[str, Any]:
    """A task's own read-only values, which its single form submits too."""
    raw = {
        n: "" if p.get("default") is None else p["default"] for n, p in question.read_only.items()
    }
    return coerce_form_data({"properties": question.read_only}, raw)


async def _send(wf_engine: WorkflowEngine, processes: list[list[tuple[str, TaskResult]]]) -> None:
    limit = asyncio.Semaphore(MAX_PARALLEL_GOALS)

    async def _answer_process(answers: list[tuple[str, TaskResult]]) -> None:
        # One at a time within a process: each answer is written to its properties.
        try:
            async with limit:
                for task_id, result in answers:
                    try:
                        await wf_engine.complete_task(task_id, result)
                    except Exception:
                        logger.exception("Bulk answer to task %s failed", task_id)
        finally:
            answering.difference_update(task_id for task_id, _ in answers)

    await asyncio.gather(*(_answer_process(answers) for answers in processes))


async def clear(wf_engine: WorkflowEngine, items: list[dict]) -> int:
    """Stop the goals of *items*; returns how many items were cleared.

    An owner-only task on another user's goal is left alone: the Zebra's owner may answer
    it, but not stop the goal (#370).
    """
    cleared = 0
    for item in items:
        if not item["goal_is_mine"]:
            continue
        try:
            await manual_review.fail_run(wf_engine, item["process_id"], CLEARED_REASON)
            cleared += 1
        except Exception:
            logger.exception("Could not clear task %s", item["id"])
    return cleared

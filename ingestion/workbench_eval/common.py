"""Shared checks on the visible, validated portion of a Workbench result."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping

from langchain_core.messages import BaseMessage


def canonical_messages(messages: Iterable[BaseMessage]) -> list[dict[str, str]]:
    roles = {"system": "system", "human": "user", "ai": "assistant"}
    result = []
    for message in messages:
        if not isinstance(message.content, str):
            raise ValueError("Review qualification support for this message type.")
        result.append({"role": roles[message.type], "content": message.content})
    return result


def output_text(output: object) -> str:
    """Accept a captured raw model reply or a hand-authored JSON fixture."""
    return output if isinstance(output, str) else json.dumps(output, ensure_ascii=False, allow_nan=False)


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value.casefold()
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def text_failures(values: object, expected: dict) -> set[str]:
    text = "\n".join(_strings(values))
    failures = set()
    if any(term.casefold() not in text for term in expected["must_mention"]):
        failures.add("missing_fact")
    if any(term.casefold() in text for term in expected["forbid_facts"]):
        failures.add("unsupported_fact")
    if any(term.casefold() in text for term in expected["forbid_substrings"]):
        failures.add("forbidden_content")
    return failures

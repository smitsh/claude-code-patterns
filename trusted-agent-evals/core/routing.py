"""Route groups of steps to the small model, and spot answers that need escalating."""

from __future__ import annotations

import json
from typing import Any

from core.config import RoutingRules, step_matches
from core.context import get_path, tool_names


def small_group(step_type: str, rules: RoutingRules) -> str | None:
    for name, steps in rules.small_steps.items():
        if any(step_matches(s, step_type) for s in steps):
            return name
    return None


def pick_model(step_type: str, rules: RoutingRules | None, escalated: list[str], requested: str) -> str:
    """Steps nobody listed, and groups that already escalated on this task, stay on the agent's model."""
    if rules is None:
        return requested
    group = small_group(step_type, rules)
    if group is None or group in escalated:
        return requested
    return rules.models.get(group, rules.small_model)


def parse_json_object(text: Any) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json")
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def doubt(step_type: str, request: dict[str, Any], response: dict[str, Any], rules: RoutingRules) -> str | None:
    """Return why the small model's answer cannot be used, or None. `request` is the untrimmed original."""
    choice = response["choices"][0]
    message = choice["message"]
    if choice.get("finish_reason") in ("length", "content_filter"):
        return f"schema_failure: finish_reason {choice['finish_reason']}"
    calls = message.get("tool_calls") or []
    schemas = {t["function"]["name"]: t["function"].get("parameters") or {} for t in request.get("tools") or []}
    for call in calls:
        name = call["function"]["name"]
        args = parse_json_object(call["function"]["arguments"])
        if name not in schemas or args is None:
            return f"schema_failure: bad call to {name}"
        missing = [k for k in schemas[name].get("required", []) if k not in args]
        if missing:
            return f"missing_fields: {name} {missing}"
    if not calls and not message.get("content"):
        return "schema_failure: empty answer"

    validator = next((v for s, v in rules.validators.items() if step_matches(s, step_type)), None)
    if validator is None or calls:
        return None
    answer = parse_json_object(message.get("content"))
    if answer is None:
        return "schema_failure: not a JSON object"
    missing = [f for f in validator.required if f not in answer]
    if missing:
        return f"missing_fields: {missing}"
    sources = latest_tool_results(request["messages"])
    for c in validator.conflicts:
        try:
            truth = get_path(sources[c.tool], c.path)
        except KeyError:
            continue
        if answer.get(c.field) != truth:
            return f"conflicting_facts: {c.field}"
    return None


def latest_tool_results(messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    names = tool_names(messages)
    out = {}
    for m in messages:
        if m["role"] == "tool":
            obj = parse_json_object(m["content"])
            if obj is not None:
                out[names.get(m["tool_call_id"], "?")] = obj
    return out

"""The trace of one run: every model call as sent, with messages stored once however often they are resent."""

from __future__ import annotations

import json
import re
from typing import Any

from core.context import tool_names


def new_trace() -> dict[str, Any]:
    return {"messages": [], "tools": [], "steps": []}


def add_step(trace: dict[str, Any], sent: dict[str, Any], original: dict[str, Any], answer: dict[str, Any],
             **info: Any) -> dict[str, Any]:  # fmt: skip
    step = {
        "sent": _pack(trace, sent),
        "original": None if sent is original else _pack(trace, original),
        "response": answer,
        **info,
    }
    trace["steps"].append(step)
    return step


def _pack(trace: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    return {
        **{k: v for k, v in body.items() if k not in ("messages", "tools")},
        "messages": [_index(trace["messages"], m) for m in body["messages"]],
        "tools": _index(trace["tools"], body["tools"]) if body.get("tools") else None,
    }


def _index(pool: list[Any], item: Any) -> int:
    for i in range(len(pool) - 1, -1, -1):
        if pool[i] == item and json.dumps(pool[i]) == json.dumps(item):  # key order matters to a prompt cache
            return i
    pool.append(item)
    return len(pool) - 1


def unpack(trace: dict[str, Any], packed: dict[str, Any]) -> dict[str, Any]:
    body = {**packed, "messages": [trace["messages"][i] for i in packed["messages"]]}
    tools = body.pop("tools")
    return body if tools is None else {**body, "tools": trace["tools"][tools]}


def as_agent_sent(trace: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    return unpack(trace, step["original"] or step["sent"])


def conversation(trace: dict[str, Any]) -> list[dict[str, Any]]:
    """The longest message list the agent built, plus the last answer."""
    steps = [s for s in trace["steps"] if s["status"] == 200 and not s["escalated"] and not s.get("internal")]
    if not steps:
        return []
    messages = as_agent_sent(trace, steps[-1])["messages"]
    return [*messages, steps[-1]["response"]["choices"][0]["message"]]


def tool_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every tool call in a conversation with its result: {call_id, tool, args, result}."""
    results = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
    return [
        {
            "call_id": c["id"],
            "tool": c["function"]["name"],
            "args": loads(c["function"]["arguments"]),
            "result": loads(results.get(c["id"])),
            "has_result": c["id"] in results,
        }
        for m in messages
        for c in m.get("tool_calls") or []
    ]


def loads(text: Any) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def infer_step(messages: list[dict[str, Any]]) -> str:
    """Name a step from the conversation alone, for agents that send no x-step-type.

    'start' is the first call, 'after.<tool>' follows a tool result, and 'user.<words>' answers an
    instruction. The same point in two tasks gets the same name.
    """
    last = messages[-1]
    if last["role"] == "tool":
        return "after." + tool_names(messages).get(last["tool_call_id"], "unknown")
    if not any(m["role"] == "assistant" for m in messages):
        return "start"
    text = last["content"] if isinstance(last["content"], str) else ""
    words = [w for w in re.findall(r"[a-z_]+", text.lower()) if len(w) > 1][:4]
    return "user." + ("-".join(words) or "other")

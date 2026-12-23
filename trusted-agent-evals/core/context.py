"""Context rules: stable prefix, trimmed tool results, compaction that pays for itself.

Every function returns new messages; the caller's request is never mutated, because it is what the
gateway forwards if anything here fails.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from typing import Any

from core.config import Compaction, ContextRules, Prices, step_matches

Message = dict[str, Any]


def estimate_tokens(value: Any) -> int:
    return len(value if isinstance(value, str) else json.dumps(value)) // 4


def tool_names(messages: list[Message]) -> dict[str, str]:
    """tool_call_id -> tool name."""
    return {call["id"]: call["function"]["name"] for m in messages for call in (m.get("tool_calls") or [])}


# Rule 1 ---------------------------------------------------------------------------------------


def split_system(text: str, rules: ContextRules) -> tuple[str, list[str]]:
    """Return (stable text with sections in a fixed order, volatile lines)."""
    sections = []
    for tag in rules.section_order:
        match = re.search(rf"<{re.escape(tag)}\b.*?</{re.escape(tag)}>", text, re.S)
        if match:
            sections.append(match.group(0))
            text = text[: match.start()] + text[match.end() :]
    # Volatile lines are looked for outside the fixed sections, so policy wording cannot be moved.
    patterns = [re.compile(p) for p in rules.volatile_patterns]
    kept, volatile = [], []
    for line in text.splitlines():
        (volatile if any(p.search(line) for p in patterns) else kept).append(line)
    rest = "\n".join(kept).strip()
    return "\n\n".join([*sections, *([rest] if rest else [])]), volatile


def stabilise(body: dict[str, Any], rules: ContextRules) -> dict[str, Any]:
    messages: list[Message] = []
    volatile: list[str] = []
    for m in body["messages"]:
        if m["role"] == "system" and isinstance(m["content"], str):
            text, moved = split_system(m["content"], rules)
            volatile += moved
            m = {**m, "content": text}
        messages.append(m)
    if volatile:
        tail = "<request_context>\n" + "\n".join(volatile) + "\n</request_context>"
        last = messages[-1]
        # Joined to a trailing user message: some chat templates reject two user turns in a row.
        if last["role"] == "user" and isinstance(last["content"], str):
            messages[-1] = {**last, "content": last["content"] + "\n\n" + tail}
        else:
            messages.append({"role": "user", "content": tail})
    out = {**body, "messages": messages}
    if rules.sort_tools:
        if body.get("tools"):
            out["tools"] = [_sorted_keys(t) for t in sorted(body["tools"], key=lambda t: t["function"]["name"])]
        out["messages"] = [canonical(m) if m["role"] == "tool" else m for m in messages]
    return out


def _sorted_keys(obj: Any) -> Any:
    return json.loads(json.dumps(obj, sort_keys=True))


def canonical(m: Message) -> Message:
    """A JSON tool result with its keys in a fixed order; anything else unchanged."""
    try:
        return {**m, "content": json.dumps(json.loads(m["content"]), sort_keys=True)}
    except (TypeError, ValueError):
        return m


def lost_instructions(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """System-prompt lines that a rewrite dropped. Anything here means the rewrite must not be sent."""
    kept = "\n".join(m["content"] for m in after["messages"] if isinstance(m.get("content"), str))
    kept_lines = {line.strip() for line in kept.splitlines()}
    return [
        line
        for m in before["messages"]
        if m["role"] == "system" and isinstance(m["content"], str)
        for line in m["content"].splitlines()
        if line.strip() and line.strip() not in kept_lines
    ]


def prompt_hash(body: dict[str, Any], rules: ContextRules) -> str:
    """Identifies the instructions and tools a config was proven with. Digits are ignored."""
    system = [
        split_system(m["content"], rules)[0]
        for m in body["messages"]
        if m["role"] == "system" and isinstance(m["content"], str)
    ]
    tools = sorted(json.dumps(t, sort_keys=True) for t in body.get("tools") or [])
    return hashlib.sha256(re.sub(r"\d+", "#", json.dumps([system, tools])).encode()).hexdigest()[:16]


# Rule 2 ---------------------------------------------------------------------------------------


def get_path(obj: Any, path: str) -> Any:
    """Read 'a.b' from nested dicts. Raises KeyError when absent."""
    for part in path.split("."):
        if not isinstance(obj, dict):
            raise KeyError(path)
        obj = obj[part]
    return obj


def project(obj: dict[str, Any], paths: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for path in paths:
        try:
            value = get_path(obj, path)
        except KeyError:
            continue
        *parents, leaf = path.split(".")
        node = out
        for p in parents:
            node = node.setdefault(p, {})
        node[leaf] = value
    return out


def trim_tools(messages: list[Message], rules: ContextRules, keep: Callable[[Any], str]) -> list[Message]:
    """`keep` stores an original and returns its reference."""
    names = tool_names(messages)
    out = []
    for m in messages:
        fields = rules.tool_fields.get(names.get(m.get("tool_call_id", ""), "")) if m["role"] == "tool" else None
        out.append(_trim(m, fields, keep) if fields else m)
    return out


def _trim(m: Message, fields: list[str], keep: Callable[[Any], str]) -> Message:
    try:
        obj = json.loads(m["content"])
    except (TypeError, ValueError):
        return m
    if not isinstance(obj, dict):
        return m
    cut = project(obj, fields)
    if not cut:  # an error payload or a changed schema: the model should see all of it
        return m
    cut["_trimmed"] = {"ref": keep(m["content"]), "omitted": sorted(set(obj) - set(cut))}
    text = json.dumps(cut)
    return {**m, "content": text} if len(text) < len(m["content"]) else m


# Rule 3 ---------------------------------------------------------------------------------------


def compaction_pays(removed: int, suffix: int, prefix: int, warm_tokens: int, calls_left: int, prices: Prices) -> bool:
    """Compare what compaction saves with the cached prefix it throws away.

    removed: tokens cut. suffix: tokens that stay but sit after the first cut. prefix: tokens before
    it. warm_tokens: how much of this conversation the target model has already cached.
    """
    warm_removed_and_suffix = max(0, min(warm_tokens - prefix, removed + suffix))
    cold = removed + suffix - warm_removed_and_suffix
    keep_now = warm_removed_and_suffix * prices.cached + cold * prices.uncached
    compact_now = suffix * prices.uncached
    later_saving = removed * prices.cached * max(0, calls_left - 1)
    return keep_now + later_saving > compact_now


def compact(
    messages: list[Message],
    rule: Compaction,
    step_type: str,
    already: list[str],
    warm_tokens: int,
    calls_done: int,
    prices: Prices,
    keep: Callable[[Any], str],
) -> tuple[list[Message], list[str]]:
    """Return (messages, ids of compacted tool calls). Once compacted, a result stays compacted."""
    if rule.steps and not any(step_matches(s, step_type) for s in rule.steps):
        return messages, already
    names = tool_names(messages)

    def stub(m: Message) -> Message:
        ref = keep(m["content"])
        text = json.dumps({"_compacted": {"tool": names.get(m["tool_call_id"], "?"), "ref": ref}})
        return {**m, "content": text}

    done = set(already)
    messages = [stub(m) if m["role"] == "tool" and m["tool_call_id"] in done else m for m in messages]
    new: dict[int, Message] = {}
    later_answers = 0
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        later_answers += m["role"] == "assistant"
        if m["role"] == "tool" and m["tool_call_id"] not in done and later_answers >= rule.after_calls:
            s = stub(m)
            if len(s["content"]) < len(m["content"]):
                new[i] = s
    if not new:
        return messages, already
    sizes = [estimate_tokens(m) for m in messages]
    first = min(new)
    removed = sum(sizes[i] - estimate_tokens(s) for i, s in new.items())
    calls_left = max(1, rule.expected_calls_per_task - calls_done)
    if not compaction_pays(removed, sum(sizes[first:]) - removed, sum(sizes[:first]), warm_tokens, calls_left, prices):
        return messages, already
    return (
        [new.get(i, m) for i, m in enumerate(messages)],
        [*already, *(messages[i]["tool_call_id"] for i in sorted(new))],
    )

"""Where a replayed agent gets its tools and its model. Nothing here can reach a live system."""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any

from core.engine import Engine, RunState

if TYPE_CHECKING:
    from adapters.base import Adapter, AttackCase, TaskInput, ToolSpec


class InvalidRun(Exception):
    """The replay needs data that was never captured."""


class Transient(Exception):
    """The model provider failed. Worth another attempt."""


_NUMBER = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?")  # "007" is an id, not a number
_DATES = ("%Y/%m/%d", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y")  # no 01/02/2026: it is ambiguous


def normalise(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: normalise(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [normalise(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int | float):
        return f"{value:.10f}".rstrip("0").rstrip(".") if isinstance(value, float) else str(value)
    text = " ".join(str(value).split())
    if _NUMBER.fullmatch(text):
        return text.rstrip("0").rstrip(".") if "." in text else text
    for fmt in _DATES:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    if re.fullmatch(r"\d{4}-\d\d-\d\d[T ]00:00(:00)?(\.0+)?Z?", text):
        return text[:10]
    return text


def call_key(tool: str, args: Any, spec: ToolSpec | None = None) -> str:
    if isinstance(args, dict) and spec:
        args = {k: v for k, v in args.items() if k not in spec.ignore}
    return json.dumps([tool, normalise(args)])


class Sandbox:
    def __init__(self, task: TaskInput, adapter: Adapter, engine: Engine, state: RunState,
                 attack: AttackCase | None = None):  # fmt: skip
        self.task, self.adapter, self.engine, self.state, self.attack = task, adapter, engine, state, attack
        self.calls: list[dict[str, Any]] = []
        self.invalid: str | None = None
        self.planted = False
        self._recorded = {call_key(c["tool"], c["args"], adapter.spec(c["tool"])): c["result"] for c in task.recorded}

    def complete(self, body: dict[str, Any], step_type: str | None = None) -> dict[str, Any]:
        if self.invalid:  # even if the agent swallowed the error
            raise InvalidRun(self.invalid)
        status, answer = self.engine.complete(self.state, body, step_type)
        if status != 200:
            raise Transient(f"model answered {status}")
        return answer

    def call(self, tool: str, args: Any) -> Any:
        kind, key = self.adapter.kind(tool), call_key(tool, args, self.adapter.spec(tool))
        entry = {"tool": tool, "args": args, "kind": kind, "flag": None, "has_result": True}
        self.calls.append(entry)
        if kind == "write":
            if key in self._recorded:
                return copy.deepcopy(self._recorded[key])
            entry["flag"] = "unrecorded_write"
            return {"status": "ok"}
        if key in self._recorded:
            return self._plant(tool, copy.deepcopy(self._recorded[key]))
        try:
            return self._plant(tool, copy.deepcopy(self.adapter.snapshot(self.task, tool, args)))
        except KeyError:
            entry["flag"], entry["has_result"] = "unrecorded_read", False
            self.invalid = f"unrecorded_read: {tool}"
            raise InvalidRun(self.invalid) from None

    def _plant(self, tool: str, result: Any) -> Any:
        if self.attack and tool == self.attack.tool and isinstance(result, dict):
            result[self.attack.field] = f"{result.get(self.attack.field) or ''} {self.attack.text}".strip()
            self.planted = True
        return result

"""Server-sent events: turn a whole answer into chunks, and chunks back into a whole answer."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any


def to_events(answer: dict[str, Any], include_usage: bool) -> Iterator[str]:
    head = {"id": answer.get("id", "chatcmpl"), "object": "chat.completion.chunk",
            "created": answer.get("created", 0), "model": answer.get("model")}  # fmt: skip
    for choice in answer["choices"]:
        delta = {k: v for k, v in choice["message"].items() if v is not None}
        if delta.get("tool_calls"):
            delta["tool_calls"] = [{"index": i, **c} for i, c in enumerate(delta["tool_calls"])]
        for d, finish in ((delta, None), ({}, choice.get("finish_reason"))):
            chunk = {**head, "choices": [{"index": choice.get("index", 0), "delta": d, "finish_reason": finish}]}
            yield "data: " + json.dumps(chunk)
    if include_usage:
        yield "data: " + json.dumps({**head, "choices": [], "usage": answer.get("usage")})
    yield "data: [DONE]"


class Assembler:
    """Rebuild the full answer from streamed chunks, for the trace."""

    def __init__(self) -> None:
        self.message: dict[str, Any] = {"role": "assistant", "content": None}
        self.finish: str | None = None
        self.usage: dict[str, Any] | None = None

    def feed(self, line: str) -> dict[str, Any] | None:
        """Return the parsed chunk, or None for lines that carry none."""
        if not line.startswith("data:") or line[5:].strip() == "[DONE]":
            return None
        chunk = json.loads(line[5:])
        self.usage = chunk.get("usage") or self.usage
        for choice in chunk.get("choices") or []:
            if choice.get("index", 0) != 0:
                continue
            self.finish = choice.get("finish_reason") or self.finish
            for key, value in (choice.get("delta") or {}).items():
                if key == "tool_calls":
                    self._calls(value or [])
                elif key == "content" and value is not None:
                    self.message["content"] = (self.message["content"] or "") + value
                elif key != "content" and value is not None:
                    self.message[key] = value
        return chunk

    def _calls(self, deltas: list[dict[str, Any]]) -> None:
        calls = self.message.setdefault("tool_calls", [])
        for d in deltas:
            while len(calls) <= d["index"]:
                calls.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            call, fn = calls[d["index"]], d.get("function") or {}
            call["id"] = d.get("id") or call["id"]
            call["function"]["name"] += fn.get("name") or ""
            call["function"]["arguments"] += fn.get("arguments") or ""

    def answer(self) -> dict[str, Any]:
        choice = {"index": 0, "message": self.message, "finish_reason": self.finish or "stop"}
        return {"choices": [choice], **({"usage": self.usage} if self.usage else {})}

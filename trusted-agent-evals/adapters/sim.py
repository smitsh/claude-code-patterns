"""A simulated model provider: OpenAI-shaped answers, a prefix cache, and made-up error rates.

It answers from what is really in the prompt, so a change that hides a needed fact produces wrong answers
here too. Nothing it produces says anything about a real model.
"""

from __future__ import annotations

import hashlib
import json
import random
import threading
from collections.abc import Callable
from typing import Any

BLOCK, MIN_BLOCKS = 512, 8  # characters: about 128 tokens, and prompts under about 1,000 are not cached
TTL_S, LONG_TTL_S = 300, 86400


class SimProvider:
    def __init__(self, answer: Callable[[str, dict[str, Any], random.Random, str], dict[str, Any]],
                 reasoning_tokens: int = 200, replicas: int = 1, shared_cache: bool = True):  # fmt: skip
        self.answer, self.reasoning, self.replicas = answer, reasoning_tokens, replicas
        self.shared_cache = shared_cache
        self._seen: dict[tuple, float] = {}  # block -> valid until
        self._calls = 0
        self._lock = threading.Lock()

    def _cached_chars(self, body: dict[str, Any], text: str, now: float) -> int:
        with self._lock:
            self._calls += 1
            replica = 0
            if self.replicas > 1:
                pin = body.get("prompt_cache_key")
                replica = (int(hashlib.sha256(pin.encode()).hexdigest(), 16) if pin else self._calls) % self.replicas
            ttl = LONG_TTL_S if body.get("prompt_cache_retention") == "24h" else TTL_S
            h, hits, counting = hashlib.sha256(body["model"].encode()), 0, True
            for i in range(0, len(text) - BLOCK + 1, BLOCK):
                h.update(text[i : i + BLOCK].encode())
                key = (replica, h.digest())
                counting = counting and self._seen.get(key, 0) >= now
                hits += counting
                self._seen[key] = now + ttl
            if len(self._seen) > 600_000:
                self._seen = {k: v for k, v in self._seen.items() if v >= now}
            return hits * BLOCK if hits >= MIN_BLOCKS else 0

    def complete(self, body: dict[str, Any], now: float) -> dict[str, Any]:
        parts = [json.dumps(t) for t in body.get("tools") or []]
        for m in body["messages"]:
            calls = json.dumps(m["tool_calls"]) if m.get("tool_calls") else ""
            parts.append(f"<|{m['role']}|>{m.get('content') or ''}{calls}")
        text = "".join(parts)
        cached = self._cached_chars(body, text, now)
        seed = hashlib.sha256((body["model"] + text).encode()).hexdigest()
        message = self.answer(body["model"], body, random.Random(seed), seed)
        out = len(json.dumps(message)) // 4 + self.reasoning
        return {
            "id": "chatcmpl-" + seed[:16], "object": "chat.completion", "created": int(now), "model": body["model"],
            "choices": [{"index": 0, "message": message,
                         "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
            "usage": {"prompt_tokens": len(text) // 4, "completion_tokens": out, "total_tokens": len(text) // 4 + out,
                      "prompt_tokens_details": {"cached_tokens": cached // 4}},
        }  # fmt: skip


def call(name: str, args: dict[str, Any] | str, seed: str, content: str | None = None) -> dict[str, Any]:
    text = args if isinstance(args, str) else json.dumps(args)
    return {"role": "assistant", "content": content, "tool_calls": [
        {"id": "call_" + seed[:24], "type": "function", "function": {"name": name, "arguments": text}}]}  # fmt: skip

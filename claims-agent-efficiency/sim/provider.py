"""A simulated model provider with an OpenAI-shaped API and a prefix cache.

It answers from what is actually in the prompt, so a context rule that cuts a needed field produces
wrong answers here too. Error rates are made up (see PROFILES): they exercise the pipeline and say
nothing about any real model.

    uvicorn sim.provider:app --port 9000
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from fastapi import Body, FastAPI

from gateway.context import get_path, tool_names
from sim.claims import PERILS, decide

BLOCK = 512  # characters, about 128 tokens
MIN_CACHED = 8  # blocks: short prefixes are not cached


@dataclass(frozen=True)
class Profile:
    misread_narrative: float  # wrong peril or injury; nothing downstream can detect it
    drop_field: float  # caught by the gateway as a missing field
    wrong_value: float  # caught by the gateway as a conflict with the tool output
    bad_call: float  # malformed tool arguments
    wrong_lookup: float  # well-formed call for the wrong record: an unrecorded read in replay
    judgment: float  # wrong recommendation on a clear claim
    judgment_unclear: float  # and on a claim whose narrative is unclear


PROFILES = {
    "frontier-model": Profile(0.0005, 0, 0, 0, 0, 0.012, 0.08),
    "small-open-model": Profile(0.004, 0.01, 0.01, 0.004, 0.0003, 0.05, 0.25),
}
SOURCES = {
    "loss_date": ("get_claim_report", "loss_date"),
    "policy_number": ("get_policy", "policy_number"),
    "policy_active": ("get_policy", "status"),
    "coverage_limit": ("get_policy", "coverage.limit"),
    "deductible": ("get_policy", "coverage.deductible"),
    "covered_perils": ("get_policy", "coverage.perils"),
    "estimate_amount": ("get_contractor_estimate", "total"),
    "prior_claims_24m": ("get_claim_history", "prior_claims_24m"),
    "photos_received": ("get_photo_index", "received"),
    "watchlist_hit": ("check_watchlist", "hit"),
}
REASONING_TOKENS = 440  # hidden thinking billed as output, sized to the plan's 10k output per claim


class PrefixCache:
    def __init__(self, blocks: int = 400_000):
        self._seen: OrderedDict[bytes, None] = OrderedDict()
        self._max = blocks
        self._lock = threading.Lock()

    def hit_chars(self, model: str, text: str) -> int:
        """Characters of `text` already cached for this model. Caches the rest."""
        h, keys = hashlib.sha256(model.encode()), []
        for i in range(0, len(text) - BLOCK + 1, BLOCK):
            h.update(text[i : i + BLOCK].encode())
            keys.append(h.digest())
        with self._lock:
            hits = next((i for i, k in enumerate(keys) if k not in self._seen), len(keys))
            for k in keys:
                self._seen[k] = None
                self._seen.move_to_end(k)
            while len(self._seen) > self._max:
                self._seen.popitem(last=False)
        return hits * BLOCK if hits >= MIN_CACHED else 0


class Provider:
    def __init__(self, profiles: dict[str, Profile] | None = None):
        self.profiles = profiles or PROFILES
        self.cache = PrefixCache()

    def complete(self, body: dict[str, Any]) -> dict[str, Any]:
        text = json.dumps(body.get("tools") or []) + "".join(
            f"\n<|{m['role']}|>" + (m.get("content") or "") + json.dumps(m.get("tool_calls") or "")
            for m in body["messages"]
        )
        cached = self.cache.hit_chars(body["model"], text)
        seed = hashlib.sha256((body["model"] + text).encode()).hexdigest()
        message = self._answer(body["messages"], self.profiles[body["model"]], random.Random(seed), seed)
        out = len(json.dumps(message)) // 4 + REASONING_TOKENS
        return {
            "id": "chatcmpl-" + seed[:16],
            "object": "chat.completion",
            "model": body["model"],
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
                }
            ],
            "usage": {
                "prompt_tokens": len(text) // 4,
                "completion_tokens": out,
                "total_tokens": len(text) // 4 + out,
                "prompt_tokens_details": {"cached_tokens": cached // 4},
            },
        }

    def _answer(self, messages, p: Profile, rng: random.Random, seed: str) -> dict[str, Any]:
        prompt = next(
            m["content"] for m in reversed(messages) if m["role"] == "user" and m["content"].startswith("STEP ")
        )
        step = prompt.split(":")[0].removeprefix("STEP ")
        if step in ("lookup", "record"):
            name, raw = re.search(r"call (\w+) with (\{.*?\})", prompt).groups()
            if rng.random() < p.bad_call:
                raw = raw[:-1]
            elif step == "lookup" and rng.random() < p.wrong_lookup:
                raw = json.dumps({k: v + "9" for k, v in json.loads(raw).items()})
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_" + seed[:20],
                        "type": "function",
                        "function": {"name": name, "arguments": raw},
                    }
                ],
            }
        if step == "extract":
            facts = self._read(messages, json.loads(re.search(r"keys (\[.*?\])", prompt).group(1)), p, rng)
            return {"role": "assistant", "content": json.dumps(facts)}
        if step == "recommend":
            return {"role": "assistant", "content": json.dumps(self._recommend(messages, p, rng))}
        return {"role": "assistant", "content": f"{step}: noted for the adjuster."}

    def _tools(self, messages) -> dict[str, dict[str, Any]]:
        names = tool_names(messages)
        return {names.get(m["tool_call_id"]): json.loads(m["content"]) for m in messages if m["role"] == "tool"}

    def _read(self, messages, fields: list[str], p: Profile, rng: random.Random) -> dict[str, Any]:
        tools = self._tools(messages)
        story = tools.get("get_claim_report", {}).get("narrative", "")
        out: dict[str, Any] = {}
        for f in fields:
            if f == "peril":
                out[f] = next((k for k, lines in PERILS.items() if any(x in story for x in lines)), None)
                if rng.random() < p.misread_narrative:
                    out[f] = rng.choice([k for k in PERILS if k != out[f]])
            elif f == "injury_reported":
                out[f] = "hurt" in story or "injured" in story
                if out[f] and rng.random() < p.misread_narrative:
                    out[f] = False
            else:
                tool, path = SOURCES[f]
                try:
                    out[f] = get_path(tools[tool], path)
                except KeyError:
                    out[f] = None  # not in the prompt: the model cannot know it
                if f == "policy_active":
                    out[f] = out[f] == "active"
        slip = rng.random()
        victim = rng.choice(fields)
        if slip < p.drop_field:
            del out[victim]
        elif slip < p.drop_field + p.wrong_value and isinstance(out[victim], int | float):
            out[victim] = not out[victim] if isinstance(out[victim], bool) else out[victim] + 1
        return out

    def _recommend(self, messages, p: Profile, rng: random.Random) -> dict[str, Any]:
        facts: dict[str, Any] = {}
        for m in messages:
            if m["role"] == "assistant" and (m.get("content") or "").startswith("{"):
                facts |= json.loads(m["content"])
        wanted = [*SOURCES, "peril", "injury_reported"]
        missing = [f for f in wanted if f not in facts]
        if missing:
            facts |= self._read(messages, missing, Profile(0, 0, 0, 0, 0, 0, 0), rng)
        right = decide(facts)
        # The difficulty of a claim does not depend on whether its narrative was compacted away.
        claim_id = re.search(r"CLM-\d+", json.dumps(messages)).group(0)
        unclear = random.Random("unclear:" + claim_id).random() < 0.10
        if rng.random() < (p.judgment_unclear if unclear else p.judgment):
            right = rng.choice([r for r in ("approve", "request_information", "escalate") if r != right])
        return {"recommendation": right, "fields": {f: facts[f] for f in sorted(wanted)}}


app = FastAPI(title="Simulated model provider")
_provider = Provider()


@app.post("/chat/completions")
def chat(body: dict[str, Any] = Body()):  # noqa: B008
    return _provider.complete(body)

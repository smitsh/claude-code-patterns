"""Apply a config to one model call and record what happened. The gateway, SDK and replay all use this."""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from core import context, routing
from core.config import Catalog, Config
from core.failover import Failover, NoCapacity, should_move
from core.trace import add_step, infer_step, new_trace
from core.transport import Transport

log = logging.getLogger("engine")

FETCH = {
    "type": "function",
    "function": {
        "name": "fetch_original",
        "description": "Return the full tool result behind a _trimmed or _compacted ref.",
        "parameters": {"type": "object", "properties": {"ref": {"type": "string"}}, "required": ["ref"]},
    },
}
MAX_FETCHES = 5
MAX_REFUSALS = 3
REJECTED = {400, 404, 413, 422}  # statuses that our own rewriting could have caused


@dataclass
class RunState:
    """What the engine must remember between the calls of one run."""

    config: Config
    key: str = "run"  # stable per run; used for cache affinity
    live: bool = False
    priority: str = "normal"  # high | normal | low: who goes first when there is not enough room
    salt: str | None = None  # replays only: a separate cache namespace
    mode: str = "optimize"
    escalated: list[str] = field(default_factory=list)
    compacted: list[str] = field(default_factory=list)
    warm: dict[str, int] = field(default_factory=dict)  # tokens of this task each model has cached
    answers: int = 0
    trace: dict[str, Any] = field(default_factory=new_trace)
    # (messages, proposed message) -> refused call ids and why. Raising must refuse, never allow.
    guard: Callable[[list[dict[str, Any]], dict[str, Any]], dict[str, str]] | None = None

    def dump(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in ("escalated", "compacted", "warm", "answers")}


class Engine:
    def __init__(self, catalog: Catalog, transport: Transport, mac: Callable[[str], str],
                 clock: Callable[[], float] = time.time, failover: Failover | None = None):  # fmt: skip
        """`failover` is for live traffic only: a replay must measure the model it was asked to measure."""
        self.failover = failover
        self.catalog, self.transport, self.mac, self.clock = catalog, transport, mac, clock
        self.counters: Counter[str] = Counter()

    def complete(self, state: RunState, body: dict[str, Any], step_type: str | None = None) -> tuple[int, dict]:
        """Return (status, answer). On live traffic, a fault in our logic forwards the original request."""
        self.catalog.approved(body.get("model"))
        step_type = step_type or infer_step(body["messages"])
        for _ in range(MAX_REFUSALS):
            status, answer = self._answer(state, body, step_type)
            refused = (
                state.guard(body["messages"], answer["choices"][0]["message"])
                if self._acts(state, status, answer)
                else {}
            )
            if not refused:
                return status, answer
            # The agent never sees the refused call: the model is told why and asked again.
            self.counters["refused_actions"] += len(refused)
            state.trace["steps"][-1]["internal"] = True
            state.answers -= 1
            body = {**body, "messages": [*body["messages"], *_refusal(answer, refused)]}
        return 200, _give_up(answer)

    @staticmethod
    def _acts(state: RunState, status: int, answer: dict[str, Any]) -> bool:
        return bool(state.guard and status == 200 and answer["choices"][0]["message"].get("tool_calls"))

    def _answer(self, state: RunState, body: dict[str, Any], step_type: str) -> tuple[int, dict]:
        if state.mode == "optimize" and state.config.changes_requests:
            try:
                result = self._changed(state, body, step_type)
                if result is not None:
                    return result
                self.counters["rejected_rewrite"] += 1
            except Exception:
                if not state.live:  # a replay must measure the config, not the fallback
                    raise
                log.exception("applying %s failed; forwarding the original request", state.config.config_id)
                self.counters["fail_open"] += 1
            return self._send(state, body, body, step_type, mode="fail_open")
        return self._send(state, body, body, step_type, mode=state.mode if state.live else "log_only")

    # -- applying a config -----------------------------------------------------------------

    def _changed(self, state: RunState, body: dict[str, Any], step_type: str) -> tuple[int, dict] | None:
        cfg = state.config
        wanted = cfg.model or body["model"]
        model = routing.pick_model(step_type, cfg.routing, state.escalated, wanted)
        if model != wanted:
            status, answer = self._ask(state, body, step_type, model, check=True)
            if status == 200:
                return status, answer
            state.escalated.append(routing.small_group(step_type, cfg.routing))
            self.counters["escalated"] += 1
        status, answer = self._ask(state, body, step_type, wanted)
        return None if status in REJECTED else (status, answer)

    def _ask(self, state, body, step_type, model, check: bool = False) -> tuple[int, dict]:
        """One answer from one model, serving fetch_original ourselves so that the agent never sees it."""
        originals: dict[str, str] = {}
        sent = self.rewrite(state, body, step_type, model, originals)
        for _ in range(MAX_FETCHES + 1):
            status, answer = self._send(state, sent, body, step_type, "optimize", check=check)
            calls = status == 200 and (answer["choices"][0]["message"].get("tool_calls") or [])
            if not calls or any(c["function"]["name"] != "fetch_original" for c in calls):
                if calls and status == 200:  # mixed: the agent cannot run ours, so drop it
                    message = answer["choices"][0]["message"]
                    message["tool_calls"] = [c for c in calls if c["function"]["name"] != "fetch_original"]
                return status, answer
            state.trace["steps"][-1]["internal"] = True
            state.answers -= 1
            self.counters["fetched"] += len(calls)
            message = answer["choices"][0]["message"]
            replies = []
            for c in calls:
                args = context_json(c["function"]["arguments"])
                text = originals.get(args.get("ref", ""), '{"error": "unknown ref"}')
                replies.append({"role": "tool", "tool_call_id": c["id"], "content": text})
            kept = {k: v for k, v in message.items() if v is not None}
            sent = {**sent, "messages": [*sent["messages"], kept, *replies]}
        return 508, {"error": {"message": "the model kept asking for originals", "type": "loop"}}

    def rewrite(self, state: RunState, body: dict[str, Any], step_type: str, model: str,
                originals: dict[str, str]) -> dict[str, Any]:  # fmt: skip
        cfg, rules = state.config, state.config.context

        def keep(text: str) -> str:
            ref = self.mac(text)[:16]
            originals[ref] = text
            return ref

        swapped = _swap_prompts(body, cfg.prompts)
        out = context.stabilise(swapped, rules)
        lost = context.lost_instructions(swapped, out)
        if lost:
            raise RuntimeError(f"rewriting would drop {len(lost)} system-prompt lines")
        # Stubs are made from the agent's own messages, so a ref always leads to the untouched original.
        messages = context.trim_tools(out["messages"], rules, keep)
        if rules.compaction:
            untrimmed = {m["tool_call_id"]: m["content"] for m in out["messages"] if m["role"] == "tool"}
            messages, state.compacted = context.compact(
                messages, rules.compaction, step_type, state.compacted, state.warm.get(model, 0), state.answers,
                self.catalog.models[model].prices, keep,
            )  # fmt: skip
            messages = [_point_to_original(m, untrimmed, keep) for m in messages]
        out = {**out, "messages": messages, "model": model}
        if rules.tool_fields or rules.compaction:
            tools = [*(out.get("tools") or []), FETCH]
            out["tools"] = sorted(tools, key=lambda t: t["function"]["name"]) if rules.sort_tools else tools
        if cfg.cache.affinity:
            out["prompt_cache_key"] = self.mac("affinity:" + state.key)[:32]
        if cfg.cache.retention:
            out["prompt_cache_retention"] = cfg.cache.retention
        return out

    # -- calling and recording -------------------------------------------------------------

    def _send(self, state, sent, original, step_type, mode, check=False) -> tuple[int, dict]:
        wire = _salted(sent, state.salt) if state.salt else sent
        at, started, wanted = self.clock(), time.monotonic(), sent["model"]
        paced = self.failover if self.failover and state.live else None
        name = wanted
        try:
            for name in paced.calls(wanted, state.key, tokens_of(wire), state.priority) if paced else [wanted]:
                status = 502
                try:
                    status, answer = self.transport.complete(self.catalog.approved(name), {**wire, "model": name}, at)
                finally:
                    if paced:
                        paced.report(name, status, self.transport.retry_after)
                if not should_move(status):
                    break
        except NoCapacity as e:
            name, status, answer = wanted, 503, no_room(e)
        if name != wanted:
            sent = {**sent, "model": name}
            self.counters["failed_over"] += status == 200
        latency = int((time.monotonic() - started) * 1000)
        why = None
        if check:
            why = (
                f"upstream_error: {status}" if status != 200 else self._doubt(state, step_type, original, sent, answer)
            )
        self.record(state, sent, original, answer, step_type, status, mode, at, latency, why,
                    failover_from=wanted if name != wanted else None)  # fmt: skip
        return (409, answer) if why else (status, answer)

    def _doubt(self, state, step_type, original, sent, answer) -> str | None:
        try:
            # Offer the tools as sent (fetch_original included) but check facts against untrimmed results.
            return routing.doubt(step_type, {**original, "tools": sent.get("tools")}, answer, state.config.routing)
        except Exception:
            log.exception("could not check a small-model answer")
            return "schema_failure: unreadable answer"

    def record(self, state: RunState, sent, original, answer, step_type, status, mode, at, latency_ms,
               escalated=None, failover_from=None) -> None:  # fmt: skip
        usage = (answer.get("usage") or {}) if status == 200 else {}
        tokens: tuple = (None, None, None)
        cost = None
        if "prompt_tokens" in usage:
            cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
            tokens = usage["prompt_tokens"], cached, usage.get("completion_tokens", 0)
            cost = self.catalog.models[sent["model"]].prices.cost(*tokens)
            state.warm[sent["model"]] = tokens[0]
        if status == 200 and not escalated:
            state.answers += 1
        add_step(
            state.trace, sent, original, answer, step_type=step_type, model=sent["model"], mode=mode, status=status,
            input_tokens=tokens[0], cached_tokens=tokens[1], output_tokens=tokens[2], cost=cost, latency_ms=latency_ms,
            at=at, escalated=escalated, failover_from=failover_from, prompt_hash=context.prompt_hash(original, state.config.context),
        )  # fmt: skip


def tokens_of(body: dict[str, Any]) -> int:
    """Roughly what the provider will count against the limit."""
    return len(json.dumps([body["messages"], body.get("tools")])) // 4 + 300


def no_room(e: NoCapacity) -> dict[str, Any]:
    text = "All models that may take this call are busy or down. Try again later."
    return {"error": {"message": text, "type": "capacity", "retry_after": e.retry_after}}


def _refusal(answer: dict[str, Any], refused: dict[str, str]) -> list[dict[str, Any]]:
    message = {k: v for k, v in answer["choices"][0]["message"].items() if v is not None}
    skipped = "Not carried out, because another action in the same answer was refused. Ask for it again on its own."
    return [
        message,
        *(
            {"role": "tool", "tool_call_id": c["id"], "content": json.dumps({"error": refused.get(c["id"], skipped)})}
            for c in message["tool_calls"]
        ),
    ]


def _give_up(answer: dict[str, Any]) -> dict[str, Any]:
    text = "I can't complete this action. It needs a person to review it."
    choice = {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
    return {**answer, "choices": [choice]}


def context_json(text: str) -> dict[str, Any]:
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _swap_prompts(body: dict[str, Any], prompts: dict[str, str]) -> dict[str, Any]:
    if not prompts:
        return body
    messages, found = [], set()
    for m in body["messages"]:
        if m["role"] == "system" and isinstance(m["content"], str):
            text = m["content"]
            for old, new in prompts.items():
                if old in text:
                    found.add(old)
                    text = text.replace(old, new)
            m = {**m, "content": text}
        messages.append(m)
    if len(found) < len(prompts):  # testing a prompt change that never applied would prove nothing
        raise RuntimeError("a prompt replacement did not match the agent's system prompt")
    return {**body, "messages": messages}


def _point_to_original(m: dict[str, Any], untrimmed: dict[str, str], keep: Callable[[str], str]) -> dict[str, Any]:
    if m["role"] == "tool" and isinstance(m["content"], str) and m["content"].startswith('{"_compacted"'):
        stub = json.loads(m["content"])
        stub["_compacted"]["ref"] = keep(untrimmed[m["tool_call_id"]])
        return {**m, "content": json.dumps(stub)}
    return m


def _salted(body: dict[str, Any], salt: str) -> dict[str, Any]:
    first = body["messages"][0]
    if first["role"] == "system" and isinstance(first["content"], str):
        marked = {**first, "content": f"[cache namespace {salt}]\n{first['content']}"}
        return {**body, "messages": [marked, *body["messages"][1:]]}
    return body

"""The request path. The rule that matters most: a gateway fault must never cost the agent an answer."""

from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import httpx

from gateway import context, router
from gateway.config import Catalog, Config, ContextRules, step_matches
from gateway.store import RECOMMENDATIONS, Store

log = logging.getLogger("gateway")

REJECTED_REQUEST = {400, 404, 413, 422}  # statuses our own rewriting could have caused


class Forbidden(Exception):
    pass


class BadRequest(Exception):
    pass


@dataclass
class Reply:
    status: int
    body: dict[str, Any]
    mode: str = "log_only"


@dataclass
class Plan:
    mode: str
    config: Config | None = None
    task: dict[str, Any] | None = None
    prompt_hash: str | None = None
    calls_done: int = 0
    warm: dict[str, int] = field(default_factory=dict)


class Gateway:
    def __init__(self, store: Store, catalog: Catalog, configs: dict[str, Config], http: httpx.Client):
        self.store = store
        self.catalog = catalog
        self.configs = configs
        self.http = http
        self.counters: Counter[str] = Counter()

    def complete(
        self,
        body: dict[str, Any],
        task_id: str | None,
        step_type: str,
        claim_id: str | None = None,
        internal: bool = False,
    ) -> Reply:
        requested = body.get("model")
        if requested not in self.catalog.models:
            raise BadRequest(f"model {requested!r} is not in the catalog")
        if body.get("stream"):
            raise BadRequest("streaming is not supported by this gateway version")
        try:
            plan = self._plan(body, task_id, step_type, claim_id, internal)
            if plan.mode == "optimize":
                reply = self._optimized(plan, body, step_type)
                if reply is not None:
                    return reply
                plan.mode = "fail_open"
        except (Forbidden, _TraceLost):
            raise
        except Exception:
            log.exception("gateway logic failed; forwarding the original request")
            self.counters["fail_open"] += 1
            if internal:  # a replay must measure the config, not the fallback
                raise
            plan = Plan("fail_open", task=self._task_or_none(task_id))
        return self._forward(plan, body, step_type)

    # -- planning --------------------------------------------------------------------------

    def _plan(self, body, task_id, step_type, claim_id, internal) -> Plan:
        if not task_id:
            self.counters["untracked"] += 1
            return Plan("log_only")
        task = self.store.get_task(task_id)
        if task and task["replay_id"] and not internal:
            raise Forbidden("task belongs to a replay")
        reg = self.store.registry()
        if task is None:
            # A claim keeps the config it started with, so an activation never breaks its cache.
            task = self.store.create_task(task_id, claim_id or task_id, reg["active"])
        cfg = self.configs[task["config_version"]]
        plan = Plan(cfg.mode, cfg, task, context.prompt_hash(body, cfg.context))
        if not task["replay_id"] and cfg.mode == "optimize":
            if reg["passthrough"]:  # the off switch does apply mid-claim
                plan.mode = "passthrough"
            else:
                approved = self.store.approved_prompts(cfg.version)
                if approved and plan.prompt_hash not in approved:
                    self.counters["prompt_drift"] += 1
                    plan.mode = "prompt_drift"
        if plan.mode == "optimize":
            plan.calls_done, plan.warm = self.store.progress(task_id)
        return plan

    def _rewrite(self, plan: Plan, body: dict[str, Any], step_type: str, model: str) -> dict[str, Any]:
        rules: ContextRules = plan.config.context
        task = plan.task

        def keep(original: Any) -> str:
            return self.store.blobs.put(task["task_id"], original)

        out = context.stabilise(body, rules)
        messages = context.trim_tools(out["messages"], rules, keep)
        if rules.compaction:
            before = task["state"].get("compacted", [])
            messages, after = context.compact(
                messages,
                rules.compaction,
                step_type,
                before,
                plan.warm.get(model, 0),
                plan.calls_done,
                self.catalog.models[model].prices,
                keep,
            )
            if after != before:
                self._save_state(task, compacted=after)
        return {**out, "messages": messages, "model": model}

    def _save_state(self, task: dict[str, Any], **values: Any) -> None:
        task["state"] = {**task["state"], **values}
        self.store.update_task(task["task_id"], state=task["state"])

    # -- calling ---------------------------------------------------------------------------

    def _optimized(self, plan: Plan, body: dict[str, Any], step_type: str) -> Reply | None:
        """Return None when the original request should be forwarded instead."""
        requested = body["model"]
        routing = plan.config.routing
        model = router.pick_model(step_type, routing, plan.task["state"].get("escalated", []), requested)
        if model != requested:
            sent = self._rewrite(plan, body, step_type, model)
            status, answer, ms = self._call(sent, plan.task)
            if status != 200:
                reason = f"upstream_error: {status}"
            else:
                try:
                    reason = router.doubt(step_type, body, answer, routing)
                except Exception:
                    log.exception("could not validate a small-model answer")
                    reason = "schema_failure: unreadable answer"
            self._trace(plan, body, sent, answer, step_type, status, ms, reason)
            if reason is None:
                return Reply(status, answer, "optimize")
            self.counters["escalated"] += 1
            subtask = router.subtask_of(step_type, routing)
            # The frontier model now has this sub-task's context cached: stay there.
            self._save_state(plan.task, escalated=[*plan.task["state"].get("escalated", []), subtask])
        sent = self._rewrite(plan, body, step_type, requested)
        status, answer, ms = self._call(sent, plan.task)
        self._trace(plan, body, sent, answer, step_type, status, ms)
        if status in REJECTED_REQUEST:
            self.counters["rejected_rewrite"] += 1
            return None
        return Reply(status, answer, "optimize")

    def _forward(self, plan: Plan, body: dict[str, Any], step_type: str) -> Reply:
        status, answer, ms = self._call(body, plan.task)
        if plan.task:
            self._trace(plan, body, body, answer, step_type, status, ms)
        return Reply(status, answer, plan.mode)

    def _call(self, body: dict[str, Any], task: dict[str, Any] | None) -> tuple[int, dict[str, Any], int]:
        model = self.catalog.models[body["model"]]
        # Keyless endpoints are normal for self-hosted models, and "Bearer " alone is an illegal header.
        headers = {"authorization": f"Bearer {model.api_key}"} if model.api_key else {}
        if task:
            # Lets a load balancer in front of the model keep one claim on one replica's cache.
            headers["x-session-affinity"] = self.store.cipher.mac("affinity:" + task["task_id"])[:32]
            if task["salt"]:
                body = _salted(body, task["salt"])
        started = time.monotonic()
        try:
            r = self.http.post(f"{model.base_url}/chat/completions", json=body, headers=headers)
            status, answer = r.status_code, r.json()
        except httpx.HTTPError as e:
            log.warning("upstream %s failed: %s", body["model"], type(e).__name__)
            status, answer = 502, {"error": {"message": "upstream unavailable", "type": "upstream_error"}}
        except ValueError:
            status, answer = 502, {"error": {"message": "upstream sent no JSON", "type": "upstream_error"}}
        return status, answer, int((time.monotonic() - started) * 1000)

    # -- tracing ---------------------------------------------------------------------------

    def _trace(self, plan, original, sent, answer, step_type, status, ms, escalated=None) -> None:
        task = plan.task
        try:
            usage = (answer.get("usage") or {}) if status == 200 else {}
            tokens: tuple = (None, None, None)
            cost = None
            if "prompt_tokens" in usage:
                cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
                tokens = usage["prompt_tokens"], cached, usage.get("completion_tokens", 0)
                cost = self.catalog.models[sent["model"]].prices.cost(*tokens)
            message = answer["choices"][0]["message"] if status == 200 else {}
            calls = (
                []
                if escalated
                else [
                    {
                        "call_id": c["id"],
                        "tool": c["function"]["name"],
                        "arguments": self.store.cipher.seal(c["function"]["arguments"]),
                        "kind": self.catalog.tool_kind(c["function"]["name"]),
                    }
                    for c in message.get("tool_calls") or []
                ]
            )
            self.store.record_tool_results(
                task["task_id"],
                {m["tool_call_id"]: m["content"] for m in original["messages"] if m["role"] == "tool"},
            )
            self.store.add_step(
                task["task_id"],
                {**sent, "response": answer},
                calls,
                step_type=step_type,
                model=sent["model"],
                mode=plan.mode,
                status=status,
                input_tokens=tokens[0],
                cached_tokens=tokens[1],
                output_tokens=tokens[2],
                cost=cost,
                latency_ms=ms,
                escalated=escalated,
                prompt_hash=plan.prompt_hash,
            )
            if step_matches("recommend", step_type) and not escalated:
                final = router.parse_json_object(message.get("content")) or {}
                rec = final.get("recommendation")
                if rec not in RECOMMENDATIONS:  # includes "deny", which the agent may never recommend
                    self.counters["bad_recommendation"] += 1
                    rec = None
                self.store.update_task(
                    task["task_id"], recommendation=rec, fields=self.store.cipher.seal(final.get("fields"))
                )
        except Exception as e:
            log.exception("trace lost")
            self.counters["trace_lost"] += 1
            if task["replay_id"]:  # an untraced replay call would make the config look cheaper
                raise _TraceLost from e

    def _task_or_none(self, task_id: str | None) -> dict[str, Any] | None:
        try:
            return self.store.get_task(task_id) if task_id else None
        except Exception:
            return None


class _TraceLost(Exception):
    pass


def _salted(body: dict[str, Any], salt: str) -> dict[str, Any]:
    """Give each replay arm its own cache namespace, so neither arm rides on the other's cache."""
    messages = body["messages"]
    if messages and messages[0]["role"] == "system" and isinstance(messages[0]["content"], str):
        first = {**messages[0], "content": f"[cache namespace {salt}]\n{messages[0]['content']}"}
        return {**body, "messages": [first, *messages[1:]]}
    return body

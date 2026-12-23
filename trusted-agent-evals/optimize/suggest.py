"""Fix: turn the waste report into candidate configs, and find out which of them hold up."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from adapters.base import Adapter
from core.config import Catalog, Config
from core.store import Store
from gate.gate import Policy, decide
from optimize.waste import volatile_pattern


def suggest(report: dict[str, Any], catalog: Catalog, adapter: Adapter, prefix: str) -> tuple[list[Config], list[str]]:
    """One change per config, plus advice for waste that no config can fix."""
    out: list[Config] = []
    advice: list[str] = []

    def add(name: str, why: str, **change: Any) -> None:
        out.append(Config.model_validate({"config_id": f"{prefix}-{name}", "description": why, **change}))

    if report["cache_misses"]["flagged"]:
        for c in report["cache_misses"]["causes"]:
            cost = f"${c['cost_per_task']:.4f} per task"
            if c["cause"] == "changing_text":
                patterns = sorted({p for p in map(volatile_pattern, c["samples"]) if p})
                if patterns:
                    add("stable-prefix", f"Move changing lines to the end of the prompt. Misses cost {cost}.",
                        context={"volatile_patterns": patterns})  # fmt: skip
                else:
                    advice.append(
                        f"Text near the start of the prompt changes on every call ({cost}); move it to the end."
                    )
            elif c["cause"] == "unstable_order":
                add("stable-order", f"Send tools and fields in a fixed order. Misses cost {cost}.",
                    context={"sort_tools": True})  # fmt: skip
            elif c["cause"] == "expired":
                add("longer-cache", f"Ask the provider to keep the cache longer. Misses cost {cost}.",
                    cache={"retention": "24h"})  # fmt: skip
            elif c["cause"] == "routed_elsewhere":
                add("one-route", f"Keep each task on one cache. Inferred; misses cost {cost}.",
                    cache={"affinity": True})  # fmt: skip
            elif c["cause"] in adapter.domain.code_fixes:
                add("append-only-history", f"Rewrite history only when it pays. Misses cost {cost}.",
                    agent=adapter.domain.code_fixes[c["cause"]])  # fmt: skip
            else:
                advice.append(
                    f"The agent rewrites its history, which breaks the cache ({cost}). Change that in its code."
                )

    fields = {x["tool"]: x["keep"] for x in report["large_results"] if x["drop"] and x["keep"]}
    if fields:
        what = ", ".join(f"{x['tool']} ({', '.join(x['drop'])})" for x in report["large_results"] if x["drop"])
        add("lean-tools", f"Leave out bulky fields, which the model can fetch on request: {what}.",
            context={"tool_fields": fields})  # fmt: skip
    if report["stale_history"]:
        add("compact", "Replace old tool results with a short reference, when that pays.",
            context={"compaction": {"expected_calls_per_task": max(1, math.ceil(report["calls_per_task"]))}})  # fmt: skip

    routine = sorted({s["step_type"] for s in report["steps"] if s["expensive_routine"]})
    if routine:
        for name in cheaper_models(catalog, report):
            # All routine steps move together. Moving one alone splits the task between two caches.
            add(f"route-{name}", f"Use {name} for steps that only look things up, and go back to the large model on doubt.",
                routing={"small_model": name, "small_steps": {"routine": routine}})  # fmt: skip
    return out, advice


def cheaper_models(catalog: Catalog, report: dict[str, Any]) -> list[str]:
    used = {s["model"] for s in report["steps"] if s["expensive_routine"]}
    ceiling = min(catalog.models[m].prices.input for m in used)
    return [n for n, m in catalog.models.items()
            if m.size == "small" and m.approved_for_customer_data and m.prices.input < ceiling]  # fmt: skip


def combine(configs: list[Config], config_id: str) -> Config:
    merged: dict[str, Any] = {}
    for c in configs:
        _merge(merged, c.model_dump(exclude_defaults=True, exclude={"config_id", "description"}))
    return Config.model_validate(
        {**merged, "config_id": config_id, "description": "Combines " + ", ".join(c.config_id for c in configs) + "."})  # fmt: skip


def _merge(into: dict[str, Any], new: dict[str, Any]) -> None:
    for k, v in new.items():
        if isinstance(v, dict) and isinstance(into.get(k), dict):
            _merge(into[k], v)
        else:
            into[k] = v


def try_out(store: Store, configs: list[Config], baseline_eval: str, policy: Policy, prefix: str,
            evaluate: Callable[[Config], str]) -> dict[str, Any]:  # fmt: skip
    """Test each change alone, then the passing ones together. Returns the best config and the evidence."""
    tried: dict[str, dict[str, Any]] = {}

    def test(cfg: Config) -> dict[str, Any]:
        store.add_config(cfg)
        tried[cfg.config_id] = decide(store, baseline_eval, evaluate(cfg), policy)
        return tried[cfg.config_id]

    # Two small models cannot both be merged in, so only the cheapest passing route is kept.
    passing = [c for c in configs if test(c)["result"] == "ship"]
    routes = sorted((c for c in passing if c.routing), key=lambda c: tried[c.config_id]["cost"]["candidate"])
    parts = [c for c in passing if not c.routing] + routes[:1]
    options = list(passing)
    if len(parts) > 1:
        whole = combine(parts, f"{prefix}-combined")
        options += [whole] if test(whole)["result"] == "ship" else []
    best = min(options, key=lambda c: tried[c.config_id]["cost"]["candidate"], default=None)
    return {"best": best, "tried": tried}

"""What if the context were set up differently? A quick estimate first, then a real test by replay.

The estimate rewrites the recorded calls exactly as the gateway would, and prices them. It assumes that the
agent takes the same steps, so it can say nothing about whether the answers would still be right. Only a
replay can: `start_test` queues one, and `results` compares it with the agent as it was.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from functools import lru_cache
from os.path import commonprefix
from typing import Any

import sqlalchemy as sa
from pydantic import Field

from core.config import Catalog, Compaction, Config, Strict
from core.context import tool_names
from core.engine import Engine, RunState
from core.platform import Platform
from core.routing import pick_model
from core.store import Refused, config, dataset, evaluation, report, specialist
from core.trace import as_agent_sent, loads, unpack
from core.transport import Transport
from gate.gate import Policy, compare
from optimize.waste import LONG_GAP_S, _units, traces_for, volatile_pattern

MIN_CACHED = 1024  # tokens: providers do not cache shorter prompts
SAMPLE = 60  # tasks read for an estimate
PREFIX = "whatif-"


class Change(Strict):
    """What the console can ask for."""

    drop_fields: dict[str, list[str]] = {}  # tool -> fields to leave out
    move_changing_text: bool = False
    fixed_order: bool = False
    compact_after: int | None = Field(default=None, ge=1, le=50)
    model: str | None = None  # for every step
    small_model: str | None = None  # for small_steps only
    small_steps: list[str] = []


def default_dataset(p: Platform) -> str:
    q = sa.select(dataset.c.name).where(dataset.c.domain == p.adapter.name, dataset.c.kind == "dev")
    row = p.store.one(q.order_by(dataset.c.created_at.desc()))
    if row is None:
        raise Refused("freeze a development set of past tasks first")
    return row["name"]


def sample(p: Platform, name: str) -> list[dict[str, Any]]:
    out = []
    for t in traces_for(p.store, name):
        out.append(t)
        if len(out) == SAMPLE:
            break
    if not out:
        raise Refused("none of these tasks has a recorded trace yet; replay them as-is first")
    return sorted(out, key=lambda t: t["steps"][0]["at"])


def _calls(trace: dict[str, Any]) -> Iterable[tuple[dict[str, Any], dict[str, Any]]]:
    for s in trace["steps"]:
        if s["status"] == 200 and not s["escalated"] and not s.get("internal") and s["input_tokens"]:
            yield s, as_agent_sent(trace, s)


def options(p: Platform, traces: list[dict[str, Any]]) -> dict[str, Any]:
    """What there is to change: fields by size, steps, changing lines, models. Names and sizes only."""
    own = {r["name"] for r in p.store.rows(sa.select(specialist.c.name))}  # made for certain steps, so not for others
    fields: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    steps: dict[str, int] = defaultdict(int)
    seen_results = set()
    for i, trace in enumerate(traces):
        for s, body in _calls(trace):
            steps[s["step_type"]] += 1
            names = tool_names(body["messages"])
            for m in body["messages"]:
                key = (i, m.get("tool_call_id"))
                if m["role"] != "tool" or key in seen_results:
                    continue
                seen_results.add(key)
                obj = loads(m["content"])
                for k, v in obj.items() if isinstance(obj, dict) else ():
                    fields[names.get(m["tool_call_id"], "?")][k].append(len(str(v)) // 4)
    return {
        "tasks": len(traces),
        "tools": [
            {"tool": t, "fields": sorted(({"field": k, "tokens": sum(v) / len(v)} for k, v in fs.items()),
                                         key=lambda f: -f["tokens"])}
            for t, fs in sorted(fields.items())
        ],
        "steps": [{"step_type": k, "calls_per_task": n / len(traces)} for k, n in steps.items()],
        "changing_text": patterns(p),
        "models": [{"model": n, "size": m.size, "own": n in own} for n, m in p.catalog.models.items() if m.approved_for_customer_data],
    }  # fmt: skip


def patterns(p: Platform) -> list[str]:
    row = p.store.one(sa.select(report.c.record).where(report.c.domain == p.adapter.name))
    causes = row["record"]["cache_misses"]["causes"] if row else []
    found = {volatile_pattern(x) for c in causes if c["cause"] == "changing_text" for x in c["samples"]}
    return sorted(x for x in found if x)


def to_config(p: Platform, change: Change, opts: dict[str, Any]) -> Config:
    context: dict[str, Any] = {}
    known = {t["tool"]: [f["field"] for f in t["fields"]] for t in opts["tools"]}
    keep = {}
    for tool, drop in change.drop_fields.items():
        if tool not in known or not set(drop) <= set(known[tool]):
            raise Refused(f"no such tool or field: {tool}")
        if drop:
            keep[tool] = sorted(set(known[tool]) - set(drop))
            if not keep[tool]:
                raise Refused(f"at least one field of {tool} has to stay")
    if keep:
        context["tool_fields"] = keep
    if change.move_changing_text:
        if not opts["changing_text"]:
            raise Refused("the waste report found no changing text to move")
        context["volatile_patterns"] = opts["changing_text"]
    if change.fixed_order:
        context["sort_tools"] = True
    if change.compact_after:
        per_task = max(1, round(sum(s["calls_per_task"] for s in opts["steps"])))
        context["compaction"] = Compaction(after_calls=change.compact_after, expected_calls_per_task=per_task)
    body: dict[str, Any] = {"context": context}
    if change.model:
        p.catalog.approved(change.model)
        body["model"] = change.model
    if change.small_model and change.small_steps:
        p.catalog.approved(change.small_model)
        body["routing"] = {"small_model": change.small_model, "small_steps": {"chosen": sorted(change.small_steps)}}
    made = Config.model_validate({"config_id": "x", **body})
    if not made.changes_requests:
        raise Refused("nothing has been changed yet")
    return made.model_copy(update={"config_id": PREFIX + made.hash[:8], "description": _describe(change)})


def _describe(c: Change) -> str:
    parts = [f"leave out {', '.join(f)} from {t}" for t, f in c.drop_fields.items() if f]
    parts += ["move changing text to the end"] if c.move_changing_text else []
    parts += ["fixed order of tools and fields"] if c.fixed_order else []
    parts += [f"shorten results after {c.compact_after} more calls"] if c.compact_after else []
    parts += [f"use {c.model} for every step"] if c.model else []
    parts += [f"use {c.small_model} for {', '.join(c.small_steps)}"] if c.small_model and c.small_steps else []
    text = "; ".join(parts)
    return text[:1].upper() + text[1:]


# -- the quick estimate --------------------------------------------------------------------


def estimate(traces: list[dict[str, Any]], cfg: Config, catalog: Catalog) -> dict[str, Any]:
    now, then = _price(traces, Config(config_id="as-is"), catalog), _price(traces, cfg, catalog)
    billed = sum(s["cost"] for t in traces for s in t["steps"] if s["cost"]) / len(traces)
    return {
        "tasks": len(traces), "billed": billed, "now": now, "then": then,
        "cut": 1 - then["cost"] / now["cost"] if now["cost"] else None,
        # How well the same method reproduces the known bill. A large gap means: do not trust the estimate.
        "error": now["cost"] / billed - 1 if billed else None,
    }  # fmt: skip


def _price(traces: list[dict[str, Any]], cfg: Config, catalog: Catalog) -> dict[str, Any]:
    engine = Engine(catalog, Transport(), lambda text: format(hash(text) & (2**64 - 1), "016x"))
    total = {"cost": 0.0, "input": 0.0, "cached": 0.0}
    parts: dict[str, float] = defaultdict(float)
    # What each model last saw: by an earlier task (a shared prompt start) and by this one.
    across: dict[str, tuple[float, str]] = {}
    keep_s = 86400 if cfg.cache.retention == "24h" else LONG_GAP_S
    for trace in traces:
        state, mine = RunState(cfg), {}
        for s, body in _calls(trace):
            wanted = cfg.model or body["model"]
            model = pick_model(s["step_type"], cfg.routing, [], wanted)
            sent = engine.rewrite(state, body, s["step_type"], model, {}) if cfg.changes_requests else body
            text = "".join(u[1] for u in _units(sent))
            # Tokens per character, from what the provider counted for the call as it was really sent.
            rate = s["input_tokens"] / max(1, sum(len(u[1]) for u in _units(unpack(trace, s["sent"]))))
            tokens = len(text) * rate
            seen = [x for x in (mine.get(model), across.get(model)) if x and s["at"] - x[0] <= keep_s]
            cached = max((len(commonprefix([x[1], text])) for x in seen), default=0) * rate
            cached = cached if cached >= MIN_CACHED else 0
            total["cost"] += catalog.models[model].prices.cost(tokens, cached, s["output_tokens"])
            total["input"] += tokens
            total["cached"] += cached
            state.warm[model] = int(tokens)
            state.answers += 1
            if model not in mine:
                across[model] = (s["at"], text)
            mine[model] = (s["at"], text)
            for part, size in _parts(sent).items():
                parts[part] += size * rate
    n = len(traces)
    return {**{k: v / n for k, v in total.items()},
            "parts": {k: v / n for k, v in sorted(parts.items(), key=lambda kv: -kv[1])}}  # fmt: skip


def _parts(body: dict[str, Any]) -> dict[str, int]:
    """What the context is made of, in characters."""
    names, out = tool_names(body["messages"]), defaultdict(int)
    out["tool descriptions"] = sum(len(u[1]) for u in _units({**body, "messages": []}))
    for m in body["messages"]:
        size = sum(len(u[1]) for u in _units({"messages": [m]}))
        if m["role"] == "tool":
            out[f"results of {names.get(m['tool_call_id'], '?')}"] += size
        else:
            out[{"system": "instructions", "developer": "instructions", "user": "user messages"}
                .get(m["role"], "the agent's own messages")] += size  # fmt: skip
    return {k: v for k, v in out.items() if v}


# -- the real test -------------------------------------------------------------------------


def start_test(p: Platform, cfg: Config, name: str) -> dict[str, Any]:
    """Queue a replay on the development set; `agenteval worker` carries it out."""
    from gateway.tracker import PLAIN
    from replay.runner import start_evaluation

    if p.store.get_dataset(name)["kind"] != "dev":
        raise Refused("what-if tests may not use up a test set")
    p.store.add_config(PLAIN)
    p.store.add_config(cfg)
    if _latest(p, name, cfg.config_id):
        raise Refused("this exact change has already been tested; see below")
    base = _latest(p, name, "as-is")
    repeats = base["repeats"] if base else 1
    if base is None:
        start_evaluation(p.store, p.adapter, name, "as-is", repeats)
    return {"eval_id": start_evaluation(p.store, p.adapter, name, cfg.config_id, repeats), "config": cfg.config_id}


def _latest(p: Platform, name: str, config_id: str) -> dict[str, Any] | None:
    q = sa.select(evaluation).where(evaluation.c.dataset == name, evaluation.c.config_id == config_id)
    return p.store.one(q.order_by(evaluation.c.created_at.desc()))


@lru_cache(64)
def _finished(p: Platform, base: str, cand: str, policy: Policy) -> dict[str, Any]:
    return compare(p.store, base, cand, policy)


def results(p: Platform, policy: Policy) -> list[dict[str, Any]]:
    q = sa.select(evaluation, config.c.body).join(config, config.c.config_id == evaluation.c.config_id)
    out = []
    for ev in p.store.rows(q.where(evaluation.c.config_id.startswith(PREFIX)).order_by(evaluation.c.created_at.desc())):
        if p.store.get_dataset(ev["dataset"])["domain"] != p.adapter.name:
            continue
        base = _latest(p, ev["dataset"], "as-is")
        left = p.store.pending_jobs(ev["eval_id"]) + p.store.pending_jobs(base["eval_id"])
        row = {"config": ev["config_id"], "what": ev["body"]["description"], "at": ev["created_at"], "left": left}
        if not left:
            r = _finished(p, base["eval_id"], ev["eval_id"], policy)
            row |= {"result": r["result"], "cost": r["cost"], "success": r["success"],
                    "failed": [c["detail"] for c in r["checks"].values() if not c["passed"]]}  # fmt: skip
        out.append(row)
    return out

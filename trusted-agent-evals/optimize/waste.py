"""Find: where an agent's money goes, and how much of it is avoidable."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from os.path import commonprefix
from statistics import median
from typing import Any

import sqlalchemy as sa

from adapters.base import Adapter
from core.config import Catalog, step_matches
from core.context import tool_names
from core.store import Store, run
from core.trace import loads, unpack

NOISE_TOKENS = 256  # caches work in blocks, so small gaps are not waste
LONG_GAP_S = 300
LARGE_RESULT, STALE_RESENDS, MISS_SHARE = 2000, 5, 0.10
BULKY_FIELD = 500


def _units(body: dict[str, Any]) -> list[tuple[str, str, str, str | None]]:
    """The prompt in the order a cache sees it: (kind, exact text, text with field order removed, call id)."""
    out = [("tools", json.dumps(t), json.dumps(t, sort_keys=True), None) for t in body.get("tools") or []]
    for m in body["messages"]:
        text = m.get("content") or ""
        text = text if isinstance(text, str) else json.dumps(text)
        if m["role"] in ("system", "developer"):
            out += [("system", line + "\n", line, None) for line in text.split("\n")]
            continue
        calls = json.dumps(m["tool_calls"]) if m.get("tool_calls") else ""
        obj = loads(text) if text[:1] in ("{", "[") else None
        same = json.dumps(obj, sort_keys=True) if isinstance(obj, dict | list) else text
        out.append(("message", f"{m['role']}:{text}{calls}\n", f"{m['role']}:{same}{calls}", m.get("tool_call_id")))
    return out


def compare_calls(prev: dict[str, Any], cur: dict[str, Any]) -> dict[str, Any]:
    """Characters of `cur` that a cache could reuse from `prev`: as sent, and at best.

    Counting only the identical start, as sent, would miss the largest waste of all: when a timestamp
    changes near the top, the identical start is short, so nothing looks missed. `possible` therefore
    counts every part of the earlier prompt that comes back, wherever it is.
    """
    a, b = _units(prev), _units(cur)
    i = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x[1] != y[1]), min(len(a), len(b)))
    same = sum(len(u[1]) for u in b[:i])
    cause, sample = None, None
    if i < min(len(a), len(b)):
        same += len(commonprefix([a[i][1], b[i][1]]))
        kind = b[i][0]
        if kind in ("tools", "system"):
            mine = [Counter(u[2] for u in us if u[0] == kind) for us in (a, b)]
            cause = "unstable_order" if mine[0] == mine[1] else "changing_text"
            gone = mine[1] - mine[0]
            sample = [u[2] for u in b if u[0] == kind and gone[u[2]]][:5] if cause == "changing_text" else None
        else:
            cause = "unstable_order" if a[i][2] == b[i][2] else "history_rewritten"
    left = Counter(u[2] for u in a)
    before = {u[3]: len(u[1]) for u in a if u[3]}
    possible = 0
    for u in b:
        if left[u[2]] > 0:
            left[u[2]] -= 1
            possible += len(u[1])
        elif u[3] in before:  # the same tool result, edited since: it could have stayed as it was
            possible += min(len(u[1]), before[u[3]])
    return {"same": same, "possible": max(possible, same), "size": sum(len(u[1]) for u in b),
            "cause": cause, "sample": sample}  # fmt: skip


def analyse(traces: Iterable[dict[str, Any]], catalog: Catalog, adapter: Adapter) -> dict[str, Any]:
    causes: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"tokens": 0.0, "cost": 0.0, "calls": 0, "samples": Counter()}
    )
    steps: dict[tuple[str, str], dict[str, Any]] = {}
    large: dict[str, dict[str, Any]] = {}
    stale: dict[str, dict[str, float]] = defaultdict(lambda: {"results": 0, "resends": 0, "cost": 0.0})
    total, tasks, lengths = {"input": 0, "cached": 0, "output": 0, "cost": 0.0}, 0, []

    for trace in traces:
        tasks += 1
        by_model: dict[str, tuple[dict, dict]] = {}
        before = None
        resent: Counter[str] = Counter()
        lengths.append(sum(s["status"] == 200 and not s["escalated"] for s in trace["steps"]))
        for s in trace["steps"]:
            if s["status"] != 200 or s["input_tokens"] is None:
                continue
            body = unpack(trace, s["sent"])
            price = catalog.models[s["model"]].prices
            total["input"] += s["input_tokens"]
            total["cached"] += s["cached_tokens"]
            total["output"] += s["output_tokens"]
            total["cost"] += s["cost"]
            _count_step(steps, s, adapter)

            prev = by_model.get(s["model"]) or before
            if prev:
                d = compare_calls(prev[1], body)
                per_char = s["input_tokens"] / max(1, d["size"])
                same, possible = d["same"] * per_char, d["possible"] * per_char
                switched = s["model"] not in by_model
                unserved = same - s["cached_tokens"]  # identical text the provider still charged for
                if switched:
                    found = [("routed_elsewhere", possible - s["cached_tokens"], None)]
                else:
                    idle = s["at"] - prev[0]["at"] - prev[0]["latency_ms"] / 1000
                    found = [
                        ("expired" if idle > LONG_GAP_S else "routed_elsewhere", unserved, None),
                        (d["cause"], possible - max(same, s["cached_tokens"]), d["sample"]),
                    ]
                for cause, missed, sample in found:
                    if cause and missed > NOISE_TOKENS:
                        c = causes[cause]
                        c["tokens"] += missed
                        c["cost"] += missed * (price.uncached - price.cached) / 1e6
                        c["calls"] += 1
                        c["samples"].update(sample or [])
            by_model[s["model"]] = before = (s, body)

            rate = (s["cost"] - s["output_tokens"] * price.output / 1e6) / max(1, s["input_tokens"])
            names = tool_names(body["messages"])
            for m in body["messages"]:
                if m["role"] != "tool" or not isinstance(m["content"], str):
                    continue
                tool, size = names.get(m["tool_call_id"], "?"), len(m["content"]) / 4
                times = resent[m["tool_call_id"]]
                resent[m["tool_call_id"]] += 1
                if times == 0:
                    _measure_result(large, tool, m["content"], size)
                if size > LARGE_RESULT:
                    large[tool]["cost"] += size * rate
                if times >= STALE_RESENDS:
                    stale[tool]["results"] += times == STALE_RESENDS
                    stale[tool]["resends"] += 1
                    stale[tool]["cost"] += size * rate

    missed = sum(c["tokens"] for c in causes.values())
    n = max(1, tasks)
    return {
        "tasks": tasks,
        "cost_per_task": total["cost"] / n,
        "input_per_task": total["input"] / n,
        "cache_hit": total["cached"] / total["input"] if total["input"] else None,
        "calls_per_task": median(lengths) if lengths else 0,
        "cache_misses": {
            "flagged": missed > MISS_SHARE * total["input"],
            "share_of_input": missed / total["input"] if total["input"] else 0,
            "causes": [
                {"cause": k, "tokens_per_task": c["tokens"] / n, "cost_per_task": c["cost"] / n, "calls": c["calls"],
                 "samples": [t for t, _ in c["samples"].most_common(200)], "inferred": k == "routed_elsewhere"}
                for k, c in sorted(causes.items(), key=lambda kv: -kv[1]["cost"])
            ],
        },
        "large_results": [
            {"tool": t, "largest_tokens": v["max"], "cost_per_task": v["cost"] / n, "keep": keep, "drop": drop}
            for t, v in large.items() if v["max"] > LARGE_RESULT
            for keep, drop in [_split_fields(v)]
        ],
        "stale_history": [
            {"tool": t, "results": int(v["results"]), "resends": int(v["resends"]), "cost_per_task": v["cost"] / n}
            for t, v in stale.items()
        ],
        "steps": [
            {**v, "step_type": st, "model": m, "calls_per_task": v["calls"] / n, "cost_per_task": v["cost"] / n,
             "share": v["cost"] / total["cost"] if total["cost"] else 0,
             "expensive_routine": v["routine"] and catalog.models[m].size == "large"}
            for (st, m), v in sorted(steps.items(), key=lambda kv: -kv[1]["cost"])
        ],
    }  # fmt: skip


def _count_step(steps, s, adapter) -> None:
    v = steps.setdefault((s["step_type"], s["model"]), {
        "calls": 0, "input": 0, "cached": 0, "output": 0, "cost": 0.0, "routine": True})  # fmt: skip
    v["calls"] += 1
    v["input"] += s["input_tokens"]
    v["cached"] += s["cached_tokens"]
    v["output"] += s["output_tokens"]
    v["cost"] += s["cost"]
    if any(step_matches(p, s["step_type"]) for p in adapter.domain.routine_steps):
        return
    # Without a hint, a step is routine only if all it ever does is ask for more reading.
    calls = s["response"]["choices"][0]["message"].get("tool_calls") or []
    v["routine"] &= bool(calls) and all(
        adapter.kind(c["function"]["name"]) == "read" and c["function"]["name"] not in adapter.domain.delegates
        for c in calls
    )


def _measure_result(large, tool, text, size) -> None:
    v = large.setdefault(tool, {"max": 0, "cost": 0.0, "seen": 0, "fields": defaultdict(float)})
    v["max"], v["seen"] = max(v["max"], int(size)), v["seen"] + 1
    obj = loads(text)
    if isinstance(obj, dict):
        for k, x in obj.items():
            v["fields"][k] += len(json.dumps(x)) / 4


def _split_fields(v) -> tuple[list[str], list[str]]:
    size = {k: total / v["seen"] for k, total in v["fields"].items()}
    drop = sorted(k for k, x in size.items() if x > BULKY_FIELD)
    return sorted(k for k in size if k not in drop and k not in ("_trimmed", "_compacted")), drop


def volatile_pattern(line: str) -> str | None:
    """'Current time: 10:02' -> '^Current time:'. None if nothing stable starts the line."""
    label = re.match(r"\s*([A-Za-z][\w \-]{1,40}?)\s*[:=]", line) or re.match(
        r"\s*([A-Za-z][A-Za-z \-]{3,40}?)\s+\S*\d", line
    )
    return (
        "^"
        + re.escape(line[: label.end(1)]).replace(r"\ ", " ")
        + (":" if ":" in line[label.end(1) : label.end(1) + 2] else "")
        if label
        else None
    )


def traces_for(store: Store, dataset: str) -> Iterable[dict[str, Any]]:
    """What really happened on these tasks, or the as-is replay where there is no live trace."""
    for t in store.dataset_tasks(dataset):
        q = sa.select(run.c.run_id).where(run.c.task_id == t, run.c.config_id == "as-is", run.c.kind != "attack",
                                          run.c.status == "done")  # fmt: skip
        row = store.one(q.order_by(run.c.kind, run.c.started_at))  # 'live' sorts before 'replay'
        if row:
            yield store.get_trace(row["run_id"])

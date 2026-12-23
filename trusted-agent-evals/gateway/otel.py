"""Send run and step spans to an OpenTelemetry collector (OTLP over HTTP, JSON). Never any content."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any

import httpx
import sqlalchemy as sa

from core.store import Store, now, run, step, task

KINDS = {bool: "boolValue", int: "intValue", float: "doubleValue", str: "stringValue"}


def _attrs(values: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"key": k, "value": {KINDS[type(v)]: str(v) if type(v) is int else v}}
        for k, v in values.items()
        if v is not None
    ]


def _id(text: str, chars: int) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:chars]  # stable, so sending twice is recognisable


def spans(store: Store, since: datetime) -> list[dict[str, Any]]:
    q = sa.select(run, task.c.agent_id, task.c.domain).join(task, task.c.task_id == run.c.task_id)
    out = []
    for r in store.rows(q.where(run.c.kind == "live", run.c.updated_at >= since)):
        start = _nano(r["started_at"])
        trace_id, root = _id("run:" + r["run_id"], 32), _id("root:" + r["run_id"], 16)
        steps = store.rows(sa.select(step).where(step.c.run_id == r["run_id"]).order_by(step.c.order))
        at = start
        for s in steps:
            end = at + s["latency_ms"] * 1_000_000
            out.append({
                "traceId": trace_id, "spanId": _id(f"{r['run_id']}:{s['order']}", 16), "parentSpanId": root,
                "name": f"chat {s['model']}", "kind": 3, "startTimeUnixNano": str(at), "endTimeUnixNano": str(end),
                "status": {"code": 1 if s["status"] == 200 else 2},
                "attributes": _attrs({
                    "gen_ai.operation.name": "chat", "gen_ai.request.model": s["failover_from"] or s["model"],
                    "gen_ai.response.model": s["model"], "gen_ai.usage.input_tokens": s["input_tokens"],
                    "gen_ai.usage.output_tokens": s["output_tokens"],
                    "gen_ai.usage.cache_read.input_tokens": s["cached_tokens"],
                    "agenteval.step_type": s["step_type"], "agenteval.cost_usd": s["cost"],
                    "agenteval.failed_over": bool(s["failover_from"]),
                }),
            })  # fmt: skip
            at = end
        out.append({
            "traceId": trace_id, "spanId": root, "name": f"invoke_agent {r['domain']}", "kind": 1,
            "startTimeUnixNano": str(start), "endTimeUnixNano": str(at), "status": {"code": 0},
            "attributes": _attrs({
                "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.id": r["agent_id"],
                "agenteval.task_id": r["task_id"], "agenteval.config": r["config_id"], "agenteval.cost_usd": r["cost"],
                "agenteval.passed": r["passed"], "agenteval.severity": r["severity"],
            }),
        })  # fmt: skip
    return out


def export(store: Store, endpoint: str, minutes: float, http: httpx.Client | None = None) -> int:
    found = spans(store, now() - timedelta(minutes=minutes))
    http = http or httpx.Client(timeout=30)
    for i in range(0, len(found), 500):
        body = {"resourceSpans": [{
            "resource": {"attributes": _attrs({"service.name": "agent-gateway"})},
            "scopeSpans": [{"scope": {"name": "agenteval"}, "spans": found[i : i + 500]}],
        }]}  # fmt: skip
        http.post(endpoint.rstrip("/") + "/v1/traces", json=body).raise_for_status()
    return len(found)


def _nano(at: datetime) -> int:
    from datetime import UTC

    return int((at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp() * 1e9)  # SQLite drops the zone

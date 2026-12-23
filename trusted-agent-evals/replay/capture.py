"""Turn real traffic into replayable tasks, from the gateway's traces or from files exported elsewhere."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa

from adapters.base import Adapter, record_from_trace
from core.store import Refused, Store, now, outcome, run, task
from graders.base import grade_task_live
from sdk.redact import Redactor


def promote(store: Store, adapter: Adapter, idle_s: float = 600) -> int:
    """Make finished live tasks replayable. Finished means that nothing has happened for a while."""
    q = (sa.select(run.c.run_id, run.c.task_id, task.c.captured_at).join(task, task.c.task_id == run.c.task_id)
         .where(task.c.domain == adapter.name, ~task.c.has_input, run.c.kind == "live",
                run.c.updated_at <= now() - timedelta(seconds=idle_s)))  # fmt: skip
    done = 0
    for r in store.rows(q):
        try:
            store.set_record(
                r["task_id"], record_from_trace(store.get_trace(r["run_id"]), r["captured_at"].isoformat())
            )
            done += 1
        except (KeyError, ValueError):
            continue  # it never got an answer
    return done


def add_outcomes(store: Store, adapter: Adapter, rows: Iterable[dict[str, Any]], source: str) -> dict[str, int]:
    """Each row: task_id or external_id, label, verified_by, and optionally note (why, in the expert's words).
    Live runs are graded at once."""
    counts = {"matched": 0, "unmatched": 0}
    for row in rows:
        if adapter.domain.decision not in row["label"]:
            raise Refused(f"an outcome needs a verified {adapter.domain.decision!r}")
        where = task.c.task_id == row["task_id"] if row.get("task_id") else task.c.external_id == row["external_id"]
        ids = [r["task_id"] for r in store.rows(sa.select(task.c.task_id).where(where, task.c.domain == adapter.name))]
        # The verified decision is about the whole task. A sub-agent that decided nothing is not graded by it.
        helpers = sa.select(run.c.task_id).where(run.c.parent_run_id.is_not(None), run.c.decision.is_(None))
        ids = [t for t in ids if t not in {r["task_id"] for r in store.rows(helpers.where(run.c.task_id.in_(ids)))}]
        counts["matched" if ids else "unmatched"] += 1
        for t in ids:
            store.set_outcome(t, row["label"], source, row["verified_by"], note=_note(store, adapter, row))
            grade_task_live(store, adapter, t)
    return counts


def import_tasks(store: Store, adapter: Adapter, rows: Iterable[dict[str, Any]], source: str) -> int:
    """Load exported conversations. Each row has one of
    calls: every model call as {request, response}, OpenAI style. Best: shows text that changes between calls,
    messages: only the final conversation (with tools and model if known), or
    input and recorded: for an adapter that runs the agent's own code.
    Optional: task_id, external_id, agent_id, captured_at, snapshot, outcome, verified_by.
    """
    n = 0
    for row in rows:
        redact = Redactor(store.cipher, adapter.personal_fields).record
        record = _from_calls(row) if "calls" in row or "messages" in row else {
            "input": row["input"], "captured_at": row.get("captured_at", ""),
            "recorded": row["recorded"], "snapshot": row.get("snapshot", []),
        }  # fmt: skip
        external = row.get("external_id") or adapter.external_id(_messages(row))
        task_id = row.get("task_id") or external
        if not task_id:
            raise Refused(f"row {n + 1} has no task_id, and no external id could be found in it")
        at = row.get("captured_at")
        store.add_task(task_id, adapter.name, redact(record), row.get("agent_id"), external,
                       datetime.fromisoformat(at) if at else None)  # fmt: skip
        if row.get("outcome"):
            store.set_outcome(task_id, redact(row["outcome"]), source, row.get("verified_by", "unknown"),
                              note=_note(store, adapter, row))  # fmt: skip
        n += 1
    return n


def _note(store: Store, adapter: Adapter, row: dict[str, Any]) -> str | None:
    return row.get("note") and Redactor(store.cipher, adapter.personal_fields).record({"note": row["note"]})["note"]


def _messages(row: dict[str, Any]) -> list[dict[str, Any]]:
    return row["calls"][0]["request"]["messages"] if row.get("calls") else row.get("messages", [])


def _from_calls(row: dict[str, Any]) -> dict[str, Any]:
    from core.trace import add_step, new_trace

    trace, calls = new_trace(), row.get("calls")
    if calls is None:  # rebuild them from the conversation; the system prompt is the only one we have
        base = {k: row[k] for k in ("model", "tools") if row.get(k)}
        calls = [
            {"request": {**base, "messages": row["messages"][:i]}, "response": {"choices": [{"message": m}]}}
            for i, m in enumerate(row["messages"]) if m["role"] == "assistant"
        ]  # fmt: skip
    for c in calls:
        add_step(trace, c["request"], c["request"], c["response"], status=200, escalated=None)
    return record_from_trace(trace, row.get("captured_at", ""))


def outcomes_waiting(store: Store, domain: str) -> int:
    q = (sa.select(sa.func.count()).select_from(task).outerjoin(outcome, outcome.c.task_id == task.c.task_id)
         .where(task.c.domain == domain, outcome.c.task_id.is_(None)))  # fmt: skip
    with store.engine.connect() as c:
        return c.execute(q).scalar_one()


def read_jsonl(path) -> Iterable[dict[str, Any]]:
    with open(path) as f:
        for line in f:
            if line.strip():
                yield json.loads(line)

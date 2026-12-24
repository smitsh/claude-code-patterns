"""Invent the cases that past work never contained: right at a limit, or with two rules pulling different ways.

Each one is a finished, redacted task with a few facts changed. The rulebook proposes the right answer, but a case
counts only after a person has confirmed it. Invented cases are kept apart from real work: they never enter a
development or test set, and never count towards savings or success rates.
"""

from __future__ import annotations

import copy
import uuid
from typing import Any

import sqlalchemy as sa

from core.config import Config
from core.platform import Platform
from core.store import Refused, dataset, dataset_task, edge, now
from graders import rulebook
from graders.rulebook import Rule, applies

LIMIT = 40


def _domain(p: Platform) -> str:
    return p.adapter.name + "#invented"  # every query about real work filters on the plain name


def invent(p: Platform, by: str) -> int:
    """Propose cases for every exact rule that is in force. Returns how many are new."""
    book = rulebook.current(p)
    if not book:
        raise Refused("approve a rulebook first: its limits show where the difficult cases are")
    rules = [r for r in book["rules"] if r.exact]
    past = rulebook._past(p, 200)
    if not past or not rules:
        raise Refused("this needs at least one exact rule and some finished tasks with a verified outcome")
    have = {r["what"] for r in p.store.rows(sa.select(edge.c.what).where(edge.c.domain == p.adapter.name))}
    # Start from tasks that no rule touches, so that only the changed facts matter.
    plain = [t for t in past if all(applies(r, t["facts"]) is False for r in rules)] or past
    made = 0
    for i, (what, changes) in enumerate(_ideas(rules)):
        base = plain[i % len(plain)]
        if what in have or len(have) >= LIMIT or not all(f.split(".")[0] in base["facts"] for f in changes):
            continue
        record = copy.deepcopy(p.store.get_record(base["task_id"]))
        for fact, value in changes.items():
            tool, field = fact.split(".", 1)
            for c in record["recorded"]:
                if c["tool"] == tool and isinstance(c["result"], dict):
                    c["result"][field] = value
        facts = rulebook.facts_of(record["recorded"])
        first = next((r for r in rules if applies(r, facts)), None)
        proposed = first.expect[0] if first and len(first.expect) == 1 else None if first else base["verified"]
        tid = uuid.uuid4().hex
        p.store.add_task(tid, _domain(p), record, agent_id="invented")
        p.store.write(edge.insert().values(
            task_id=tid, domain=p.adapter.name, what=what, changes=changes, proposed=proposed,
            because=first.text if first else "No rule applies, so the usual decision stands.", status="proposed",
            created_at=now(), created_by=by))  # fmt: skip
        have.add(what)
        made += 1
    return made


def _ideas(rules: list[Rule]):
    """(description, changed facts)"""
    for r in rules:
        for c in r.when:
            if c.than_fact or isinstance(c.value, bool) or not isinstance(c.value, int | float):
                continue
            unit = 1 if isinstance(c.value, int) else 0.01
            for shift, words in ((-unit, "just under"), (0, "exactly"), (unit, "just over")):
                if c.value >= 0 > c.value + shift:
                    continue  # amounts and counts that are never negative
                yield f"{c.fact} is {words} {c.value:,}", {c.fact: c.value + shift}
    for i, a in enumerate(rules):
        for b in rules[i + 1 :]:
            x, y = _satisfy(a), _satisfy(b)
            if x and y and not set(x) & set(y) and not set(a.expect) & set(b.expect):
                yield f'Two rules at once: "{a.text}" and "{b.text}"', x | y


def _satisfy(r: Rule) -> dict[str, Any] | None:
    out = {}
    for c in r.when:
        if c.than_fact or c.op == "!=":
            return None
        number = isinstance(c.value, int | float) and not isinstance(c.value, bool)
        out[c.fact] = c.value + {">": 1, "<": -1}.get(c.op, 0) if number else c.value
    return out


def confirm(p: Platform, task_id: str, decision: str | None, by: str) -> None:
    """A person says what the right answer is, or that the case makes no sense (None)."""
    row = p.store.one(sa.select(edge).where(edge.c.task_id == task_id, edge.c.domain == p.adapter.name))
    if row is None or row["status"] != "proposed":
        raise Refused("this case is no longer waiting")
    if decision is not None and decision not in p.adapter.domain.decisions:
        raise Refused(f"{decision!r} is not a decision that this agent can take")
    p.store.write(edge.update().where(edge.c.task_id == task_id).values(
        status="confirmed" if decision else "dropped", decided=decision, decided_by=by))  # fmt: skip
    if decision:
        p.store.set_outcome(task_id, {p.adapter.domain.decision: decision}, "invented case", by)


def test(p: Platform, config_id: str | None = None, processes: int = 1) -> dict[str, Any]:
    """Run a setup on the confirmed cases. Every wrong answer matters; there is no pass rate to hide behind."""
    from replay.evaluate import evaluate

    confirmed = [r["task_id"] for r in p.store.rows(sa.select(edge.c.task_id).where(
        edge.c.domain == p.adapter.name, edge.c.status == "confirmed"))]  # fmt: skip
    if not confirmed:
        raise Refused("no invented case has been confirmed yet")
    active = config_id or p.store.registry()["active"] or "as-is"
    cfg = (
        p.store.get_config(active)
        if active != "as-is"
        else Config(config_id="as-is", description="The agent exactly as it is today.")
    )
    name = f"{p.adapter.name}-invented-{uuid.uuid4().hex[:6]}"
    with p.store.engine.begin() as c:
        c.execute(dataset.insert().values(name=name, domain=_domain(p), kind="invented", hash="", created_at=now()))
        c.execute(dataset_task.insert(), [{"dataset": name, "task_id": t} for t in confirmed])
    eval_id = evaluate(p, name, cfg, 1, processes)
    results = {r["task_id"]: r for r in p.store.eval_runs(eval_id) if r["kind"] == "replay"}
    for t, r in results.items():
        p.store.write(edge.update().where(edge.c.task_id == t).values(
            last={"config": active, "decision": r["decision"], "passed": r["passed"], "status": r["status"],
                  "run_id": r["run_id"]}))  # fmt: skip
    right = sum(r["passed"] is True for r in results.values())
    return {"config": active, "cases": len(confirmed), "right": right}


def listing(p: Platform) -> list[dict[str, Any]]:
    order = sa.case((edge.c.status == "proposed", 0), else_=1)
    return p.store.rows(
        sa.select(edge).where(edge.c.domain == p.adapter.name).order_by(order, edge.c.created_at, edge.c.what)
    )

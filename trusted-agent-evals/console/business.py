"""Results in business terms. The company's own figures go in; every figure that comes out says how it was made."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import sqlalchemy as sa
from pydantic import Field

from core.config import Strict
from core.platform import Platform
from core.store import hold, now, run, setting, task

DAYS = 30


class Inputs(Strict):
    """What only the business knows. Zero means not given, and is left out of the sums."""

    hourly_cost: float = Field(0, ge=0)  # of the staff who would otherwise do the work
    minutes_per_case: float = Field(0, ge=0)  # for a person to do one from start to end
    minutes_per_review: float = Field(0, ge=0)  # to allow or refuse one held action
    minutes_per_rework: float = Field(0, ge=0)  # to put one wrong answer right
    cost_per_severe_error: float = Field(0, ge=0)
    cases_per_month: float = Field(0, ge=0)  # zero: go by the last week's pace
    fee_per_month: float = Field(0, ge=0)  # what this platform costs to buy
    platform_per_month: float = Field(0, ge=0)  # and to run: servers, database, storage


def inputs(p: Platform) -> Inputs:
    row = p.store.one(sa.select(setting.c.value).where(setting.c.key == _key(p)))
    return Inputs.model_validate(row["value"]) if row else Inputs()


def save(p: Platform, values: Inputs, by: str) -> None:
    p.store.write(setting.delete().where(setting.c.key == _key(p)),
                  setting.insert().values(key=_key(p), value=values.model_dump(), by=by, at=now()))  # fmt: skip


def _key(p: Platform) -> str:
    return f"business:{p.adapter.name}"


def results(p: Platform) -> dict[str, Any]:
    i, d = inputs(p), p.adapter.domain
    since = now() - timedelta(days=DAYS)
    live = sa.and_(run.c.kind == "live", run.c.started_at >= since,
                   run.c.task_id.in_(sa.select(task.c.task_id).where(task.c.domain == p.adapter.name)))  # fmt: skip
    rows = p.store.rows(sa.select(run.c.run_id, run.c.parent_run_id, run.c.cost, run.c.passed, run.c.severity, run.c.decision)
                        .where(live))  # fmt: skip
    model_cost = sum(r["cost"] or 0 for r in rows)
    top = [r for r in rows if not r["parent_run_id"]]
    done = [r for r in top if r["decision"] is not None]
    verified = [r for r in done if r["passed"] is not None]
    handed = [r for r in done if r["decision"] in d.hands_over]
    alone_ok = sum(bool(r["passed"]) and r["decision"] not in d.hands_over for r in verified)
    wrong = sum(not r["passed"] for r in verified)
    severe = sum(r["severity"] is not None for r in verified)
    asked = p.store.one(
        sa.select(sa.func.count().label("n")).where(hold.c.at >= since, hold.c.status.in_(("approved", "rejected")))
    )["n"]
    # Unverified tasks are assumed to go the way of the verified ones.
    scale = len(done) / len(verified) if verified else 0
    resolved, rework, bad = alone_ok * scale, wrong * scale, severe * scale
    minute = i.hourly_cost / 60
    costs = {
        "models": model_cost, "reviews": asked * i.minutes_per_review * minute,
        "handed_over": len(handed) * i.minutes_per_case * minute, "rework": rework * i.minutes_per_rework * minute,
        "severe": bad * i.cost_per_severe_error,
    }  # fmt: skip
    by_people = len(done) * i.minutes_per_case * minute
    ready = i.hourly_cost > 0 and i.minutes_per_case > 0
    total = sum(costs.values())
    hours = (len(done) * i.minutes_per_case - len(handed) * i.minutes_per_case - asked * i.minutes_per_review
             - rework * i.minutes_per_rework) / 60  # fmt: skip
    return {
        "inputs": i.model_dump(), "ready": ready, "window_days": DAYS, "cases": len(done), "unfinished": len(top) - len(done),
        "verified": len(verified), "resolved": resolved, "handed_over": len(handed), "rework": rework, "severe": bad, "reviews": asked,
        "costs": costs, "total": total, "per_resolved": total / resolved if resolved else None,
        "model_cost_per_case": model_cost / len(done) if done else None,
        "by_people": by_people, "saved": by_people - total if ready else None, "hours_saved": hours if ready else None,
        "simulated": p.simulated,
    }  # fmt: skip

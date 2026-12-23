"""Does all this pay for itself? Everything the platform spends to find and prove savings is charged against them."""

from __future__ import annotations

import math
from datetime import timedelta
from typing import Any

import sqlalchemy as sa

from core.platform import Platform
from core.store import Refused, Store, now, overhead, run, specialist, task

DAYS = 30


def charge(store: Store, domain: str, what: str, usd: float) -> None:
    store.write(overhead.insert().values(domain=domain, at=now(), what=what, usd=usd))


def charge_call(p: Platform, model: str, reply: dict[str, Any], what: str) -> None:
    """One of our own model calls, such as drafting a rubric."""
    charge(p.store, p.adapter.name, what, p.catalog.models[model].prices.of(reply.get("usage")))


def monthly_cases(p: Platform) -> float:
    """What the company says it handles, or else the last week's pace."""
    from console.business import inputs

    if given := inputs(p).cases_per_month:
        return given
    ours = task.c.domain == p.adapter.name, run.c.kind == "live", run.c.parent_run_id.is_(None)
    q = sa.select(sa.func.count(sa.distinct(run.c.task_id)).label("n"), sa.func.min(run.c.started_at).label("first"))
    row = p.store.one(
        q.join(task, task.c.task_id == run.c.task_id).where(*ours, run.c.started_at > now() - timedelta(days=7))
    )
    if not row or not row["n"]:
        return 0.0
    first = row["first"] if row["first"].tzinfo else row["first"].replace(tzinfo=now().tzinfo)
    return row["n"] / min(7.0, max(1.0, (now() - first).total_seconds() / 86400)) * 30


def payback_days(p: Platform, spend: float, saved_per_month: float) -> float:
    return math.inf if saved_per_month <= 0 else spend / saved_per_month * 30


def check(p: Platform, spend: float, saved_per_month: float, what: str) -> float | None:
    """Refuse work that would take too long to earn back what it costs. None if the volume isn't known yet."""
    from optimize import ops

    if not monthly_cases(p):
        return None
    days, limit = payback_days(p, spend, saved_per_month), ops.load(p.settings.ops_policy).max_payback_days
    if days > limit:
        took = (
            "would never earn that back" if math.isinf(days) else f"would take about {days:,.0f} days to earn that back"
        )
        raise Refused(f"{what} would cost about ${spend:,.2f} and {took} at {monthly_cases(p):,.0f} cases a month. "
                      f"The limit is {limit} days, so nothing was spent. A person can still ask for it.")  # fmt: skip
    return days


def ledger(p: Platform) -> dict[str, Any]:
    """The last 30 days: what was saved on models, less everything spent to get there."""
    from console.business import inputs
    from console.data import overview

    i, o, since = inputs(p), overview(p), now() - timedelta(days=DAYS)
    ours = run.c.task_id.in_(sa.select(task.c.task_id).where(task.c.domain == p.adapter.name))
    replays = p.store.one(sa.select(sa.func.sum(run.c.cost).label("usd"), sa.func.count().label("n"))
                          .where(run.c.kind != "live", ours, run.c.started_at >= since))  # fmt: skip
    own = {r["what"]: r["usd"] for r in p.store.rows(sa.select(overhead.c.what, sa.func.sum(overhead.c.usd).label("usd")).where(
        overhead.c.domain == p.adapter.name, overhead.c.at >= since).group_by(overhead.c.what))}  # fmt: skip
    trained = p.store.rows(
        sa.select(specialist.c.record).where(specialist.c.domain == p.adapter.name, specialist.c.at >= since)
    )
    costs = {"replays": replays["usd"] or 0.0, "judge": own.pop("judge", 0.0), "drafting": sum(own.values()),
             "training": sum(r["record"]["training_cost"] for r in trained if r["record"].get("job") or r["record"].get("entry")),
             "running": i.platform_per_month * DAYS / 30, "fee": i.fee_per_month * DAYS / 30}  # fmt: skip
    saved = o["saving"]["so_far"] if o["saving"] else 0.0
    volume = monthly_cases(p)
    monthly = o["saving"]["per_task"] * volume if o["saving"] else 0.0
    once = costs["replays"] + costs["drafting"] + costs["training"]
    # Judging goes on with live traffic, and part of it belongs to replays; all of it is counted as running cost.
    steady = costs["judge"] + costs["running"] + costs["fee"]
    return {"window_days": DAYS, "saved": saved, "costs": costs, "net": saved - sum(costs.values()), "replays": replays["n"],
            "cases_per_month": volume, "given_volume": bool(i.cases_per_month), "monthly_saving": monthly, "monthly_costs": steady,
            "monthly_net": monthly - steady, "one_off": once,
            "payback_days": None if monthly <= steady else once / (monthly - steady) * 30,
            "break_even_cases": (steady + once / 12) / o["saving"]["per_task"] if o["saving"] and o["saving"]["per_task"] > 0 else None}  # fmt: skip

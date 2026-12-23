"""Take an approved change live as an experiment, not as a switch.

A small, random share of new tasks gets the change while the rest carry on as before, so both sides see the same
days and the same mix of work. The share grows in stages. Each stage needs enough verified tasks, enough time, and no
sign of harm; any clear sign of harm sends all new tasks back at once, without waiting for a person.
"""

from __future__ import annotations

import hashlib
import math
import uuid
from datetime import timedelta
from pathlib import Path
from statistics import NormalDist
from typing import Any

import sqlalchemy as sa
import yaml
from pydantic import Field

from core.config import Strict
from core.store import Refused, Store, decision, now, registry, rollout, run, step
from gate import stats
from gate.gate import check_approval

PLAIN_ID = "as-is"


class RolloutPolicy(Strict):
    stages: list[float] = Field(default=[0.05, 0.25, 0.5], min_length=1)  # shares of new tasks, before all of them
    min_verified: int = 100  # tasks with a verified outcome, on the new side, in each stage
    min_hours: float = 24  # per stage, so that a stage sees more than one part of the day
    margin: float = 0.03  # before the last step, success must be shown to be no worse than this
    alarm_confidence: float = 0.995  # how sure to be of harm before stepping back; looks are frequent, so be strict
    min_alarm_tasks: int = 10


def load(path: str | Path) -> RolloutPolicy:
    return RolloutPolicy.model_validate(yaml.safe_load(Path(path).read_text()) or {})


def current(store: Store) -> dict[str, Any] | None:
    return store.one(sa.select(rollout).where(rollout.c.status == "running"))


def start(store: Store, decision_id: str, by: str, policy: RolloutPolicy) -> dict[str, Any]:
    config_id, approve = check_approval(store, decision_id, by)
    if current(store):
        raise Refused("another change is being rolled out; wait for it or stop it first")
    control = store.registry()["active"] or PLAIN_ID
    if config_id == control:
        raise Refused(f"{config_id} is already live")
    at, rid = now(), uuid.uuid4().hex[:10]
    store.write(*approve, rollout.insert().values(
        rollout_id=rid, decision_id=decision_id, config_id=config_id, control=control, status="running", stage=0,
        share=policy.stages[0], started_at=at, stage_at=at, approved_by=by, record=[_event(at, policy.stages[0], "Started")],
    ))  # fmt: skip
    return current(store)


def pick(store: Store, task_id: str, active: str | None) -> str:
    """The config for a new task. The same task always lands on the same side."""
    r = current(store)
    if r and r["control"] == (active or PLAIN_ID):
        place = int(hashlib.sha256(f"{r['rollout_id']}:{task_id}".encode()).hexdigest()[:13], 16) / 16**13
        if place < r["share"]:
            return r["config_id"]
    return active or PLAIN_ID


def stop(store: Store, why: str, by: str | None = None) -> None:
    r = current(store)
    if r is None:
        raise Refused("nothing is being rolled out")
    _move(store, r, "stopped" if by else "reverted", 0.0, f"{why} ({by})" if by else why)


def tick(store: Store, policy: RolloutPolicy) -> str | None:
    """Look at the evidence and act on it. Safe to call often, and from several processes."""
    r = current(store)
    if r is None:
        return None
    n = numbers(store, r, policy)
    if n["alarms"]:
        return _move(store, r, "reverted", 0.0, "Stepped back: " + "; ".join(n["alarms"]))
    if n["missing"]:
        return None
    if r["stage"] + 1 < len(policy.stages):
        share = policy.stages[r["stage"] + 1]
        return _move(store, r, "running", share, f"No sign of harm; now {share:.0%} of new tasks")
    return _move(store, r, "finished", 1.0, "Held up in every stage; now all new tasks")


def _move(store: Store, r: dict[str, Any], status: str, share: float, why: str) -> str | None:
    at = now()
    with store.engine.begin() as c:
        done = c.execute(rollout.update().where(
            rollout.c.rollout_id == r["rollout_id"], rollout.c.status == "running", rollout.c.stage == r["stage"],
        ).values(status=status, share=share, stage=r["stage"] + 1, stage_at=at, record=[*r["record"], _event(at, share, why)],
                 ended_at=None if status == "running" else at))  # fmt: skip
        if done.rowcount != 1:
            return None  # another process was faster
        if status == "finished":
            control = None if r["control"] == PLAIN_ID else r["control"]
            c.execute(registry.update().values(active=r["config_id"], previous=control))
        elif status != "running":  # it may be approved again, deliberately
            c.execute(decision.update().where(decision.c.decision_id == r["decision_id"])
                      .values(approved_by=None, approved_at=None))  # fmt: skip
    return why


def _event(at, share: float, what: str) -> dict[str, Any]:
    return {"at": at.isoformat(), "share": share, "what": what}


# -- the evidence --------------------------------------------------------------------------


def numbers(store: Store, r: dict[str, Any], policy: RolloutPolicy) -> dict[str, Any]:
    new, old = (_side(store, r, c) for c in (r["config_id"], r["control"]))
    z = NormalDist().inv_cdf(policy.alarm_confidence)
    enough = min(new["graded"], old["graded"]) >= policy.min_alarm_tasks
    alarms = []
    if enough and stats.difference(new["passed"], new["graded"], old["passed"], old["graded"], z)[1] < 0:
        alarms.append(f"success is lower: {_share(new, 'passed')} against {_share(old, 'passed')}")
    if enough and stats.difference(new["severe"], new["graded"], old["severe"], old["graded"], z)[0] > 0:
        alarms.append(f"more severe errors: {_share(new, 'severe')} against {_share(old, 'severe')}")
    if min(new["tasks"], old["tasks"]) >= policy.min_alarm_tasks:
        if stats.difference(new["broken"], new["tasks"], old["broken"], old["tasks"], z)[0] > 0:
            alarms.append(f"more tasks with failed calls: {new['broken']} of {new['tasks']}")
        spread = math.sqrt(new["cost_var"] / new["tasks"] + old["cost_var"] / old["tasks"])
        if new["cost"] - old["cost"] > z * spread:
            alarms.append(f"it costs more: ${new['cost']:.4f} against ${old['cost']:.4f} a task")
    low, high = stats.difference(new["passed"], new["graded"], old["passed"], old["graded"], stats.Z95)
    missing = []
    if new["in_stage"] < policy.min_verified:
        missing.append(f"{policy.min_verified - new['in_stage']} more verified tasks in this stage")
    left = (
        r["stage_at"].replace(tzinfo=r["stage_at"].tzinfo or now().tzinfo) + timedelta(hours=policy.min_hours) - now()
    )
    if left > timedelta(0):
        missing.append(f"{left.total_seconds() / 3600:.1f} more hours in this stage")
    if r["stage"] + 1 >= len(policy.stages) and low < -policy.margin:
        missing.append(
            f"proof that success is at most {policy.margin * 100:.1f} points lower (shown so far: {-low * 100:.1f})"
        )
    return {"new": new, "old": old, "success_low": low, "success_high": high, "alarms": alarms, "missing": missing}


def _share(side: dict[str, Any], what: str) -> str:
    return f"{side[what] / side['graded']:.1%}"


def _side(store: Store, r: dict[str, Any], config_id: str) -> dict[str, Any]:
    q = sa.select(run.c.run_id, run.c.parent_run_id, run.c.cost, run.c.passed, run.c.severity, run.c.started_at).where(
        run.c.kind == "live", run.c.config_id == config_id, run.c.started_at >= r["started_at"])  # fmt: skip
    rows = store.rows(q)
    bad = {x["run_id"] for x in store.rows(sa.select(step.c.run_id).distinct().where(
        step.c.status != 200, step.c.escalated.is_(None), step.c.run_id.in_(q.with_only_columns(run.c.run_id))))}  # fmt: skip
    top = {
        x["run_id"]: {**x, "cost": x["cost"] or 0.0, "bad": x["run_id"] in bad} for x in rows if not x["parent_run_id"]
    }
    for x in rows:  # what sub-agents do counts towards the task
        if x["parent_run_id"] in top:
            t = top[x["parent_run_id"]]
            t["cost"] += x["cost"] or 0.0
            t["bad"] = t["bad"] or x["run_id"] in bad
    tasks = list(top.values())
    graded = [t for t in tasks if t["passed"] is not None]
    mean = sum(t["cost"] for t in tasks) / len(tasks) if tasks else 0.0
    return {
        "tasks": len(tasks), "graded": len(graded), "passed": sum(t["passed"] for t in graded),
        "severe": sum(t["severity"] is not None for t in graded), "broken": sum(t["bad"] for t in tasks), "cost": mean,
        "cost_var": sum((t["cost"] - mean) ** 2 for t in tasks) / max(1, len(tasks) - 1),
        "in_stage": sum(t["started_at"] >= r["stage_at"] for t in graded),
    }  # fmt: skip

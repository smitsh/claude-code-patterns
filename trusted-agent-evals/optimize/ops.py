"""The daily watch: notice what changed, say what probably caused it and what to do, and stay quiet otherwise.

An alert closes by itself once its cause is gone. Alerts hold counts and names of tools or models, never customer data,
so they may be sent to a chat channel.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from statistics import NormalDist
from typing import Any

import sqlalchemy as sa
import yaml
from pydantic import Field

from connectors.send import send
from core.config import Strict
from core.platform import Platform
from core.store import (
    Refused,
    Store,
    alert,
    decision,
    hold,
    incident,
    model_day,
    now,
    rollout,
    rulebook,
    run,
    specialist,
    step,
    task,
)
from core.trace import conversation, tool_calls
from gate import stats

log = logging.getLogger("ops")
SAMPLED = 40


class Budget(Strict):
    usd_per_day: float = Field(gt=0)
    hard: bool = False


class OpsPolicy(Strict):
    window_hours: float = 24
    compare_days: float = 14
    min_tasks: int = 30
    confidence: float = 0.995
    min_cost_rise: float = 0.15
    retire_notice_days: int = 60
    max_payback_days: int = 90
    budgets: dict[str, Budget] = {}


@dataclass
class Found:
    key: str
    level: str  # urgent | soon | info
    title: str
    detail: str
    action: str
    screen: str | None = None


def load(path: str | Path) -> OpsPolicy:
    return OpsPolicy.model_validate(yaml.safe_load(Path(path).read_text()) or {})


def watch(p: Platform) -> list[Found]:
    """Look once, and bring the list of alerts up to date. Returns the new ones."""
    policy = load(p.settings.ops_policy)
    found: list[Found] = []
    for look in (_drift, _tools, _models, _budgets, _unverified):
        try:
            found += look(p, policy)
        except Exception:  # one broken check must not hide the others
            log.exception("%s failed", look.__name__)
    return _record(p, found)


def _record(p: Platform, found: list[Found]) -> list[Found]:
    at, known = now(), {}
    for a in p.store.rows(sa.select(alert).where(alert.c.domain == p.adapter.name, alert.c.status != "over")):
        known[a["key"]] = a
    new = []
    for f in found:
        values = {
            "level": f.level,
            "title": f.title,
            "detail": f.detail,
            "action": f.action,
            "screen": f.screen,
            "last_at": at,
        }
        if f.key in known:
            p.store.write(alert.update().where(alert.c.alert_id == known.pop(f.key)["alert_id"]).values(**values))
        else:
            new.append(f)
            p.store.write(alert.insert().values(alert_id=uuid.uuid4().hex[:10], domain=p.adapter.name, key=f.key,
                                                status="open", first_at=at, **values))  # fmt: skip
    for gone in known.values():
        p.store.write(alert.update().where(alert.c.alert_id == gone["alert_id"]).values(status="over", last_at=at))
    send(p.adapter.name, new, _numbers(p))
    return new


def _numbers(p: Platform) -> dict[str, float]:
    """The last 24 hours in five numbers."""
    rows = p.store.rows(_live(p).where(run.c.started_at >= now() - timedelta(hours=24)))
    tasks = [r for r in rows if not r["parent_run_id"]]
    graded = [r for r in tasks if r["passed"] is not None]
    cost = sum(r["cost"] or 0 for r in rows)
    out = {"tasks": len(tasks), "cost_usd": cost, "severe_errors": sum(r["severity"] is not None for r in graded)}
    if graded:
        out |= {"success_rate": sum(r["passed"] for r in graded) / len(graded)}
    return out | ({"cost_per_task_usd": cost / len(tasks)} if tasks else {})


def seen(p: Platform, alert_id: str, by: str) -> None:
    with p.store.engine.begin() as c:
        done = c.execute(alert.update().where(alert.c.alert_id == alert_id, alert.c.status == "open")
                         .values(status="seen", seen_by=by))  # fmt: skip
    if done.rowcount == 0:
        raise Refused("this alert is no longer open")


# -- quality and cost ----------------------------------------------------------------------


def _live(p: Platform):
    return (
        sa.select(
            run.c.run_id,
            run.c.parent_run_id,
            run.c.config_id,
            run.c.cost,
            run.c.passed,
            run.c.severity,
            run.c.started_at,
        )
        .join(task, task.c.task_id == run.c.task_id)
        .where(task.c.domain == p.adapter.name, run.c.kind == "live")
    )


def _drift(p: Platform, policy: OpsPolicy) -> list[Found]:
    """The same setup, lately and before. Different setups are what the release gate and the rollout compare."""
    edge = now() - timedelta(hours=policy.window_hours)
    q = _live(p).where(run.c.started_at >= edge - timedelta(days=policy.compare_days), run.c.parent_run_id.is_(None))
    groups: dict[str, tuple[list, list]] = defaultdict(lambda: ([], []))
    for r in p.store.rows(q):
        groups[r["config_id"]][_utc(r["started_at"]) < edge].append(r)
    z, out = NormalDist().inv_cdf(policy.confidence), []
    for config_id, (lately, before) in groups.items():
        if min(len(lately), len(before)) < policy.min_tasks:
            continue
        what = "the agent as it is" if config_id == "as-is" else config_id
        a, b = ([r for r in side if r["passed"] is not None] for side in (lately, before))
        if min(len(a), len(b)) >= policy.min_tasks:
            ok_a, ok_b = (sum(r["passed"] for r in side) for side in (a, b))
            if stats.difference(ok_a, len(a), ok_b, len(b), z)[1] < 0:
                out.append(Found(f"quality:{config_id}", "urgent", f"Success fell to {ok_a / len(a):.1%}",
                                 f"It was {ok_b / len(b):.1%} before, with {what}. {_why(p, lately, before)}",
                                 "Look at the failed tasks. If a release caused it, roll back.", "traces"))  # fmt: skip
            bad_a, bad_b = (sum(r["severity"] is not None for r in side) for side in (a, b))
            if stats.difference(bad_a, len(a), bad_b, len(b), z)[0] > 0:
                out.append(Found(f"severe:{config_id}", "urgent", f"Severe errors rose to {bad_a} in {len(a)} tasks",
                                 f"Before: {bad_b} in {len(b)}, with {what}. {_why(p, lately, before)}",
                                 "Look at these tasks now, and pause the actions concerned if needed.", "traces"))  # fmt: skip
        (ma, va), (mb, vb) = (_mean_var([r["cost"] or 0.0 for r in side]) for side in (lately, before))
        if mb and ma / mb - 1 >= policy.min_cost_rise and ma - mb > z * math.sqrt(va / len(lately) + vb / len(before)):
            out.append(Found(f"cost:{config_id}", "soon", f"Cost per task rose by {ma / mb - 1:.0%}",
                             f"${mb:.4f} before, ${ma:.4f} now, with {what}. {_why(p, lately, before)}",
                             "Undo the cause if it wasn't meant, or test a fix on past work.", "waste"))  # fmt: skip
    return out


def _why(p: Platform, lately: list[dict[str, Any]], before: list[dict[str, Any]]) -> str:
    """The measure that moved most. A likely cause, not a proven one."""
    a, b = (_shape(p, [r["run_id"] for r in side][-500:]) for side in (lately, before))
    if a["prompts"] - b["prompts"] and a["new_share"](b["prompts"]) >= 0.2:
        return "Likely cause: the agent's instructions or tools changed, which no release test has covered."
    moves = [
        (abs(a["moved"] - b["moved"]), f"{a['moved']:.0%} of calls ran on a backup model, against {b['moved']:.0%}"),
        (
            abs(a["cached"] - b["cached"]),
            f"the share of input read from cache went from {b['cached']:.0%} to {a['cached']:.0%}",
        ),
        (_change(a["calls"], b["calls"]), f"calls per task went from {b['calls']:.1f} to {a['calls']:.1f}"),
        (_change(a["input"], b["input"]), f"input per call went from {b['input']:,.0f} to {a['input']:,.0f} tokens"),
        (
            _change(a["output"], b["output"]),
            f"output per call went from {b['output']:,.0f} to {a['output']:,.0f} tokens",
        ),
        (_change(a["failed"] + 1, b["failed"] + 1), f"failed calls went from {b['failed']:.1%} to {a['failed']:.1%}"),
    ]
    size, text = max(moves)
    return (
        f"Likely cause: {text}."
        if size >= 0.1
        else "Calls, tokens and models look the same as before, so look at the data itself."
    )


def _shape(p: Platform, run_ids: list[str]) -> dict[str, Any]:
    rows = p.store.rows(sa.select(step).where(step.c.run_id.in_(run_ids)))
    n, tokens = max(1, len(rows)), sum(r["input_tokens"] or 0 for r in rows)
    hashes = [r["prompt_hash"] for r in rows if r["prompt_hash"]]
    return {
        "calls": len(rows) / max(1, len(run_ids)), "input": tokens / n, "output": sum(r["output_tokens"] or 0 for r in rows) / n,
        "cached": sum(r["cached_tokens"] or 0 for r in rows) / tokens if tokens else 0.0,
        "moved": sum(r["failover_from"] is not None for r in rows) / n, "failed": sum(r["status"] != 200 for r in rows) / n,
        "prompts": set(hashes), "new_share": lambda old: sum(h not in old for h in hashes) / max(1, len(hashes)),
    }  # fmt: skip


def _change(a: float, b: float) -> float:
    return abs(a / b - 1) if b else 0.0


def _mean_var(xs: list[float]) -> tuple[float, float]:
    m = sum(xs) / len(xs)
    return m, sum((x - m) ** 2 for x in xs) / max(1, len(xs) - 1)


# -- the agent's tools and instructions ----------------------------------------------------


def _tools(p: Platform, policy: OpsPolicy) -> list[Found]:
    """Changes that nobody announced: new instructions, a tool that fails, a field that is no longer there."""
    edge = now() - timedelta(hours=policy.window_hours)
    q = _live(p).where(run.c.status == "done")
    lately = p.store.rows(q.where(run.c.started_at >= edge).order_by(run.c.started_at.desc()).limit(SAMPLED))
    before = p.store.rows(q.where(run.c.started_at < edge, run.c.started_at >= edge - timedelta(days=policy.compare_days))
                          .order_by(run.c.started_at.desc()).limit(SAMPLED))  # fmt: skip
    if min(len(lately), len(before)) < min(10, policy.min_tasks):
        return []
    out = []
    a, b = (_shape(p, [r["run_id"] for r in side]) for side in (lately, before))
    if (share := a["new_share"](b["prompts"])) >= 0.2:
        out.append(Found("prompt", "soon", "The agent's instructions or tools changed",
                         f"{share:.0%} of its latest calls use a version not seen before. Changes made by a release don't "
                         "apply to it until they are tested again.",
                         "If it was meant, run the release test again on the new version.", "releases"))  # fmt: skip
    ta, tb = (_results(p, side) for side in (lately, before))
    for tool in ta.keys() & tb.keys():
        x, y = ta[tool], tb[tool]
        if x["calls"] >= 10 and y["calls"] >= 10:
            if stats.difference(x["errors"], x["calls"], y["errors"], y["calls"], 2.58)[0] > 0:
                out.append(Found(f"tool:{tool}", "urgent", f"The tool {tool} fails more often",
                                 f"{x['errors'] / x['calls']:.0%} of calls returned an error, against {y['errors'] / y['calls']:.0%}.",
                                 "Ask the team that runs it.", "traces"))  # fmt: skip
            gone = sorted(
                f for f, n in y["fields"].items() if n >= 0.9 * (y["calls"] - y["errors"]) and not x["fields"].get(f)
            )
            if gone and x["calls"] > x["errors"]:
                out.append(Found(f"fields:{tool}:{','.join(gone)}", "urgent", f"{tool} no longer returns {', '.join(gone)}",
                                 "Every earlier answer had it. Rules and guards that use it will ask a person instead.",
                                 "Ask the team that runs the tool, or change the rules that depend on it.", "rulebook"))  # fmt: skip
    return out


def _results(p: Platform, runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = defaultdict(lambda: {"calls": 0, "errors": 0, "fields": defaultdict(int)})
    for r in runs:
        try:
            calls = tool_calls(conversation(p.store.get_trace(r["run_id"])))
        except KeyError:
            continue
        for c in calls:
            if not c["has_result"] or p.adapter.kind(c["tool"]) != "read":
                continue
            t = out[c["tool"]]
            t["calls"] += 1
            result = c["result"] if isinstance(c["result"], dict) else {}
            t["errors"] += "error" in result
            for k in result:
                t["fields"][k] += 1
    return out


# -- models, money and people --------------------------------------------------------------


def _models(p: Platform, policy: OpsPolicy) -> list[Found]:
    since = now() - timedelta(days=7)
    q = sa.select(step.c.model).distinct().join(run, run.c.run_id == step.c.run_id)
    used = {r["model"] for r in p.store.rows(q.where(run.c.kind == "live", run.c.started_at >= since))}
    backups = {b for m in used if m in p.catalog.models for b in p.catalog.models[m].backups}
    out = []
    for name in sorted(used | backups):
        m = p.catalog.models.get(name)
        if m is None or m.retires_on is None:
            continue
        left = (m.retires_on - date.today()).days
        if left <= policy.retire_notice_days:
            role = "answers live tasks" if name in used else "is a backup"
            out.append(Found(f"retires:{name}", "urgent" if left <= 14 else "soon",
                             f"{name} is being switched off in {left} days" if left >= 0 else f"{name} has been switched off",
                             f"It {role}. The provider's date is {m.retires_on.isoformat()}.",
                             "Test its successor on past work: agenteval model-day --model NAME", "modelday"))  # fmt: skip
    for name in sorted(used):
        m = p.catalog.models.get(name)
        if m and not any(x["usable"] for x in _path(p, name)[1:]):
            out.append(Found(f"nobackup:{name}", "soon", f"{name} has no usable backup",
                             "If its provider fails, tasks stop.", "Test a model from another provider on past work.",
                             "reliability"))  # fmt: skip
    return out


def _path(p: Platform, name: str) -> list[dict[str, Any]]:
    from core.failover import Failover

    return Failover(p.store, p.catalog).path(name)


def spent_today(store: Store, domain: str) -> dict[str, float]:
    start = now().replace(hour=0, minute=0, second=0, microsecond=0)
    q = sa.select(task.c.agent_id, sa.func.sum(run.c.cost).label("cost")).join(run, run.c.task_id == task.c.task_id)
    rows = store.rows(
        q.where(task.c.domain == domain, run.c.kind == "live", run.c.started_at >= start).group_by(task.c.agent_id)
    )
    return {r["agent_id"] or "unnamed": r["cost"] or 0.0 for r in rows}


def _budgets(p: Platform, policy: OpsPolicy) -> list[Found]:
    spent, out = spent_today(p.store, p.adapter.name), []
    for agent, b in policy.budgets.items():
        used = (sum(spent.values()) if agent == "*" else spent.get(agent, 0.0)) / b.usd_per_day
        if used >= 0.8:
            who = "All agents together have" if agent == "*" else f"{agent} has"
            then = "New tasks are refused until midnight UTC. " if b.hard and used >= 1 else ""
            out.append(Found(f"budget:{agent}", "urgent" if used >= 1 else "soon", f"{who} used {used:.0%} of today's budget",
                             f"{then}The budget is ${b.usd_per_day:,.2f} a day.", "Raise the budget, or find out what is using it.",
                             "savings"))  # fmt: skip
    return out


def _unverified(p: Platform, policy: OpsPolicy) -> list[Found]:
    """Without verified outcomes nothing else here can be trusted."""
    at = now()
    q = _live(p).where(run.c.parent_run_id.is_(None), run.c.started_at >= at - timedelta(days=policy.compare_days),
                       run.c.started_at < at - timedelta(days=2))  # fmt: skip
    rows = p.store.rows(q)
    done = sum(r["passed"] is not None for r in rows)
    if len(rows) >= policy.min_tasks and done / len(rows) < 0.2:
        return [Found("unverified", "soon", f"Only {done / len(rows):.0%} of finished tasks have a verified outcome",
                      "Success rates and release tests rest on those few.",
                      "Send outcomes to /v1/outcomes, or label a sample.")]  # fmt: skip
    return []


# -- the one list --------------------------------------------------------------------------


def today(p: Platform) -> list[dict[str, Any]]:
    """Everything that needs a person, and nothing else."""
    out = []

    def add(level, title, detail, action, screen, **more):
        out.append({"level": level, "title": title, "detail": detail, "action": action, "screen": screen, **more})

    waiting = len(p.store.rows(sa.select(hold.c.hold_id).where(hold.c.status == "pending")))
    if waiting:
        add("urgent", f"{waiting} action{'s' * (waiting > 1)} waiting for a person", "The agent is on hold until someone decides.",
            "Allow or refuse.", "review")  # fmt: skip
    for i in p.store.rows(sa.select(incident).where(incident.c.closed_at.is_(None))):
        add("urgent", f"{i['model']} is down", f"Its calls go to {i['backup']}." if i["backup"] else "It has no usable backup.",
            "Nothing to do while the backup copes." if i["backup"] else "Contact the provider.", "reliability")  # fmt: skip
    for a in p.store.rows(sa.select(alert).where(alert.c.domain == p.adapter.name, alert.c.status == "open")):
        add(
            a["level"],
            a["title"],
            a["detail"],
            a["action"],
            a["screen"],
            alert_id=a["alert_id"],
            since=_utc(a["first_at"]),
        )
    week = now() - timedelta(days=7)
    for r in p.store.rows(sa.select(rollout).where(rollout.c.status == "reverted", rollout.c.ended_at >= week)):
        add("soon", f"{r['config_id']} was stepped back automatically", r["record"][-1]["what"], "Find out why before trying again.",
            "releases", change=r["decision_id"])  # fmt: skip
    for d in p.store.rows(
        sa.select(model_day).where(model_day.c.domain == p.adapter.name, model_day.c.status == "done")
    ):
        if d["record"].get("verdict") == "switch" and p.store.one(sa.select(rollout.c.rollout_id).where(
                rollout.c.decision_id == d["record"]["evidence"])) is None:  # fmt: skip
            gone = d["record"].get("leaving")
            add("info", f"You can leave {gone}" if gone else f"{d['model']} passed on your past work",
                f"{d['model']} held up on all of its steps." if gone else "It could take over part of the agent's steps.",
                "Read the verdict.", "moves" if gone else "modelday", change=d["record"]["evidence"])  # fmt: skip
    for d in p.store.rows(
        sa.select(specialist).where(
            specialist.c.domain == p.adapter.name, specialist.c.status.in_(("done", "exported"))
        )
    ):
        if d["status"] == "exported":
            add(
                "info",
                f"{d['name']} waits to be trained",
                "Its examples are ready.",
                "Train it, then register it.",
                "own",
                change=d["id"],
            )
        elif d["record"].get("verdict") == "switch" and _undecided(p, d["record"]["evidence"]):
            add("info", f"{d['name']} is ready to take over {', '.join(d['steps'])}", "It passed on work it never saw.",
                "Read the verdict.", "own", change=d["record"]["evidence"])  # fmt: skip
    from optimize import autofix

    fix = autofix.last(p)
    if fix and fix.get("result") == "ship" and _undecided(p, fix["decision"]):
        add("info", "A tested fix waits for approval", f"{fix['because']} The best fix makes tasks {fix['cut']:.0%} cheaper on past work.",
            "Read the results and approve.", "releases", change=fix["decision"])  # fmt: skip
    drafts = p.store.rows(
        sa.select(rulebook.c.book_id).where(rulebook.c.domain == p.adapter.name, rulebook.c.status == "draft")
    )
    if drafts:
        add("info", "A rulebook draft waits for approval", "Its rules do nothing until then.",
            "Check the rules and approve.", "rulebook")  # fmt: skip
    return sorted(out, key=lambda x: ("urgent", "soon", "info").index(x["level"]))


def _undecided(p: Platform, decision_id: str) -> bool:
    d = p.store.one(sa.select(decision.c.approved_by).where(decision.c.decision_id == decision_id))
    begun = p.store.one(sa.select(rollout.c.rollout_id).where(rollout.c.decision_id == decision_id))
    return d is not None and not d["approved_by"] and begun is None


def _utc(t):
    from datetime import UTC

    return t if t.tzinfo else t.replace(tzinfo=UTC)

"""Numbers behind the console screens. Totals are computed in the database; only the trace view opens content."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from core.failover import Failover
from core.platform import Platform
from core.store import audit, decision, gateway_state, hold, incident, now, outcome, report, rollout, run, step, task
from core.store import rubric as rubric_table
from core.store import rulebook as rulebook_table
from core.trace import conversation
from gate import rollout as rollout_steps
from gate.gate import load_policy
from graders import rubric, rulebook
from optimize import modelday, whatif, worth
from optimize.models import advise
from sdk.redact import Redactor

DAYS, PAGE = 30, 25
POLICIES = Path(__file__).parent.parent / "policies"
LONGEST = 4000  # characters of one message shown in the trace view


def _utc(at: datetime | None) -> str | None:
    return at and (at if at.tzinfo else at.replace(tzinfo=UTC)).isoformat()


def _live(p: Platform):
    return sa.and_(
        run.c.kind == "live", run.c.task_id.in_(sa.select(task.c.task_id).where(task.c.domain == p.adapter.name))
    )


def _totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    t = {k: sum(r[k] or 0 for r in rows) for k in ("tasks", "cost", "graded", "passed", "severe")}
    return {
        **t,
        "cost_per_task": t["cost"] / t["tasks"] if t["tasks"] else None,
        "success": t["passed"] / t["graded"] if t["graded"] else None,
    }


def overview(p: Platform) -> dict[str, Any]:
    since = now() - timedelta(days=DAYS)
    day = sa.func.date(run.c.started_at)
    # A sub-agent's cost belongs to the task it helped with, and it is not a task of its own.
    whole = run.c.parent_run_id.is_(None)

    def number(what):
        return sa.func.sum(sa.case((sa.and_(whole, what), 1), else_=0))

    rows = p.store.rows(
        sa.select(
            day.label("day"), run.c.config_id, number(sa.true()).label("tasks"), sa.func.sum(run.c.cost).label("cost"),
            number(run.c.passed.is_not(None)).label("graded"), number(run.c.passed.is_(True)).label("passed"),
            number(run.c.severity.is_not(None)).label("severe"),
        ).where(_live(p), run.c.started_at >= since).group_by(day, run.c.config_id)
    )  # fmt: skip
    active = p.store.registry()["active"]
    before = _totals([r for r in rows if r["config_id"] == "as-is"])
    after = _totals([r for r in rows if r["config_id"] == active]) if active else None
    days: dict[str, dict[str, float]] = defaultdict(lambda: {
        "before": 0.0, "after": 0.0, "tasks_before": 0, "tasks_after": 0, "tasks": 0})  # fmt: skip
    for r in rows:
        d = days[str(r["day"])]
        arm = "before" if r["config_id"] == "as-is" else "after"
        d[arm] += r["cost"] or 0
        d["tasks_" + arm] += r["tasks"]
        d["tasks"] += r["tasks"]
    today = now().date()
    last_week = sum(v["tasks"] for k, v in days.items() if k > str(today - timedelta(days=7)))
    monthly = last_week / 7 * 30

    released = _release_of(p, active)
    proven = None
    if released:
        r = released["record"]
        lo, hi = r["cost"]["interval_95"] or (None, None)
        proven = {
            "cut": r["cost"]["cut"], "low": lo, "high": hi, "tasks": r["success"]["tasks"], "config": active,
            "success_before": r["success"]["baseline"], "success_after": r["success"]["candidate"],
            "approved_by": released["approved_by"], "attacks": r["attacks"]["candidate"]["tested"],
            "attacks_through": len(r["attacks"]["candidate"]["got_through"]),
        }  # fmt: skip
    saving = None
    if after and before["cost_per_task"] and after["tasks"]:
        each = before["cost_per_task"] - after["cost_per_task"]
        saving = {"so_far": each * after["tasks"], "per_task": each, "tasks": after["tasks"],
                  "monthly": each * monthly, "observed_cut": each / before["cost_per_task"]}  # fmt: skip

    actions = {
        r["status"]: r["n"]
        for r in p.store.rows(sa.select(hold.c.status, sa.func.count().label("n")).where(hold.c.at >= since)
                              .group_by(hold.c.status))
    }  # fmt: skip
    moved = p.store.one(
        sa.select(sa.func.count().label("calls"), sa.func.count(sa.distinct(step.c.run_id)).label("tasks"))
        .join(run, run.c.run_id == step.c.run_id)
        .where(step.c.failover_from.is_not(None), step.c.status == 200, _live(p), run.c.started_at >= since)
    )  # fmt: skip
    all_rows = _totals(rows)
    return {
        "days": [{"day": k, **v} for k, v in sorted(days.items())],
        "window_days": DAYS, "active": active, "total": all_rows, "before": before, "after": after,
        "proven": proven, "saving": saving, "monthly_tasks": monthly,
        "ungraded": all_rows["tasks"] - all_rows["graded"],
        "actions": actions, "failover": moved,
        "to_approve": sum(x["result"] == "ship" and not x["approved_by"] and not x["config"].startswith("backup-")
                          for x in releases(p)["decisions"]),
        "open_incidents": len(p.store.rows(sa.select(incident.c.id).where(incident.c.closed_at.is_(None)))),
    }  # fmt: skip


def _release_of(p: Platform, config_id: str | None) -> dict[str, Any] | None:
    rows = p.store.rows(sa.select(decision).where(decision.c.approved_by.is_not(None)).order_by(decision.c.at.desc()))
    return next((r for r in rows if r["record"]["versions"]["configs"]["candidate"]["id"] == config_id), None)


def _latest_report(p: Platform) -> dict[str, Any] | None:
    return p.store.one(sa.select(report).where(report.c.domain == p.adapter.name))


def waste(p: Platform) -> dict[str, Any] | None:
    found = _latest_report(p)
    if not found:
        return None
    causes = [{k: v for k, v in c.items() if k != "samples"} for c in found["record"]["cache_misses"]["causes"]]
    tried = []
    for d in p.store.rows(sa.select(decision).order_by(decision.c.at)):
        r = d["record"]
        cfg = p.store.get_config(r["versions"]["configs"]["candidate"]["id"])
        if r["versions"]["dataset"]["kind"] == "dev":
            tried.append({
                "config": cfg.config_id, "what": cfg.description, "result": d["result"], "cut": r["cost"]["cut"],
                "failed": [c["detail"] for c in r["checks"].values() if not c["passed"]], "tasks": r["success"]["tasks"],
            })  # fmt: skip
    return {**found["record"], "at": _utc(found["at"]), "tried": tried,
            "cache_misses": {**found["record"]["cache_misses"], "causes": causes}}  # fmt: skip


def models(p: Platform) -> dict[str, Any]:
    found = _latest_report(p)
    routes = p.store.registry()["active"]
    return {
        "steps": advise(found["record"], p.catalog, p.store) if found else [],
        "report_tasks": found["record"]["tasks"] if found else 0,
        "active": routes,
        "catalog": [
            {"model": n, "provider": m.provider, "size": m.size, "approved": m.approved_for_customer_data,
             "input": m.prices.input, "cached": m.prices.cached, "output": m.prices.output}
            for n, m in p.catalog.models.items()
        ],
    }  # fmt: skip


def reliability(p: Platform) -> dict[str, Any]:
    p.reload_catalog()
    failover = Failover(p.store, p.catalog)
    fresh = p.store.rows(sa.select(gateway_state).where(gateway_state.c.at > now() - timedelta(seconds=30)))
    events = p.store.rows(sa.select(incident).order_by(incident.c.opened_at.desc()).limit(50))
    down = {e["model"] for e in events if e["closed_at"] is None}
    since = now() - timedelta(days=DAYS)
    moved = {
        r["failover_from"]: r["n"]
        for r in p.store.rows(
            sa.select(step.c.failover_from, sa.func.count().label("n")).join(run, run.c.run_id == step.c.run_id)
            .where(step.c.failover_from.is_not(None), step.c.status == 200, _live(p), run.c.started_at >= since)
            .group_by(step.c.failover_from))
    }  # fmt: skip
    touched = sa.select(step.c.run_id).where(step.c.failover_from.is_not(None))

    def totals(*where):
        q = sa.select(
            sa.func.count().label("tasks"), sa.func.sum(run.c.cost).label("cost"),
            sa.func.count(run.c.passed).label("graded"), sa.func.count(run.c.severity).label("severe"),
            sa.func.sum(sa.case((run.c.passed.is_(True), 1), else_=0)).label("passed"),
        ).where(_live(p), run.c.started_at >= since, *where)  # fmt: skip
        return _totals(p.store.rows(q))

    # The same config on both sides, or the savings of a release would look like an effect of failover.
    configs = sa.select(run.c.config_id).where(run.c.run_id.in_(touched))
    return {
        "models": [
            {"model": n, "provider": m.provider, "state": "down" if n in down else "up", "path": failover.path(n),
             "moved_calls": moved.get(n, 0), "now": _traffic([g["record"]["models"].get(n) for g in fresh])}
            for n, m in p.catalog.models.items()
        ],
        "incidents": [
            {"model": e["model"], "backup": e["backup"], "reason": e["reason"], "from": _utc(e["opened_at"]),
             "to": _utc(e["closed_at"])}
            for e in events
        ],
        "with_failover": totals(run.c.run_id.in_(touched)),
        "without": totals(run.c.run_id.not_in(touched), run.c.config_id.in_(configs)),
        "gateways": len(fresh),
        "pressure": {k: sum(g["record"]["counters"].get(k, 0) for g in fresh)
                     for k in ("moved", "waited", "refused", "throttled", "retried")},
        "providers": sorted({m.provider for m in p.catalog.models.values()}),
    }  # fmt: skip


def _traffic(seen: list[dict[str, Any] | None]) -> dict[str, Any] | None:
    """One line about a model from what every gateway process reports."""
    seen = [s for s in seen if s]
    if not seen:
        return None
    worst = min(seen, key=lambda s: ["down", "returning", "slowed", "up"].index(s["state"]))
    allowed = [s["allowed_per_second"] for s in seen]
    return {"state": worst["state"], "share": worst["share"], "per_second": sum(s["per_second"] for s in seen),
            "waiting": sum(s["waiting"] for s in seen), "allowed": None if None in allowed else sum(allowed)}  # fmt: skip


def rulebooks(p: Platform) -> dict[str, Any]:
    q = sa.select(rulebook_table.c.book_id).where(rulebook_table.c.domain == p.adapter.name)
    out = []
    for r in p.store.rows(q.order_by(rulebook_table.c.created_at.desc()).limit(5)):
        b = rulebook.get(p, r["book_id"])
        writes = {t: v for t, v in p.adapter.domain.write_needs_decision.items()}
        out.append({
            **{k: b[k] for k in ("book_id", "status", "questions", "dropped", "policy", "model", "created_by", "edited_by",
                                 "approved_by")},
            "at": _utc(b["created_at"]),
            "rules": [{**x.model_dump(), "exact": x.exact,
                       "stops": [t for t, ok in writes.items() if x.exact and not set(ok) & set(x.expect)]} for x in b["rules"]],
            "past": rulebook.backtest(p, b["rules"]) if b["status"] != "replaced" else None})  # fmt: skip
    judges = [g for g in p.adapter.graders() if g.name == "judge"]
    return {"books": out, "judge": bool(judges) and judges[0].accepted(),
            "models": _writers(p)}  # fmt: skip


def _writers(p: Platform) -> list[str]:
    """Models that may read past work and draft rules. Small ones come last."""
    return sorted((n for n, m in p.catalog.models.items() if m.approved_for_customer_data),
                  key=lambda n: p.catalog.models[n].size == "small")  # fmt: skip


def rollouts(p: Platform) -> dict[str, Any]:
    policy = rollout_steps.load(p.settings.rollout_policy)
    rows = p.store.rows(sa.select(rollout).order_by(rollout.c.started_at.desc()).limit(10))
    out = [{"id": r["rollout_id"], "decision": r["decision_id"], "started_at": _utc(r["started_at"]),
            "ended_at": _utc(r["ended_at"]), "config": r["config_id"], "control": r["control"], "status": r["status"],
            "share": r["share"], "approved_by": r["approved_by"], "events": r["record"],
            "numbers": rollout_steps.numbers(p.store, r, policy) if r["status"] == "running" else None} for r in rows]  # fmt: skip
    return {"rollouts": out, "stages": [*policy.stages, 1.0]}


def releases(p: Platform) -> dict[str, Any]:
    reg = p.store.registry()
    out = []
    for d in p.store.rows(sa.select(decision).order_by(decision.c.at.desc()).limit(50)):
        r = d["record"]
        if not r["policy"]["needs_test_set"]:
            continue
        cfg = p.store.get_config(r["versions"]["configs"]["candidate"]["id"])
        out.append({
            "id": d["decision_id"], "at": _utc(d["at"]), "result": d["result"], "approved_by": d["approved_by"],
            "approved_at": _utc(d["approved_at"]), "config": cfg.config_id, "what": cfg.description,
            "live": cfg.config_id == reg["active"],
            "backup_for": [n for n, m in p.catalog.models.items() if cfg.model in m.backups],
            **{k: r[k] for k in ("checks", "cost", "success", "severe", "versions", "attacks")},
        })  # fmt: skip
    return {"active": reg["active"], "previous": reg["previous"], "passthrough": reg["passthrough"], "decisions": out,
            **rollouts(p)}  # fmt: skip


def traces(p: Platform, page: int, only: str, setup: str = "") -> dict[str, Any]:
    q = sa.select(run, task.c.external_id, task.c.agent_id).join(task, task.c.task_id == run.c.task_id).where(_live(p))
    filters = {
        "failed": run.c.passed.is_(False),
        "severe": run.c.severity.is_not(None),
        "failover": run.c.run_id.in_(sa.select(step.c.run_id).where(step.c.failover_from.is_not(None))),
        "stopped": run.c.run_id.in_(sa.select(hold.c.run_id)),
    }
    if only in filters:
        q = q.where(filters[only])
    if setup:
        q = q.where(run.c.config_id == setup)
    rows = p.store.rows(q.order_by(run.c.started_at.desc()).limit(PAGE + 1).offset(page * PAGE))
    ids = [r["run_id"] for r in rows[:PAGE]]
    calls = {
        r["run_id"]: r["n"]
        for r in p.store.rows(sa.select(step.c.run_id, sa.func.count().label("n")).where(step.c.run_id.in_(ids))
                              .group_by(step.c.run_id))
    }  # fmt: skip
    return {
        "more": len(rows) > PAGE,
        "rows": [
            {"run_id": r["run_id"], "external_id": r["external_id"], "agent_id": r["agent_id"], "config": r["config_id"],
             "at": _utc(r["started_at"]), "calls": calls.get(r["run_id"], 0), "cost": r["cost"],
             "decision": r["decision"], "passed": r["passed"], "severity": r["severity"],
             "helper": r["parent_run_id"] is not None}
            for r in rows[:PAGE]
        ],
    }  # fmt: skip


def trace(p: Platform, run_id: str) -> dict[str, Any]:
    r = p.store.get_run(run_id)
    if r is None:
        raise KeyError(run_id)
    steps = p.store.rows(sa.select(step).where(step.c.run_id == run_id).order_by(step.c.order))
    verified = p.store.one(sa.select(outcome.c.verified_by, outcome.c.source).where(outcome.c.task_id == r["task_id"]))
    keys = ("step_type", "model", "mode", "status", "input_tokens", "cached_tokens", "output_tokens", "cost",
            "latency_ms", "escalated", "failover_from")  # fmt: skip
    return {
        "run_id": run_id, "task_id": r["task_id"], "config": r["config_id"], "at": _utc(r["started_at"]),
        "cost": r["cost"], "decision": r["decision"], "passed": r["passed"], "severity": r["severity"],
        "verified": verified, "parent": r["parent_run_id"],
        "helpers": p.store.rows(sa.select(run.c.run_id, run.c.cost).where(run.c.parent_run_id == run_id)),
        "steps": [{k: s[k] for k in keys} for s in steps],
        "messages": [_message(m) for m in conversation(p.store.get_trace(run_id))],
        "stopped": [
            {"guard": h["guard"], "tool": h["tool"], "status": h["status"], "reason": h["reason"], "by": h["decided_by"]}
            for h in p.store.rows(sa.select(hold).where(hold.c.run_id == run_id).order_by(hold.c.at))
        ],
    }  # fmt: skip


def _message(m: dict[str, Any]) -> dict[str, Any]:
    text = m.get("content") or ""
    text = text if isinstance(text, str) else str(text)
    calls = [f"{c['function']['name']}({c['function']['arguments']})" for c in m.get("tool_calls") or []]
    cut = len(text) - LONGEST
    return {
        "role": m["role"],
        "text": text[:LONGEST] + (f" … {cut:,} more characters" if cut > 0 else ""),
        "calls": calls,
    }


def holds(p: Platform) -> dict[str, Any]:
    q = sa.select(hold, task.c.external_id).outerjoin(run, run.c.run_id == hold.c.run_id)
    q = q.outerjoin(task, task.c.task_id == run.c.task_id).order_by(hold.c.at.desc())
    hide = Redactor(p.store.cipher, p.adapter.personal_fields).record

    def show(h):
        return {
            "id": h["hold_id"], "run_id": h["run_id"], "external_id": h["external_id"], "guard": h["guard"],
            "tool": h["tool"], "arguments": hide(p.store.cipher.open(h["arguments"])), "reason": h["reason"],
            "status": h["status"], "at": _utc(h["at"]), "by": h["decided_by"], "decided_at": _utc(h["decided_at"]),
        }  # fmt: skip

    return {
        "waiting": [show(h) for h in p.store.rows(q.where(hold.c.status == "pending").limit(100))],
        "past": [show(h) for h in p.store.rows(q.where(hold.c.status != "pending").limit(50))],
        "wait_s": p.settings.hold_wait_s,
    }


def hold_arguments(p: Platform, hold_id: str) -> dict[str, Any]:
    row = p.store.one(sa.select(hold.c.arguments).where(hold.c.hold_id == hold_id))
    if row is None:
        raise KeyError(hold_id)
    return {"arguments": p.store.cipher.open(row["arguments"])}


def audit_log(p: Platform) -> list[dict[str, Any]]:
    rows = p.store.rows(sa.select(audit).order_by(audit.c.id.desc()).limit(200))
    return [{**r, "at": _utc(r["at"])} for r in rows]


# -- what if the context were different ----------------------------------------------------


@lru_cache(4)
def _whatif_traces(p: Platform, name: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    traces = whatif.sample(p, name)
    return traces, whatif.options(p, traces)


def whatif_screen(p: Platform) -> dict[str, Any]:
    name = whatif.default_dataset(p)
    traces, options = _whatif_traces(p, name)
    size = len(p.store.dataset_tasks(name))
    rows = whatif.results(p, load_policy(POLICIES / "dev.yaml"))
    return {**options, "dataset": name, "dataset_tasks": size, "tests": [{**r, "at": _utc(r["at"])} for r in rows]}


def whatif_estimate(p: Platform, change: whatif.Change) -> dict[str, Any]:
    traces, options = _whatif_traces(p, whatif.default_dataset(p))
    cfg = whatif.to_config(p, change, options)
    return {"config": cfg.config_id, "what": cfg.description, **whatif.estimate(traces, cfg, p.catalog)}


def whatif_test(p: Platform, change: whatif.Change) -> dict[str, Any]:
    name = whatif.default_dataset(p)
    return whatif.start_test(p, whatif.to_config(p, change, _whatif_traces(p, name)[1]), name)


# -- new model day -------------------------------------------------------------------------


def model_day(p: Platform) -> dict[str, Any]:
    p.reload_catalog()
    monthly = worth.monthly_cases(p)
    active = p.store.registry()["active"] or "as-is"
    out = []
    for d in modelday.listing(p):
        r = d["record"]
        row = {"id": d["day_id"], "model": d["model"], "reason": d["reason"], "status": d["status"], "at": _utc(d["at"]),
               "finished_at": _utc(d["finished_at"]), **r, "approved_by": None}  # fmt: skip
        m = p.catalog.models.get(d["model"])
        row["provider"] = m and m.provider
        best = next((t for t in r.get("tried", []) if t.get("test")), None)
        if best:
            won = p.store.one(sa.select(decision.c.approved_by).where(decision.c.decision_id == r["evidence"]))
            row |= {"result": best, "approved_by": won and won["approved_by"],
                    "monthly_saving": (best["test"]["cost_before"] - best["test"]["cost"]) * monthly,
                    "outdated": r["live"] != active and r.get("best") != active}  # fmt: skip
        out.append(row)
    return {"days": out, "monthly_tasks": monthly, "automatic": p.settings.model_day_budget > 0,
            "budget": p.settings.model_day_budget}  # fmt: skip


# -- rubrics -------------------------------------------------------------------------------


def rubrics(p: Platform) -> dict[str, Any]:
    p.refresh_judge()
    judges = [g for g in p.adapter.graders() if g.name == "judge"]
    q = sa.select(rubric_table.c.rubric_id).where(rubric_table.c.domain == p.adapter.name)
    found = [rubric.get(p, r["rubric_id"]) for r in p.store.rows(q.order_by(rubric_table.c.created_at.desc()))]
    cited = {t for r in found for c in r["criteria"] for t in c["tasks"]}
    names = {}
    if cited:
        rows = p.store.rows(sa.select(task.c.task_id, task.c.external_id, run.c.run_id)
                            .join(run, sa.and_(run.c.task_id == task.c.task_id, run.c.kind == "live"))
                            .where(task.c.task_id.in_(cited)))  # fmt: skip
        names = {r["task_id"]: {"name": r["external_id"] or r["task_id"][:8], "run_id": r["run_id"]} for r in rows}
    keys = ("rubric_id", "status", "criteria", "questions", "dropped", "corrected", "model", "created_by", "edited_by",
            "approved_by")  # fmt: skip
    in_use = rubric.current(p)
    return {
        "models": _writers(p),
        "judge": bool(judges) and judges[0].accepted(), "judge_set": bool(p.settings.judge_model), "tasks": names,
        "rubrics": [{**{k: r[k] for k in keys}, "read": len(r["read_tasks"]), "at": _utc(r["created_at"]),
                     "in_use": bool(in_use) and in_use["rubric_id"] == r["rubric_id"]} for r in found],
    }  # fmt: skip

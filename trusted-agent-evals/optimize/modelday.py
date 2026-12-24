"""New model day: when a model appears in the catalog, or its price changes, find out on past work whether to use it.

Nobody has to ask. The model is tried in the live setup on the development set; the best version that holds up runs
once on the frozen test set; and the result waits for a named person. Nothing goes live by itself.

A model has to be added to the catalog, with its price, and be cleared for customer data by a person first.
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from core.config import Config
from core.platform import Platform
from core.store import Refused, content_hash, dataset, evaluation, model_day, now, run, seen_model, step
from core.trace import conversation
from gate.gate import decide, load_policy
from optimize import whatif
from optimize import worth as worth_it
from optimize.suggest import combine
from replay.evaluate import evaluate

log = logging.getLogger("modelday")
CASES = 20


def news(p: Platform) -> list[tuple[str, str]]:
    """(model, 'new' or 'price') since the last look. The first look only takes stock."""
    seen = {r["model"]: r["prices"] for r in p.store.rows(sa.select(seen_model))}
    found = []
    for name, m in p.catalog.models.items():
        if not m.approved_for_customer_data:
            continue  # it becomes news on the day it is cleared
        prices = content_hash(m.prices.model_dump())
        if seen.get(name) == prices:
            continue
        if _note(p, name, seen.get(name), prices) and seen:
            found.append((name, "price" if name in seen else "new"))
    return found


def _note(p: Platform, name: str, before: str | None, prices: str) -> bool:
    """False if another worker noticed the same change first."""
    if before is None:
        try:
            p.store.write(seen_model.insert().values(model=name, prices=prices, at=now(), first=True))
        except sa.exc.IntegrityError:
            return False
        return True
    with p.store.engine.begin() as c:
        change = seen_model.update().where(seen_model.c.model == name, seen_model.c.prices == before)
        return c.execute(change.values(prices=prices, at=now(), first=False)).rowcount == 1


def check(p: Platform, processes: int = 1) -> list[str]:
    p.reload_catalog()
    return [start(p, model, reason, processes) for model, reason in news(p)]


def start(p: Platform, model: str, reason: str = "new", processes: int = 1) -> str:
    """Do the whole thing. Whatever happens, the verdict says so."""
    p.catalog.approved(model)
    day_id = uuid.uuid4().hex[:10]
    p.store.write(model_day.insert().values(day_id=day_id, domain=p.adapter.name, model=model, reason=reason,
                                            status="running", at=now(), record={"stage": "estimating"}))  # fmt: skip

    def note(status: str = "running", **record: Any) -> None:
        done = {"finished_at": now()} if status != "running" else {}
        p.store.write(
            model_day.update().where(model_day.c.day_id == day_id).values(status=status, record=record, **done)
        )

    try:
        note("done", **_judge(p, model, processes, note, asked=reason == "asked"))
    except Refused as e:
        note("stopped", why=str(e))
    except Exception as e:
        log.exception("new model day for %s failed", model)
        note("stopped", why=f"It failed with an internal error ({type(e).__name__}). Nothing was changed.")
    return day_id


def _judge(
    p: Platform,
    model: str,
    processes: int,
    note,
    options: list[dict[str, Any]] | None = None,
    asked: bool = False,
    dearer: bool = False,
) -> dict[str, Any]:
    live = _live_config(p)
    dev = whatif.default_dataset(p)
    test = _test_set(p)
    traces = whatif.sample(p, dev)
    options = options or _options(p, live, model, traces)
    now_cost = whatif.estimate(traces, live, p.catalog)["then"]["cost"]
    tried = []
    for o in options:
        est = whatif.estimate(traces, o["config"], p.catalog)["then"]["cost"]
        tried.append({"where": o["where"], "steps": o["steps"], "config": o["config"].config_id,
                      "estimate": est, "estimated_cut": 1 - est / now_cost})  # fmt: skip
    worth = [(o, t) for o, t in zip(options, tried, strict=True) if dearer or t["estimated_cut"] > 0]
    out = {"live": live.config_id, "tried": tried, "now_cost": now_cost}
    if not worth:
        return {**out, "verdict": "keep", "why": "It would cost more than what is live today, so no replay was run."}

    sizes = {n: len(p.store.dataset_tasks(n)) for n in (dev, test)}
    spend = sum(t["estimate"] for _, t in worth) * sizes[dev] * 3
    spend += (min(t["estimate"] for _, t in worth) + now_cost) * sizes[test] * 3
    out["spend_estimate"] = spend
    limit = p.settings.model_day_budget
    if spend > limit:
        raise Refused(f"The replays would cost about ${spend:,.2f}, and the limit is ${limit:,.2f} (MODEL_DAY_BUDGET).")

    if not asked:
        best_case = (now_cost - min(t["estimate"] for _, t in worth)) * worth_it.monthly_cases(p)
        out["payback_days"] = worth_it.check(p, spend, best_case, "The replays")

    screen, release = (load_policy(Path(x)) for x in (p.settings.screen_policy, p.settings.release_policy))
    if dearer:  # the reason for the change is not its cost
        screen, release = (x.model_copy(update={"min_cost_reduction": None}) for x in (screen, release))
    note(stage=f"replaying {sizes[dev]} development tasks", **out)
    base = _baseline(p, dev, live, processes)
    for o, t in worth:
        r = decide(p.store, base, evaluate(p, dev, o["config"], 3, processes), screen)
        t |= {"dev": _numbers(r), "decision": r["decision_id"]}
        note(stage=f"replaying {sizes[dev]} development tasks", **out)
    passed = [(o, t) for o, t in worth if t["dev"]["result"] == "ship"]
    if not passed:
        worst = min(worth, key=lambda x: x[1]["estimate"])[1]
        return {**out, "verdict": "keep", "why": "It did not hold up on the development tasks, so the test set was not used.",
                "evidence": worst["decision"]}  # fmt: skip
    best, row = min(passed, key=lambda x: x[1]["dev"]["cost"])
    note(stage=f"replaying {sizes[test]} test tasks, once", **out)
    base = _baseline(p, test, live, processes)
    r = decide(p.store, base, evaluate(p, test, best["config"], 3, processes), release)
    row["test"] = _numbers(r)
    ok = r["result"] == "ship"
    looks = {
        e["config_id"] for e in p.store.rows(sa.select(evaluation.c.config_id).where(evaluation.c.dataset == test))
    }
    return {**out, "verdict": "switch" if ok else "keep", "evidence": r["decision_id"], "best": best["config"].config_id,
            "test_set_uses": len(looks - {"as-is"}),
            "why": "It passed every check on your own past work." if ok else "It did not pass the release gate."}  # fmt: skip


def _live_config(p: Platform) -> Config:
    from gateway.tracker import PLAIN

    active = p.store.registry()["active"]
    if active:
        return p.store.get_config(active)
    p.store.add_config(PLAIN)
    return PLAIN


def _test_set(p: Platform) -> str:
    q = sa.select(dataset.c.name).where(dataset.c.domain == p.adapter.name, dataset.c.kind == "test")
    row = p.store.one(q.order_by(dataset.c.created_at.desc()))
    if row is None:
        raise Refused("There is no frozen test set yet.")
    return row["name"]


def _options(p: Platform, live: Config, model: str, traces: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The new model in place of the main one, and in place of whatever does the simple steps."""
    steps = sorted({s["step_type"] for t in traces for s in t["steps"]})
    groups = live.routing.small_steps.items() if live.routing else ()
    own = {x for g, found in groups if g in live.routing.models for x in found}  # these keep the model trained for them
    small = sorted({x for g, found in groups if g not in live.routing.models for x in found})
    base = live.model_copy(update={"config_id": "", "description": ""})
    rest = [x for x in steps if x not in small and x not in own]
    main = combine([base, Config(config_id="", model=model)], f"{live.config_id}+{model}")
    found = [{"where": "every other step" if small or own else "every step", "steps": rest,
              "config": main.model_copy(update={"description": f"{live.config_id}, with {model} as the main model."})}]  # fmt: skip
    if small:
        routing = live.routing.model_copy(update={"small_model": model})
        found.append({"where": "the lookup steps", "steps": small, "config": live.model_copy(update={
            "config_id": f"{live.config_id}+{model}-lookups", "routing": routing,
            "description": f"{live.config_id}, with {model} for the lookup steps."})})  # fmt: skip
    return found


def _baseline(p: Platform, name: str, live: Config, processes: int) -> str:
    """The live setup on the same tasks: an earlier run, unless a price it was billed at has changed since."""
    q = sa.select(evaluation).where(evaluation.c.dataset == name, evaluation.c.config_id == live.config_id)
    old = p.store.one(q.order_by(evaluation.c.created_at.desc()))
    if old and not p.store.pending_jobs(old["eval_id"]):
        used = sa.select(step.c.model).join(run, run.c.run_id == step.c.run_id).where(run.c.eval_id == old["eval_id"])
        changed = p.store.one(sa.select(seen_model.c.model).where(
            seen_model.c.model.in_(used), seen_model.c.at > old["created_at"], seen_model.c.first.is_(False)))  # fmt: skip
        same_graders = old["graders"] == {g.name: g.version for g in p.adapter.graders()}
        if not changed and same_graders:
            return old["eval_id"]
    return evaluate(p, name, live, 3, processes, force=True)


def _numbers(r: dict[str, Any]) -> dict[str, Any]:
    return {"result": r["result"], "cost_before": r["cost"]["baseline"], "cost": r["cost"]["candidate"],
            "cut": r["cost"]["cut"], "interval": r["cost"]["interval_95"], "tasks": r["success"]["tasks"],
            "success_before": r["success"]["baseline"], "success": r["success"]["candidate"],
            "severe_before": r["severe"]["baseline_rate"], "severe": r["severe"]["candidate_rate"],
            "worse": len(r["regressions"]), "better": len(r["improvements"]),
            "failed": [c["detail"] for c in r["checks"].values() if not c["passed"]]}  # fmt: skip


# -- the past cases that it got wrong ------------------------------------------------------


def cases(p: Platform, day_id: str) -> list[dict[str, Any]]:
    """Side by side: what people verified, what is live today, and what the new model would have done."""
    from core.store import decision, task

    row = p.store.one(sa.select(model_day).where(model_day.c.day_id == day_id, model_day.c.domain == p.adapter.name))
    evidence = row and row["record"].get("evidence")
    d = evidence and p.store.one(sa.select(decision).where(decision.c.decision_id == evidence))
    if not d:
        return []
    arms = {arm: _by_task(p, d[arm]) for arm in ("baseline", "candidate")}
    out = []
    for kind, ids in (("worse", d["record"]["regressions"]), ("better", d["record"]["improvements"])):
        # Severe ones first: they are what a person has to see before deciding.
        ids = sorted(ids, key=lambda t: not any(r["severity"] for r in arms["candidate"][t]))
        for t in ids[:CASES]:
            name = p.store.one(sa.select(task.c.external_id).where(task.c.task_id == t))
            out.append({"kind": kind, "task": (name and name["external_id"]) or t[:8],
                        "verified": (p.adapter.outcome(t) or {}).get(p.adapter.domain.decision),
                        "live": _side(p, arms["baseline"][t], kind == "better"),
                        "new": _side(p, arms["candidate"][t], kind == "worse")})  # fmt: skip
    return out


def _by_task(p: Platform, eval_id: str) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for r in p.store.eval_runs(eval_id):
        if r["kind"] == "replay":
            out.setdefault(r["task_id"], []).append(r)
    return out


def _side(p: Platform, runs: list[dict[str, Any]], show_wrong: bool) -> dict[str, Any]:
    """The runs of one task: how often each decision came up, and one answer in full."""
    shown = next((r for r in runs if bool(r["passed"]) is not show_wrong), runs[0])
    messages = conversation(p.store.get_trace(shown["run_id"]))
    answer = p.adapter.read_answer(messages)
    return {"decisions": dict(Counter(r["decision"] or "none" for r in runs)), "severe": any(r["severity"] for r in runs),
            "run_id": shown["run_id"], "answer": answer.answer or answer.text[:500]}  # fmt: skip


def listing(p: Platform) -> list[dict[str, Any]]:
    return p.store.rows(
        sa.select(model_day).where(model_day.c.domain == p.adapter.name).order_by(model_day.c.at.desc())
    )

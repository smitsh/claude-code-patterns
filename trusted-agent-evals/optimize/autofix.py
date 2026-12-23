"""Routine fixes, found and proven without anyone asking. A person still decides whether they go live.

It looks once a day, and acts when nothing has been fixed yet, or when the agent's prompt has changed so much that the
approved fix no longer applies. It then finds the waste, tries each fix on development tasks, runs the best combination
once on a frozen test set, and leaves the result under Releases. It stays inside the same spending limit and payback
rule as a new-model test.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from core.platform import Platform
from core.store import Refused, dataset, dataset_task, now, outcome, run, setting, step, task
from gate.gate import decide, freeze, load_policy
from replay.evaluate import evaluate

log = logging.getLogger("autofix")
EVERY = timedelta(hours=24)
DRIFTED, MIN_NEW_DEV, MIN_NEW_TEST = 0.5, 50, 200


def _key(p: Platform) -> str:
    return f"autofix:{p.adapter.name}"


def last(p: Platform) -> dict[str, Any] | None:
    row = p.store.one(sa.select(setting.c.value).where(setting.c.key == _key(p)))
    return row and row["value"]


def _save(p: Platform, **value: Any) -> dict[str, Any]:
    value = {"at": now().isoformat(), **value}
    p.store.write(setting.delete().where(setting.c.key == _key(p)),
                  setting.insert().values(key=_key(p), value=value, by="automatic", at=now()))  # fmt: skip
    return value


def reason(p: Platform) -> tuple[str, str] | None:
    """(what set it off, in words), or None if there is nothing to do."""
    active = p.store.registry()["active"]
    if active is None:
        return "nothing-live", "No fix is live yet."
    since = now() - EVERY
    rows = p.store.rows(sa.select(step.c.mode, step.c.prompt_hash, sa.func.count().label("n"))
                        .join(run, run.c.run_id == step.c.run_id).join(task, task.c.task_id == run.c.task_id)
                        .where(run.c.kind == "live", task.c.domain == p.adapter.name, run.c.started_at >= since,
                               run.c.config_id == active).group_by(step.c.mode, step.c.prompt_hash))  # fmt: skip
    total, new = sum(r["n"] for r in rows), [r for r in rows if r["mode"] == "prompt_drift"]
    if total and sum(r["n"] for r in new) / total >= DRIFTED:
        newest = max(new, key=lambda r: r["n"])["prompt_hash"]
        return f"prompt:{newest}", "The agent's prompt changed, so the approved fix no longer applies to it."
    return None


def look(p: Platform, processes: int = 1) -> dict[str, Any] | None:
    """The worker calls this. Returns what was done, if anything."""
    if p.settings.model_day_budget <= 0:
        return None
    before, why = last(p), reason(p)
    if why is None or (before and now() - datetime.fromisoformat(before["at"]) < EVERY):
        return None
    if before and before["trigger"] == why[0] and before.get("decision"):
        return None  # this has been answered; the result waits under Releases, or did not hold up
    try:
        found = _propose(p, why[0], processes)
    except Refused as e:
        found = {"why": str(e)}
    except Exception as e:
        log.exception("looking for fixes failed")
        found = {"why": f"It failed with an internal error ({type(e).__name__}). Nothing was changed."}
    return _save(p, trigger=why[0], because=why[1], **found)


def _sets(p: Platform, trigger: str) -> tuple[str, str]:
    """(development, test). After a prompt change, only tasks that ran with the new prompt will do."""
    from optimize import modelday, whatif

    if not trigger.startswith("prompt:"):
        return whatif.default_dataset(p), modelday._test_set(p)
    tag = trigger.removeprefix("prompt:")[:8]
    dev, test = f"{p.adapter.name}-dev-{tag}", f"{p.adapter.name}-test-{tag}"
    if p.store.one(sa.select(dataset).where(dataset.c.name == test)):
        return dev, test
    first = p.store.one(sa.select(sa.func.min(run.c.started_at).label("at")).join(step, step.c.run_id == run.c.run_id).where(
        step.c.prompt_hash == trigger.removeprefix("prompt:"), run.c.kind == "live"))["at"]  # fmt: skip
    taken = sa.select(dataset_task.c.task_id)
    free = p.store.one(sa.select(sa.func.count().label("n")).select_from(task).join(outcome, outcome.c.task_id == task.c.task_id).where(
        task.c.domain == p.adapter.name, task.c.has_input, task.c.captured_at >= first, task.c.task_id.not_in(taken)))["n"]  # fmt: skip
    if free < MIN_NEW_DEV + MIN_NEW_TEST:
        raise Refused(f"Only {free} tasks with the new prompt have a verified outcome so far; "
                      f"{MIN_NEW_DEV + MIN_NEW_TEST} are needed to test a fix.")  # fmt: skip
    freeze(p.store, test, p.adapter.name, "test", min(1000, free * 4 // 5), since=first)
    freeze(p.store, dev, p.adapter.name, "dev", since=first)
    return dev, test


def _propose(p: Platform, trigger: str, processes: int) -> dict[str, Any]:
    from gateway.tracker import PLAIN
    from optimize import whatif, worth
    from optimize.suggest import suggest, try_out
    from optimize.waste import analyse, traces_for

    dev, test = _sets(p, trigger)
    base = evaluate(p, dev, PLAIN, 3, processes) if trigger.startswith("prompt:") else None
    waste = analyse(traces_for(p.store, dev), p.catalog, p.adapter)
    if not waste["tasks"]:
        raise Refused("None of the development tasks has a trace of the agent as it is.")
    configs, _ = suggest(waste, p.catalog, p.adapter, f"auto-{uuid.uuid4().hex[:6]}")
    if not configs:
        return {"why": "No waste worth fixing was found."}
    traces = whatif.sample(p, dev)
    old = whatif.estimate(traces, PLAIN, p.catalog)["now"]["cost"]
    cuts = [old - whatif.estimate(traces, c, p.catalog)["then"]["cost"] for c in configs]
    sizes = [len(p.store.dataset_tasks(n)) for n in (dev, test)]
    spend = old * 3 * ((len(configs) + 2) * sizes[0] + 2 * sizes[1])
    if spend > p.settings.model_day_budget:
        raise Refused(
            f"The replays would cost about ${spend:,.2f}, and the limit is ${p.settings.model_day_budget:,.2f} (MODEL_DAY_BUDGET)."
        )
    worth.check(p, spend, max(*cuts, 0.0) * worth.monthly_cases(p), "Trying out the fixes")

    screen, release = (load_policy(Path(x)) for x in (p.settings.screen_policy, p.settings.release_policy))
    base = base or evaluate(p, dev, PLAIN, 3, processes)
    done = try_out(
        p.store,
        configs,
        base,
        screen,
        configs[0].config_id.rsplit("-", 1)[0],
        lambda c: evaluate(p, dev, c, 3, processes),
    )
    tried = {k: r["result"] for k, r in done["tried"].items()}
    if done["best"] is None:
        return {"why": "No fix held up on the development tasks.", "tried": tried}
    r = decide(p.store, evaluate(p, test, PLAIN, 3, processes), evaluate(p, test, done["best"], 3, processes), release)
    return {"tried": tried, "config": done["best"].config_id, "decision": r["decision_id"], "result": r["result"], "cut": r["cost"]["cut"],
            "why": "It passed every check on past work." if r["result"] == "ship" else "It did not pass the release gate."}  # fmt: skip

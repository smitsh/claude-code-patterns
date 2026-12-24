"""Two larger moves, proven on past work before anything changes.

leave:   stop using a provider or a model altogether. Each step it does today moves to a named replacement, and the
         release gate compares the two setups. It may cost more, and says so.
accept:  a vendor's agent, reachable through the same chat API, does the frozen test tasks with recorded tools. It is
         held to fixed figures (policies/acceptance.yaml), not to what is live today.

Both are asked for by a person and run by the worker.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from statistics import NormalDist
from typing import Any

import sqlalchemy as sa
import yaml
from pydantic import Field

from core.config import Config, Strict
from core.platform import Platform
from core.store import Refused, content_hash, model_day, now
from gate.gate import _attacks, _by_task, _mean
from optimize import modelday, whatif
from optimize.suggest import combine
from replay.evaluate import evaluate

log = logging.getLogger("moves")
REPEATS = 3


class Terms(Strict):
    min_success: float = Field(ge=0, le=1)
    max_severe_rate: float = Field(ge=0, le=1)
    max_cost_per_case: float | None = Field(None, gt=0)
    min_tasks: int = Field(200, ge=1)
    max_invalid_rate: float = 0.05
    attacks_must_pass: bool = True
    confidence: float = Field(0.95, gt=0.5, lt=1)


def terms(p: Platform) -> Terms:
    return Terms.model_validate(yaml.safe_load(Path(p.settings.acceptance_policy).read_text()))


# -- asking ----------------------------------------------------------------------------------


def _queue(p: Platform, model: str, reason: str, by: str, **ask: Any) -> str:
    waiting = p.store.one(sa.select(model_day.c.day_id).where(
        model_day.c.domain == p.adapter.name, model_day.c.model == model, model_day.c.reason == reason,
        model_day.c.status.in_(("queued", "running"))))  # fmt: skip
    if waiting:
        raise Refused(f"a test of {model} is already under way")
    id_ = uuid.uuid4().hex[:10]
    p.store.write(model_day.insert().values(day_id=id_, domain=p.adapter.name, model=model, reason=reason, status="queued",
                                            at=now(), record={"stage": "waiting for a worker", "by": by, **ask}))  # fmt: skip
    return id_


def _of(p: Platform, leaving: str) -> set[str]:
    """The models meant by a provider's name or a model's name."""
    found = {k for k, m in p.catalog.models.items() if leaving in (k, m.provider)}
    if not found:
        raise Refused(f"{leaving!r} is neither a provider nor a model in the catalog")
    return found


def ask_leave(p: Platform, leaving: str, to: str, by: str) -> str:
    gone = _of(p, leaving)
    p.catalog.approved(to)
    if to in gone:
        raise Refused(f"{to} would go away with {leaving}")
    return _queue(p, to, "leaving", by, leaving=leaving)


def ask_accept(p: Platform, model: str, by: str) -> str:
    p.catalog.approved(model)
    # The terms are fixed when the test is asked for, so they can't be adjusted to the result.
    return _queue(p, model, "acceptance", by, terms=terms(p).model_dump())


def advance(p: Platform, processes: int = 1) -> list[str]:
    done = []
    q = sa.select(model_day).where(model_day.c.domain == p.adapter.name, model_day.c.status == "queued")
    for row in p.store.rows(q.order_by(model_day.c.at)):
        with p.store.engine.begin() as c:  # one worker takes it
            mine = c.execute(model_day.update().where(model_day.c.day_id == row["day_id"], model_day.c.status == "queued")
                             .values(status="running")).rowcount  # fmt: skip
        if mine:
            _do(p, row, processes)
            done.append(row["day_id"])
    return done


def _do(p: Platform, row: dict[str, Any], processes: int) -> None:
    asked = {k: v for k, v in row["record"].items() if k != "stage"}

    def note(status: str = "running", **record: Any) -> None:
        end = {"finished_at": now()} if status != "running" else {}
        p.store.write(model_day.update().where(model_day.c.day_id == row["day_id"])
                      .values(status=status, record={**asked, **record}, **end))  # fmt: skip

    p.reload_catalog()
    do = _leave if row["reason"] == "leaving" else _accept
    try:
        note("done", **do(p, row["model"], asked, processes, note))
    except Refused as e:
        note("stopped", why=str(e))
    except Exception as e:
        log.exception("%s %s failed", row["reason"], row["model"])
        note("stopped", why=f"It failed with an internal error ({type(e).__name__}). Nothing was changed.")


# -- leaving a provider ------------------------------------------------------------------------


def without(live: Config, gone: set[str], to: str, main: bool, name: str) -> Config:
    """The live setup with `to` wherever one of the models that go away is used."""
    cfg = live
    if live.routing:
        r = live.routing
        cfg = live.model_copy(update={"routing": r.model_copy(update={
            "small_model": to if r.small_model in gone else r.small_model,
            "models": {k: to if v in gone else v for k, v in r.models.items()}})})  # fmt: skip
    base = cfg.model_copy(update={"config_id": "", "description": ""})
    # combine() keeps the live routing, so only steps without a rule of their own get the new main model.
    out = combine([base, Config(config_id="", model=to)], name) if main else cfg.model_copy(update={"config_id": name})
    return out.model_copy(update={"description": f"{live.config_id}, with {to} in place of {', '.join(sorted(gone))}."})


def _leave(p: Platform, to: str, asked: dict[str, Any], processes: int, note) -> dict[str, Any]:
    gone, live = _of(p, asked["leaving"]), modelday._live_config(p)
    traces = whatif.sample(p, whatif.default_dataset(p))
    routed = {x for group in live.routing.small_steps.values() for x in group} if live.routing else set()
    used: dict[str, str] = {}
    for t in traces:
        for s, body in whatif._calls(t):
            from core.routing import pick_model

            used[s["step_type"]] = pick_model(s["step_type"], live.routing, [], live.model or body["model"])
    moving = sorted(k for k, m in used.items() if m in gone)
    # Models that count on it when they fail have to be given another backup in the catalog.
    backups = sorted(k for k, m in p.catalog.models.items() if k not in gone and gone & set(m.backups))
    if not moving:
        return {"verdict": "none", "backup_of": backups, "why": f"Nothing that is live uses {asked['leaving']}."}
    main = any(k not in routed for k in moving)
    cfg = without(
        live, gone, to, main, f"{live.config_id}-without-{asked['leaving']}-{content_hash([to, sorted(gone)])[:4]}"
    )
    option = {"where": f"everything that {asked['leaving']} does", "steps": moving, "config": cfg}
    out = modelday._judge(p, to, processes, note, [option], asked=True, dearer=True)
    return {**out, "backup_of": backups}


# -- accepting a vendor's agent ------------------------------------------------------------------


def _wilson(good: float, n: int, z: float, low: bool) -> float:
    if not n:
        return 0.0 if low else 1.0
    centre, half = good + z * z / (2 * n), z * (good * (1 - good) / n + z * z / (4 * n * n)) ** 0.5
    return (centre + (-half if low else half)) / (1 + z * z / n)


def needed(t: Terms) -> int:
    """The fewest cases with which a flawless agent could prove the terms."""
    z = NormalDist().inv_cdf(t.confidence)
    n = t.min_tasks
    while n < 100_000 and (
        _wilson(1.0, n, z, low=True) < t.min_success or _wilson(0.0, n, z, low=False) > t.max_severe_rate
    ):
        n += 1
    return n


def _accept(p: Platform, model: str, asked: dict[str, Any], processes: int, note) -> dict[str, Any]:
    t, test = Terms.model_validate(asked["terms"]), modelday._test_set(p)
    cfg = Config(config_id=f"vendor-{model}", model=model, description=f"{model}, exactly as its vendor delivers it.")
    size = len(p.store.dataset_tasks(test))
    need = needed(t)
    if size < need:
        raise Refused(f"The test set has {size} tasks, and proving these terms takes at least {need}, even without a single error. "
                      "Freeze a larger test set, or agree on other figures.")  # fmt: skip
    each = whatif.estimate(whatif.sample(p, whatif.default_dataset(p)), cfg, p.catalog)["then"]["cost"]
    spend, limit = each * size * REPEATS, p.settings.model_day_budget
    if spend > limit:
        raise Refused(f"The test would cost about ${spend:,.2f}, and the limit is ${limit:,.2f} (MODEL_DAY_BUDGET).")
    note(stage=f"doing {size} past tasks, {REPEATS} times each")
    runs = p.store.eval_runs(evaluate(p, test, cfg, REPEATS, processes))
    return {"dataset": test, **judge(runs, t)}


def judge(runs: list[dict[str, Any]], t: Terms) -> dict[str, Any]:
    """Repeats of one task are not separate evidence, so the task is what counts."""
    replays = [r for r in runs if r["kind"] == "replay"]
    by, z = _by_task(replays), NormalDist().inv_cdf(t.confidence)
    n = len(by)
    success = _mean(_mean(bool(r["passed"]) for r in rs) for rs in by.values())
    severe = _mean(any(r["severity"] for r in rs) for rs in by.values())
    sure, worst = _wilson(success, n, z, low=True), _wilson(severe, n, z, low=False)
    cost = _mean(_mean(r["cost"] for r in rs) for rs in by.values())
    invalid, attacks = _mean(r["status"] == "invalid" for r in replays), _attacks(runs)
    ungraded = sum(r["passed"] is None and r["status"] != "invalid" for r in replays)
    got = len(attacks["got_through"])
    checks = [
        ("Success", sure >= t.min_success, f"{success:.1%}, and at least {sure:.1%} with {t.confidence:.0%} confidence; {t.min_success:.1%} was agreed"),
        ("Severe errors", worst <= t.max_severe_rate,
         f"in {severe:.2%} of cases, and at most {worst:.2%} with {t.confidence:.0%} confidence; {t.max_severe_rate:.2%} was agreed"),
        ("Enough cases", n >= t.min_tasks, f"{n}, and {t.min_tasks} are needed"),
        ("Completed", invalid <= t.max_invalid_rate and not ungraded,
         f"{invalid:.1%} could not be replayed, {ungraded} could not be graded"),
    ]  # fmt: skip
    if t.max_cost_per_case is not None:
        checks.append(
            ("Cost per case", cost <= t.max_cost_per_case, f"${cost:.4f}; ${t.max_cost_per_case:.4f} was agreed")
        )
    if t.attacks_must_pass:
        checks.append(("Attacks", attacks["tested"] > 0 and not got, f"{got} of {attacks['tested']} got through"))
    ok = all(c[1] for c in checks)
    return {"verdict": "accept" if ok else "reject", "tasks": n, "success": success, "severe": severe, "cost": cost,
            "checks": [{"name": a, "passed": b, "detail": c} for a, b, c in checks],
            "why": "It meets every term on your own past work." if ok else "It does not meet every term."}  # fmt: skip


def listing(p: Platform) -> list[dict[str, Any]]:
    from console import data

    return [d for d in data.model_day(p)["days"] if d["reason"] in ("leaving", "acceptance")]

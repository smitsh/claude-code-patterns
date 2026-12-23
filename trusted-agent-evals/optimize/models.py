"""Which model to use for each kind of step, and how sure we are.

The best model for a step is the cheapest one that kept quality when this customer's own tasks were
replayed. Until that has been tested, the answer is an estimate and is labelled as one.
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa

from core.config import Catalog, Config, step_matches
from core.store import Store, decision


def advise(report: dict[str, Any], catalog: Catalog, store: Store) -> list[dict[str, Any]]:
    evidence = [
        (store.get_config(d["record"]["versions"]["configs"]["candidate"]["id"]), d)
        for d in store.rows(sa.select(decision).order_by(decision.c.at.desc()))
    ]
    out = []
    for s in report["steps"]:
        options = []
        for name, m in catalog.models.items():
            if name == s["model"] or not m.approved_for_customer_data:
                continue
            cost = m.prices.cost(s["input"], s["cached"], s["output"]) / max(1, report["tasks"])
            if cost < s["cost_per_task"]:
                proof = _proof(evidence, s["step_type"], name)
                options.append({
                    "model": name, "cost_per_task": cost,
                    "evidence": "untested" if proof is None else "passed" if proof["result"] == "ship" else "failed",
                    "decision_id": proof and proof["decision_id"],
                    "on_test_set": bool(proof and proof["record"]["policy"]["needs_test_set"]),
                })  # fmt: skip
        options.sort(key=lambda o: o["cost_per_task"])
        good = next((o for o in options if o["evidence"] == "passed"), None)
        to_try = next((o for o in options if o["evidence"] == "untested"), None) if s["routine"] else None
        pick = good or to_try
        if good:
            why = "Held quality in replay. Falls back to the large model when an answer looks wrong."
        elif to_try:
            why = "Only looks things up, so a cheaper model may do. Not tested yet: the saving is an estimate."
        elif s["routine"] and options:
            why = "Cheaper models failed the replay."
        elif not s["routine"]:
            why = "Decides or acts, so it stays on the large model."
        else:
            why = "Already on the cheapest approved model."
        out.append({
            "step_type": s["step_type"], "current": s["model"], "cost_per_task": s["cost_per_task"], "share": s["share"],
            "recommended": pick["model"] if pick else s["model"],
            "status": "proven" if good and good["on_test_set"] else "screened" if good else "try" if to_try else "keep",
            "saving_per_task": s["cost_per_task"] - pick["cost_per_task"] if pick else 0.0,
            "why": why, "options": options,
        })  # fmt: skip
    return out


def _proof(evidence: list[tuple[Config, dict[str, Any]]], step_type: str, model: str) -> dict[str, Any] | None:
    """The best evidence for this model on this step: a test-set pass, then a development pass, then a failure.

    A failure counts only if the model was the sole change; otherwise something else may be to blame.
    """
    tests = [(c, d) for c, d in evidence if _uses(c, step_type, model)]
    passed = [d for _, d in tests if d["result"] == "ship"]
    on_test_set = [d for d in passed if d["record"]["policy"]["needs_test_set"]]
    alone = [d for c, d in tests if d["result"] != "ship" and c.content == Config(
        config_id="", model=c.model, routing=c.routing).content]  # fmt: skip
    return next(iter([*on_test_set, *passed, *alone]), None)


def _uses(cfg: Config, step_type: str, model: str) -> bool:
    if cfg.model == model:
        return True
    r = cfg.routing
    return bool(r and r.small_model == model
                and any(step_matches(p, step_type) for ps in r.small_steps.values() for p in ps))  # fmt: skip

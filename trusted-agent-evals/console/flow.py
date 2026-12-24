"""How things hang together: what each connected system feeds, and one list of changes from first finding to live."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import sqlalchemy as sa

from connectors import sync as connectors
from connectors.catalog import SPECS
from connectors.send import outlets
from console import data
from core.platform import Platform
from core.store import Refused, hold, now, outcome, rulebook, run, signal, task
from optimize import specialist

PUSHED = {"api": "Gateway API", "console": "People in Review", "demo": "Simulated history"}


def feeds(p: Platform) -> dict[str, Any]:
    """Names and counts only, so everyone may see it."""
    mine = sa.select(task.c.task_id).where(task.c.domain == p.adapter.name)

    def by_source(t: sa.Table) -> dict[str, int]:
        q = sa.select(t.c.source, sa.func.count(sa.distinct(t.c.task_id)).label("n")).where(t.c.task_id.in_(mine))
        return {r["source"]: r["n"] for r in p.store.rows(q.group_by(t.c.source))}

    verified, hinted = by_source(outcome), by_source(signal)
    out: dict[str, list[dict[str, Any]]] = {"outcomes": [], "signals": [], "documents": [], "traces": []}
    for c in connectors.listing(p):
        x, state = c["connection"], c["state"]
        spec = SPECS.get(x["type"])
        tasks = {"outcomes": verified.pop("connector:" + x["name"], 0), "signals": hinted.pop(x["name"], 0),
                 "traces": (state.get("counts") or {}).get("matched", 0)}.get(x["use"])  # fmt: skip
        out[x["use"]].append({"name": x["name"], "system": spec.title if spec else "Database (SQL)", "connected": True,
                              "last": state.get("last"), "error": state.get("error"), "tasks": tasks})  # fmt: skip
    for use, rest in (("outcomes", verified), ("signals", hinted)):
        for source, n in sorted(rest.items(), key=lambda x: -x[1]):
            name = PUSHED.get(source, source.removeprefix("connector:"))
            out[use].append({"name": name, "system": None, "connected": False, "last": None, "error": None, "tasks": n})

    books = p.store.rows(
        sa.select(rulebook.c.status, sa.func.count().label("n")).where(rulebook.c.domain == p.adapter.name)
        .group_by(rulebook.c.status))  # fmt: skip
    whole = sa.and_(data._live(p), run.c.parent_run_id.is_(None), run.c.started_at >= now() - timedelta(days=data.DAYS))
    tasks = p.store.one(sa.select(sa.func.count().label("n"), sa.func.count(run.c.passed).label("graded")).where(whole))
    return {
        "feeds": out, "alerts_to": outlets(), "rulebooks": {r["status"]: r["n"] for r in books},
        "tasks": tasks["n"], "verified": tasks["graded"], "window_days": data.DAYS,
        "flagged": len(connectors.to_look_at(p, 1000)),
        "waiting": len(p.store.rows(sa.select(hold.c.hold_id).where(hold.c.status == "pending"))),
    }  # fmt: skip


# -- changes -------------------------------------------------------------------------------


def changes(p: Platform) -> dict[str, Any]:
    """A new model, a fix, a change of provider and an own model are all the same thing to the person who decides."""
    rel = data.releases(p)
    active = rel["active"] or "as-is"
    rolled: dict[str, dict[str, Any]] = {}
    for r in rel["rollouts"]:
        rolled.setdefault(r["decision"], r)
    loose = [("day", d) for d in data.model_day(p)["days"]] + [("own", d) for d in specialist.listing(p)]
    asked = {d["evidence"]: (kind, d) for kind, d in loose if d.get("evidence")}
    parts: dict[str, str] = {}
    out = []
    for d in rel["decisions"]:
        kind, source = asked.get(d["id"], (None, None))
        base = d["versions"]["configs"]["baseline"]["id"]
        row = {"id": d["id"], "at": d["at"], "decision": d, "day": None, "own": None, "rollout": rolled.get(d["id"]),
               "test": _numbers(d, source), "setup": d["config"], "approved_by": d["approved_by"], "why": None,
               "monthly_saving": source and source["monthly_saving"], "against": base}  # fmt: skip
        row |= _named(source, kind) if source else _named_config(p, d, parts)
        if source:
            row |= {kind: source, "why": source["why"]}
        ro = row["rollout"]
        if d["live"]:
            row["stage"] = "live"
        elif ro and ro["status"] == "running":
            row["stage"] = "rollout"
        elif ro and ro["status"] in ("reverted", "stopped"):
            row["stage"] = "stepped_back"
        elif d["approved_by"]:
            row["stage"] = "replaced"
        elif d["result"] != "ship":
            row["stage"] = "blocked"
        elif d["backup_for"] and d["config"].startswith("backup-"):
            row["stage"] = "backup"
        else:
            row["stage"] = "ready" if base == active else "outdated"
        out.append(row)

    # What has no release test: still being tested, given up before the final test, or an acceptance test.
    shown = {x["id"] for x in out}
    for kind, d in loose:
        if d.get("evidence") in shown:
            continue
        tried = (d.get("tried") or [{}])[0] if kind == "day" else d
        if d["status"] in ("queued", "running", "training", "testing"):
            stage = "testing"
        elif d["status"] == "exported":
            stage = "to_train"
        elif d.get("reason") == "acceptance" and d["status"] == "done":
            stage = "accepted" if d["verdict"] == "accept" else "not_accepted"
        else:
            stage = "not_tested" if d["status"] == "stopped" else "not_worth"
        out.append({"id": d["id"], "at": d["at"] if isinstance(d["at"], str) else data._utc(d["at"]), "stage": stage,
                    "decision": None, "day": None, "own": None, "rollout": None, "approved_by": None, "setup": None,
                    "against": None, "monthly_saving": None, "test": tried.get("test") or tried.get("dev"),
                    "why": d.get("why"), **_named(d, kind), kind: d})  # fmt: skip
    out.sort(key=lambda x: x["at"], reverse=True)
    names = {x["setup"]: x["title"] for x in out if x["setup"]}
    return {"changes": out, "active": rel["active"], "previous": rel["previous"], "passthrough": rel["passthrough"],
            "stages": rel["stages"], "titles": names, "live": next((x["id"] for x in out if x["stage"] == "live"), None)}  # fmt: skip


def _numbers(d: dict[str, Any], source: dict[str, Any] | None) -> dict[str, Any]:
    done = source and (source.get("test") or (source.get("result") or {}).get("test"))
    return done or {
        "cost_before": d["cost"]["baseline"], "cost": d["cost"]["candidate"], "cut": d["cost"]["cut"],
        "success_before": d["success"]["baseline"], "success": d["success"]["candidate"], "tasks": d["success"]["tasks"],
        "severe_before": d["severe"]["baseline_rate"], "severe": d["severe"]["candidate_rate"],
        "failed": [c["detail"] for c in d["checks"].values() if not c["passed"]],
    }  # fmt: skip


def _named(d: dict[str, Any], kind: str) -> dict[str, Any]:
    if kind == "own":
        return {"title": f"Use own model {d['name']}", "sub": f"For {', '.join(d['steps'])}",
                "origin": f"Trained for {d['by']}", "found_in": "own"}  # fmt: skip
    by = f"Asked for by {d['by']}" if d.get("by") else None
    if d["reason"] == "leaving":
        return {"title": f"Stop using {d['leaving']}", "sub": f"{d['model']} takes over its work",
                "origin": by or "Asked for by a person", "found_in": "providers"}  # fmt: skip
    if d["reason"] == "acceptance":
        return {"title": f"Acceptance test of {d['model']}", "sub": "Held to the agreed terms",
                "origin": by or "Asked for by a person", "found_in": "providers"}  # fmt: skip
    where = (d.get("result") or {}).get("where")
    origin = {"new": "New in the catalog", "price": "Its price changed"}.get(d["reason"], by or "Asked for by a person")
    return {"title": f"Use {d['model']}", "sub": f"For {where}" if where else "On your own past work",
            "origin": origin, "found_in": "providers"}  # fmt: skip


def _named_config(p: Platform, d: dict[str, Any], known: dict[str, str]) -> dict[str, Any]:
    what = d["what"] or d["config"]
    if d["config"].startswith("fix-"):
        pieces = what.removeprefix("Combines ").rstrip(".").split(", ") if what.startswith("Combines ") else []
        for x in pieces:
            if x not in known:
                try:
                    known[x] = p.store.get_config(x).description or x
                except Refused:
                    known[x] = x
        sub = f"{len(pieces)} fixes together" if pieces else what
        return {"title": "Stop avoidable cost", "sub": sub, "origin": "In the savings report", "found_in": "find",
                "parts": [known[x] for x in pieces]}  # fmt: skip
    if d["backup_for"] and d["config"].startswith("backup-"):
        return {"title": f"Clear {d['config'].removeprefix('backup-')} as a backup", "sub": f"For {', '.join(d['backup_for'])}",
                "origin": "Needed for failover", "found_in": "reliability"}  # fmt: skip
    title, _, rest = what.rstrip(".").partition(" by ")
    return {
        "title": title,
        "sub": f"By {rest}" if rest else d["config"],
        "origin": "Proposed by a person",
        "found_in": "try",
    }

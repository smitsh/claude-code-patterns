"""The file that an auditor asks for: who approved what, on what evidence, and what was stopped.

It holds no customer content. Every file's hash is in manifest.json, which is signed with this deployment's key, so
`agenteval evidence --check FILE` shows whether anything was changed afterwards.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from datetime import timedelta
from html import escape
from typing import Any

import sqlalchemy as sa

from core.platform import Platform
from core.store import Refused, audit, decision, hold, incident, now, registry, rollout, rubric, rulebook, run, task
from graders import rulebook as books


def build(p: Platform, days: int, by: str) -> bytes:
    if not 1 <= days <= 3650:
        raise Refused("choose between 1 and 3650 days")
    since, s = now() - timedelta(days=days), p.store
    files: dict[str, str] = {}

    decided = s.rows(sa.select(decision).where(decision.c.at >= since).order_by(decision.c.at))
    files["release_tests.csv"] = _csv(
        ["decision", "at", "result", "change", "compared_with", "dataset", "dataset_hash", "tasks", "success_before", "success_after",
         "severe_before", "severe_after", "attacks_tried", "attacks_through",
         "cost_cut", "failed_checks", "approved_by", "approved_at"],
        ([d["decision_id"], d["at"], d["result"], d["record"]["versions"]["configs"]["candidate"]["id"],
          d["record"]["versions"]["configs"]["baseline"]["id"], d["record"]["versions"]["dataset"]["name"],
          d["record"]["versions"]["dataset"]["hash"], d["record"]["success"]["tasks"], d["record"]["success"]["baseline"],
          d["record"]["success"]["candidate"], d["record"]["severe"]["baseline_rate"], d["record"]["severe"]["candidate_rate"],
          d["record"]["attacks"]["candidate"]["tested"], len(d["record"]["attacks"]["candidate"]["got_through"]),
          d["record"]["cost"]["cut"], "; ".join(k for k, c in d["record"]["checks"].items() if not c["passed"]),
          d["approved_by"], d["approved_at"]] for d in decided))  # fmt: skip
    files["rollouts.csv"] = _csv(
        ["rollout", "change", "in_place_of", "approved_by", "at", "share_of_new_tasks", "what_happened"],
        ([r["rollout_id"], r["config_id"], r["control"], r["approved_by"], e["at"], e["share"], e["what"]]
         for r in s.rows(sa.select(rollout).where(rollout.c.started_at >= since).order_by(rollout.c.started_at))
         for e in r["record"]))  # fmt: skip
    ours = sa.select(run.c.run_id).join(task, task.c.task_id == run.c.task_id).where(task.c.domain == p.adapter.name)
    holds = s.rows(
        sa.select(hold)
        .where(hold.c.at >= since, sa.or_(hold.c.run_id.is_(None), hold.c.run_id.in_(ours)))
        .order_by(hold.c.at)
    )
    files["stopped_and_reviewed_actions.csv"] = _csv(
        ["id", "at", "run", "action", "guard", "reason", "result", "decided_by", "decided_at"],
        ([h["hold_id"], h["at"], h["run_id"], h["tool"], h["guard"], h["reason"], h["status"], h["decided_by"], h["decided_at"]]
         for h in holds))  # fmt: skip
    files["outages.csv"] = _csv(["model", "backup", "reason", "from", "until"], (
        [i["model"], i["backup"], i["reason"], i["opened_at"], i["closed_at"]]
        for i in s.rows(sa.select(incident).where(incident.c.opened_at >= since).order_by(incident.c.opened_at))))  # fmt: skip
    files["console_log.csv"] = _csv(["at", "who", "what", "about"], (
        [a["at"], a["who"], a["action"], a["target"]]
        for a in s.rows(sa.select(audit).where(audit.c.at >= since).order_by(audit.c.at))))  # fmt: skip
    found = [books.get(p, r["book_id"]) for r in s.rows(sa.select(rulebook.c.book_id).where(rulebook.c.domain == p.adapter.name)
                                                       .order_by(rulebook.c.created_at))]  # fmt: skip
    files["rulebooks.json"] = _json([{k: b[k] for k in ("book_id", "status", "created_by", "created_at", "edited_by", "approved_by",
                                                       "approved_at")} | {"rules": [r.model_dump() for r in b["rules"]]}
                                    for b in found])  # fmt: skip
    files["judge_rubrics.csv"] = _csv(["rubric", "status", "written_by", "approved_by", "approved_at"], (
        [r["rubric_id"], r["status"], r["model"], r["approved_by"], r["approved_at"]]
        for r in s.rows(sa.select(rubric).where(rubric.c.domain == p.adapter.name).order_by(rubric.c.created_at))))  # fmt: skip
    files["agent_rules.json"] = _json(p.adapter.domain.model_dump(exclude_none=True))
    files["models.json"] = _json({n: {"provider": m.provider, "approved_for_customer_data": m.approved_for_customer_data,
                                      "backups": m.backups} for n, m in p.catalog.models.items()})  # fmt: skip
    live = s.one(sa.select(registry.c.active))["active"] or "the agent as it is"
    files["summary.html"] = _summary(p, days, by, live, decided, holds, len(found))

    manifest = {"agent": p.adapter.name, "made_at": now().isoformat(), "made_by": by, "days": days, "simulated": p.simulated,
                "files": {n: hashlib.sha256(t.encode()).hexdigest() for n, t in files.items()}}  # fmt: skip
    manifest["signature"] = _sign(p, manifest)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in {**files, "manifest.json": _json(manifest)}.items():
            z.writestr(name, text)
    return out.getvalue()


def check(p: Platform, data: bytes) -> list[str]:
    """What is wrong with a pack; nothing if it is as it was made."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            content = {n: z.read(n) for n in names}
        manifest = json.loads(content.pop("manifest.json"))
        signature = manifest.pop("signature")
    except (zipfile.BadZipFile, KeyError, ValueError):
        return ["this is not an evidence pack"]
    out = [] if signature == _sign(p, manifest) else ["the manifest was changed, or another deployment made it"]
    out += [f"{n} is listed twice" for n in {n for n in names if names.count(n) > 1}]
    listed = manifest["files"]
    out += [
        f"{n} was changed" for n, h in listed.items() if n in content and hashlib.sha256(content[n]).hexdigest() != h
    ]
    out += [f"{n} is missing" for n in listed if n not in content] + [
        f"{n} was added" for n in content if n not in listed
    ]
    return out


def _sign(p: Platform, manifest: dict[str, Any]) -> str:
    return p.store.cipher.mac("evidence:" + json.dumps(manifest, sort_keys=True))


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, default=str)


def _csv(head: list[str], rows) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(head)
    for r in rows:
        # A cell that starts like a formula would run when the file is opened in a spreadsheet.
        w.writerow(["'" + x if isinstance(x, str) and x[:1] in "=+-@\t\r" else x for x in r])
    return out.getvalue()


def _summary(p, days, by, live, decided, holds, book_count) -> str:
    shipped = [d for d in decided if d["result"] == "ship"]
    rows = [
        ("Agent", p.adapter.name), ("Period", f"the last {days} days"), ("Made", f"{now():%d %B %Y, %H:%M} UTC, by {by}"),
        ("Live setup", live), ("Changes tested", f"{len(decided)}: {len(shipped)} passed, {len(decided) - len(shipped)} blocked"),
        ("Changes approved by a named person", sum(bool(d["approved_by"]) for d in decided)),
        ("Risky actions stopped by a rule", sum(h["status"] == "blocked" for h in holds)),
        ("Actions decided by a person", sum(h["status"] in ("approved", "rejected") for h in holds)), ("Rulebooks", book_count),
    ]  # fmt: skip
    note = "<p><strong>Everything in this pack comes from simulated data.</strong></p>" if p.simulated else ""
    body = "".join(f"<tr><th>{escape(str(k))}</th><td>{escape(str(v))}</td></tr>" for k, v in rows)
    return ("<!doctype html><meta charset=utf-8><title>Evidence pack</title><style>body{font:16px/1.5 system-ui;max-width:42rem;"
            "margin:3rem auto;padding:0 1rem}th{text-align:left;padding:.4rem 2rem .4rem 0;font-weight:500}</style>"
            f"<h1>Evidence pack</h1>{note}<table>{body}</table><p>The other files hold the details. They contain no customer "
            "content. manifest.json lists the hash of each file and is signed.</p>")  # fmt: skip

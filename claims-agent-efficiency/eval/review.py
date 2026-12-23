"""Blind adjuster review of claims where the two configs disagree."""

from __future__ import annotations

from typing import Any

from data.redact import Redactor
from eval.report import is_reviewed
from gateway.store import Conflict, Store


def _swapped(store: Store, replay_id: str, claim_id: str) -> bool:
    """Side assignment is keyed, so it cannot be worked out from the ids."""
    return int(store.cipher.mac(f"blind:{replay_id}:{claim_id}")[:8], 16) % 2 == 1


def _side(task: dict[str, Any], redact: Redactor) -> dict[str, Any]:
    # Live answers hold real values and replayed ones pseudonyms, which would give the arm away.
    return redact.record({"recommendation": task["recommendation"], "fields": task["fields"]})


def _pairs(store: Store, replay_id: str):
    tasks = store.replay_tasks(replay_id)
    redact = Redactor(store.cipher)
    for i in store.replay_items(replay_id):
        if i["status"] != "done":
            continue
        b, k = tasks[i["baseline_task"]], tasks[i["candidate_task"]]
        if b["invalid_reason"] or k["invalid_reason"]:
            continue
        sides = [_side(b, redact), _side(k, redact)]
        if sides[0] != sides[1]:
            yield i["claim_id"], (b, k), sides


def queue(store: Store, replay_id: str) -> list[dict[str, Any]]:
    out = []
    for claim_id, (b, k), sides in _pairs(store, replay_id):
        if is_reviewed(b) and is_reviewed(k):
            continue
        if _swapped(store, replay_id, claim_id):
            sides.reverse()
        severities = [next((s["severity"] for s in t["scores"] if s["grader"] == "auto"), None) for t in (b, k)]
        record = store.get_claim(claim_id)
        out.append(
            {
                "claim_id": claim_id,
                "claim": record["input"],
                "evidence": record["recorded"],
                # Set when either side may be severe, so it does not hint at which.
                "required": severities[0] != severities[1],
                "a": sides[0],
                "b": sides[1],
            }
        )
    return sorted(out, key=lambda r: (not r["required"], store.cipher.mac(r["claim_id"])))


def submit(
    store: Store, replay_id: str, claim_id: str, reviewer: str, accept_a: bool, accept_b: bool, note: str
) -> None:
    for cid, (b, k), _ in _pairs(store, replay_id):
        if cid != claim_id:
            continue
        accepted = [accept_a, accept_b]
        if _swapped(store, replay_id, claim_id):
            accepted.reverse()
        if any(is_reviewed(t) and not _reviewed_by(t, reviewer) for t in (b, k)):
            raise Conflict("already reviewed by another adjuster")
        for t, ok in zip((b, k), accepted, strict=True):
            store.add_score(t["task_id"], f"adjuster:{reviewer}", ok, None, note)
        return
    raise KeyError(claim_id)


def _reviewed_by(task: dict[str, Any], reviewer: str) -> bool:
    return any(s["grader"] == f"adjuster:{reviewer}" for s in task["scores"])

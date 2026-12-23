"""Redact past claims, split them into tuning and holdout sets, and store them for replay.

    python -m data.import_claims claims.jsonl [--tuning 300] [--holdout 2000] [--holdout-set holdout]

One JSON object per line:
    claim_id   str
    input      what the agent was given
    recorded   [{"tool", "args", "result"}]  every tool call the agent made on this claim
    snapshot   [{"tool", "args", "result"}]  point-in-time reads for calls it did not make (optional)
    verified   {"recommendation", "fields"}  the adjuster-verified answer
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from data.redact import Redactor
from gateway.store import RECOMMENDATIONS, Conflict, Store, is_holdout


def check(record: dict[str, Any]) -> None:
    for key in ("claim_id", "input", "recorded", "verified"):
        if key not in record:
            raise ValueError(f"missing {key!r}")
    if record["verified"].get("recommendation") not in RECOMMENDATIONS:
        raise ValueError(f"verified recommendation must be one of {RECOMMENDATIONS}")
    if not isinstance(record["verified"].get("fields"), dict):
        raise ValueError("verified.fields must be an object")
    for call in [*record["recorded"], *record.get("snapshot", [])]:
        if not {"tool", "args", "result"} <= set(call):
            raise ValueError("each recorded call needs tool, args and result")


def import_claims(
    store: Store, records: list[dict[str, Any]], tuning: int, holdout: int, holdout_set: str = "holdout"
) -> dict[str, int]:
    """All-or-nothing on validation; the split is keyed and independent of file order."""
    if not is_holdout(holdout_set):
        raise Conflict("a holdout set is named holdout or holdout-<name>")
    seen: set[str] = set()
    for n, r in enumerate(records, 1):
        try:
            check(r)
            if r["claim_id"] in seen:
                raise ValueError("duplicate claim_id")
            if store.get_claim(r["claim_id"]):
                raise ValueError("claim already imported")
        except ValueError as e:
            raise Conflict(f"record {n}: {e}") from e
        seen.add(r["claim_id"])
    if len(records) < tuning + holdout:
        raise Conflict(f"{len(records)} claims supplied, {tuning + holdout} needed")
    ordered = sorted(records, key=lambda r: store.cipher.mac("split:" + r["claim_id"]))
    redact = Redactor(store.cipher)
    for i, r in enumerate(ordered[: tuning + holdout]):
        clean = {
            "claim_id": r["claim_id"],
            **redact.record({k: r.get(k, []) for k in ("input", "recorded", "snapshot", "verified")}),
        }
        store.add_claim("tuning" if i < tuning else holdout_set, clean)
    return {"tuning": tuning, "holdout": holdout, "unused": len(records) - tuning - holdout}


def main() -> None:
    from gateway.app import build_store
    from gateway.settings import Settings

    p = argparse.ArgumentParser()
    p.add_argument("file", type=Path)
    p.add_argument("--tuning", type=int, default=300)
    p.add_argument("--holdout", type=int, default=2000)
    p.add_argument("--holdout-set", default="holdout", help="holdout-2, ... for a fresh set of unseen claims")
    a = p.parse_args()
    records = [json.loads(line) for line in a.file.read_text().splitlines() if line.strip()]
    print(import_claims(build_store(Settings.from_env()), records, a.tuning, a.holdout, a.holdout_set))


if __name__ == "__main__":
    main()

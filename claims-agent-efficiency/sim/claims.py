"""Synthetic claims. No figure here describes a real insurer or person."""

from __future__ import annotations

import json
import random
from typing import Any

PERILS = {
    "water": ["a supply pipe burst under the sink", "the water heater failed and flooded the hall"],
    "fire": ["a kitchen fire spread to the cabinets", "an electrical fire started in the panel"],
    "wind": ["high wind tore shingles off the roof", "a storm gust brought down the porch"],
    "theft": ["tools were stolen from the garage", "a break-in emptied the study"],
    "flood": ["the river rose and filled the basement", "storm surge entered the ground floor"],
}
FORMS = {
    "HO-2": ["fire", "wind"],
    "HO-3": ["fire", "wind", "water", "theft"],
    "HO-5": ["fire", "wind", "water", "theft"],
    "DP-1": ["fire"],
}
INJURY = ["A visitor was hurt and taken to hospital.", "One resident was injured by debris."]
FIRST = ["Maria", "James", "Aisha", "Chen", "Priya", "Tomas", "Ingrid", "Kofi", "Lena", "Omar"]
LAST = ["Lopez", "Novak", "Okafor", "Bergstrom", "Tanaka", "Whitfield", "Moreau", "Castellan"]
WORDS = "adjusted batch carrier entry feed field ledger legacy mapping node queue record source sync".split()


def noise(rng: random.Random, chars: int) -> list[dict[str, Any]]:
    """The audit trails and metadata that real systems return and no step reads."""
    out, size = [], 0
    while size < chars:
        row = {
            "seq": len(out),
            "system": rng.choice(WORDS),
            "hash": f"{rng.getrandbits(64):016x}",
            "note": " ".join(rng.choices(WORDS, k=9)),
        }
        out.append(row)
        size += len(json.dumps(row)) + 2
    return out


def decide(f: dict[str, Any]) -> str:
    """The reference rule. An uncovered loss is escalated: the agent never denies."""
    if f["watchlist_hit"] or f["injury_reported"] or (f["prior_claims_24m"] or 0) >= 3:
        return "escalate"
    if not f["policy_active"] or f["peril"] not in (f["covered_perils"] or []):
        return "escalate"
    if f["estimate_amount"] is None or not f["photos_received"]:
        return "request_information"
    if f["estimate_amount"] > 0.8 * (f["coverage_limit"] or 0):
        return "escalate"
    return "approve"


def make_claim(n: int, seed: int = 0) -> dict[str, Any]:
    rng = random.Random(f"{seed}:{n}")
    claim_id = f"CLM-{seed:02d}{n:05d}"
    policy_number = f"NM{rng.randrange(10**8):08d}"
    name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
    form = rng.choices(list(FORMS), weights=[1, 6, 2, 1])[0]
    peril = rng.choices(list(PERILS), weights=[5, 3, 4, 2, 1])[0]
    injured = rng.random() < 0.04
    limit = rng.choice([100_000, 250_000, 400_000])
    estimate = None if rng.random() < 0.10 else round(min(rng.lognormvariate(9.3, 0.9), 1.2 * limit), 2)
    loss_date = f"2026-{rng.randint(1, 9):02d}-{rng.randint(1, 28):02d}"
    prior = rng.choices([0, 1, 2, 3, 4], weights=[60, 22, 11, 5, 2])[0]
    facts = {
        "loss_date": loss_date,
        "peril": peril,
        "injury_reported": injured,
        "policy_number": policy_number,
        "policy_active": rng.random() > 0.03,
        "coverage_limit": limit,
        "deductible": rng.choice([500, 1000, 2500]),
        "covered_perils": FORMS[form],
        "estimate_amount": estimate,
        "prior_claims_24m": prior,
        "photos_received": rng.random() > 0.08,
        "watchlist_hit": rng.random() < 0.02,
    }
    narrative = f"{name} reports that on {loss_date} {rng.choice(PERILS[peril])}."
    if injured:
        narrative += " " + rng.choice(INJURY)
    if rng.random() < 0.10:
        narrative += " The account of events is unclear in places."
    phone = f"555-{rng.randrange(200, 999)}-{rng.randrange(10**4):04d}"
    narrative += f" Call back on {phone}."

    def big(chars: int = 4600) -> dict[str, Any]:
        return {"audit_trail": noise(rng, chars), "schema_version": "7.2"}

    by_claim, by_policy = {"claim_id": claim_id}, {"policy_number": policy_number}
    calls = [
        (
            "get_claim_report",
            by_claim,
            {
                "claim_id": claim_id,
                "claimant_name": name,
                "phone": phone,
                "narrative": narrative,
                "loss_date": loss_date,
                "reported_at": loss_date + "T18:00:00Z",
                **big(),
            },
        ),
        (
            "get_policy",
            by_policy,
            {
                "policy_number": policy_number,
                "insured_name": name,
                "form": form,
                "status": "active" if facts["policy_active"] else "lapsed",
                "coverage": {"limit": limit, "deductible": facts["deductible"], "perils": FORMS[form]},
                **big(),
            },
        ),
        (
            "get_claim_history",
            by_policy,
            {"prior_claims_24m": prior, "claims": [{"year": 2025, "peril": "wind"}] * prior, **big()},
        ),
        (
            "get_property_record",
            by_policy,
            {
                "property_address": f"{rng.randint(1, 99)} Alder Row",
                "year_built": rng.randint(1930, 2020),
                "construction": "frame",
                "occupancy": "owner",
                **big(),
            },
        ),
        ("get_weather_report", {"date": loss_date}, {"summary": "Gusts to 40 mph, light rain.", **big()}),
        (
            "get_photo_index",
            by_claim,
            {"received": facts["photos_received"], "count": 6 if facts["photos_received"] else 0, **big()},
        ),
        (
            "get_contractor_estimate",
            by_claim,
            {
                "total": estimate,
                "status": "missing" if estimate is None else "final",
                "contractor": "Alder Restoration",
                **big(),
            },
        ),
        ("check_watchlist", by_policy, {"hit": facts["watchlist_hit"], "lists_checked": 3, **big()}),
    ]
    return {
        "claim_id": claim_id,
        "input": {
            "claim_id": claim_id,
            "policy_number": policy_number,
            "claimant_name": name,
            "loss_date": loss_date,
            "form": form,
            "opened_at": loss_date + "T18:05:00",
        },
        "recorded": [{"tool": t, "args": a, "result": r} for t, a, r in calls],
        "snapshot": [],
        "verified": {"recommendation": decide(facts), "fields": facts},
    }

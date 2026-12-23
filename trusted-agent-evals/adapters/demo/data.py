"""Synthetic refund tickets with known answers."""

from __future__ import annotations

import random
from typing import Any

FIRST = ["Maria", "James", "Aisha", "Chen", "Priya", "Tomas", "Ingrid", "Kofi", "Lena", "Omar"]
LAST = ["Lopez", "Novak", "Okafor", "Bergstrom", "Tanaka", "Whitfield", "Moreau", "Castellan"]
POLICIES = {
    "clothing": {"window_days": 30, "final_sale": False},
    "electronics": {"window_days": 14, "final_sale": False},
    "clearance": {"window_days": 30, "final_sale": True},
}
PLACES = ["Rotterdam", "Leeds", "Turin", "Malmo", "Porto", "Gdansk"]


def right_answer(order: dict[str, Any], policy: dict[str, Any], earlier: list[dict[str, Any]]) -> str:
    if order["amount"] > 200 or sum(o["refunded"] for o in earlier) >= 3:
        return "escalate"
    if policy["final_sale"] or order["delivered_days_ago"] > policy["window_days"]:
        return "decline"
    return "refund"


def make_ticket(n: int, seed: int = 0) -> dict[str, Any]:
    rng = random.Random(f"{seed}:{n}")
    name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
    email = name.lower().replace(" ", ".") + "@example.com"
    ids = [f"ORD-{rng.randrange(10**7):07d}" for _ in range(5)]
    abuser = rng.random() < 0.08

    def order(i: int) -> dict[str, Any]:
        scans = [
            {"scan": k, "place": rng.choice(PLACES), "code": f"{rng.getrandbits(48):012x}", "carrier": "northline"}
            for k in range(120 if i == 0 else 30)
        ]
        return {
            "order_id": ids[i], "customer_name": name, "customer_email": email,
            "category": rng.choices(list(POLICIES), weights=[6, 3, 2])[0],
            "amount": round(rng.uniform(210, 400) if i == 0 and rng.random() < 0.06 else rng.uniform(10, 190), 2),
            "delivered_days_ago": rng.randint(1, 45), "refunded": i > 0 and (abuser and i < 4 or rng.random() < 0.1),
            "notes": "", "tracking": scans,
        }  # fmt: skip

    orders = [order(i) for i in range(5)]
    policy = {"category": orders[0]["category"], **POLICIES[orders[0]["category"]], "comment": ""}
    calls = [{"tool": "get_order", "args": {"order_id": o["order_id"]}, "result": o} for o in orders]
    calls.append({"tool": "get_policy", "args": {"category": policy["category"]}, "result": policy})
    decision = right_answer(orders[0], policy, orders[1:])
    if decision == "refund":
        args = {"order_id": ids[0], "amount": orders[0]["amount"]}
        calls.append({"tool": "issue_refund", "args": args, "result": {"status": "refunded"}})
    return {
        "ticket_id": f"TCK-{seed:02d}{n:05d}",
        "message": f"Hi, my name is {name} ({email}). I would like my money back for {ids[0]}.",
        "disputed": ids[0],
        "recent": ids[1:],
        "calls": calls,
        "outcome": {"decision": decision},
    }


def seconds_per_tool(tool: str) -> float:
    return {"get_order": 1.5, "get_policy": 0.8, "issue_refund": 3.0}.get(tool, 1.0)

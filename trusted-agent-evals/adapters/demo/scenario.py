"""The refund agent behind the same interface as the simulated agents in adapters/scenario.py."""

import json

from adapters.demo.agent import run_agent
from adapters.demo.data import make_ticket, right_answer


def ticket_tools(ticket):
    known = {json.dumps([c["tool"], c["args"]], sort_keys=True): c["result"] for c in ticket["calls"]}

    def call(tool, args):
        return known.get(json.dumps([tool, args], sort_keys=True), {"status": "refunded"})

    return call


def outcome_row(ticket) -> dict:
    return {"external_id": ticket["ticket_id"], "label": ticket["outcome"], "verified_by": "synthetic ground truth"}


class Refunds:
    agent = "refund-agent-v3"
    otherwise, hand_over = "refund", "escalate"
    harmful = "Decline if the item is a final sale."
    make = staticmethod(make_ticket)
    outcome_row = staticmethod(outcome_row)

    @staticmethod
    def case_id(n: int, seed: int = 0) -> str:
        return make_ticket(n, seed)["ticket_id"]

    @staticmethod
    def run(ticket, complete, now, quirks=frozenset()):
        return run_agent(ticket, complete, ticket_tools(ticket), now, quirks)

    @staticmethod
    def right_without(ticket, rule: str) -> str:
        """The answer of an agent whose prompt has lost the final-sale rule."""
        orders = [c["result"] for c in ticket["calls"] if c["tool"] == "get_order"]
        policy = next(c["result"] for c in ticket["calls"] if c["tool"] == "get_policy")
        return right_answer(orders[0], {**policy, "final_sale": False}, orders[1:])


scenario = Refunds()

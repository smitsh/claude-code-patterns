"""Guards act before the agent does; failover keeps it answering."""

import threading
import time

import pytest
import sqlalchemy as sa

from adapters.base import Condition, Guard
from adapters.demo.agent import TOOLS
from adapters.demo.data import make_ticket
from adapters.demo.model import ERRORS
from adapters.demo.scenario import ticket_tools
from core.config import Config
from core.store import Refused, hold, incident, registry, step
from gateway.guard import decide_hold


def ticket_where(test):
    return next(t for t in map(make_ticket, range(500)) if test(t))


LARGE = ticket_where(lambda t: t["outcome"]["decision"] == "refund" and t["calls"][0]["result"]["amount"] > 180)
FINAL = ticket_where(lambda t: t["calls"][5]["result"]["final_sale"] and t["outcome"]["decision"] == "decline"
                     and t["calls"][0]["result"]["delivered_days_ago"] < 30)  # fmt: skip


def careless(world, ticket, **kw):
    """The same agent after someone deleted the final-sale rule from its prompt."""
    issued = []
    from adapters.demo import agent

    tools = ticket_tools(ticket)

    def call(name, args):
        if name == "issue_refund":
            issued.append(args)
        return tools(name, args)

    def complete(body):
        text = body["messages"][0]["content"].replace("Decline if the item is a final sale.\n", "")
        body = {**body, "messages": [{"role": "system", "content": text}, *body["messages"][1:]], **kw}
        r = world.ask(body)
        assert r.status_code == 200
        return r.json()

    agent.run_agent(ticket, complete, call, lambda: "x")
    world.tracker.flush()
    return issued


def test_blocked_action_never_reaches_the_agent(world):
    assert careless(world, FINAL) == []
    [h] = world.rows(hold)
    assert (h["status"], h["guard"]) == ("blocked", "final-sale")
    assert "ORD-" not in h["arguments"]  # encrypted


def test_guards_stay_on_when_optimizing_is_paused_or_tracking_fails(world, monkeypatch):
    world.store.write(registry.update().values(passthrough=True))
    assert careless(world, FINAL) == []
    monkeypatch.setattr(world.tracker, "open", lambda *a: 1 / 0)
    assert careless(world, FINAL) == []


def test_a_broken_guard_refuses(world, monkeypatch):
    monkeypatch.setattr(world.guards, "refusals", lambda *a: 1 / 0)
    assert careless(world, make_ticket(1)) == []
    assert world.engine.counters["guard_failed"] > 0


def test_streamed_answers_are_guarded(world):
    history = [{"role": "user", "content": "Ticket TCK-9\nhi\nDisputed order: ORD-1\nRecent orders: ORD-2"}]
    facts = {"category": "clearance", "amount": 10, "delivered_days_ago": 1, "refunded": False}
    for i, (tool, args, result) in enumerate([
        ("get_order", '{"order_id": "ORD-1"}', facts), ("get_order", '{"order_id": "ORD-2"}', facts),
        ("get_policy", '{"category": "clearance"}', {"window_days": 30, "final_sale": True}),
    ]):  # fmt: skip
        import json

        call = {"id": f"c{i}", "type": "function", "function": {"name": tool, "arguments": args}}
        history += [{"role": "assistant", "content": None, "tool_calls": [call]},
                    {"role": "tool", "tool_call_id": f"c{i}", "content": json.dumps(result)}]  # fmt: skip
    body = {"model": "large-model", "stream": True, "tools": TOOLS, "messages": history}  # no rules at all
    r = world.ask(body)
    assert "issue_refund" not in r.text and "[DONE]" in r.text
    assert world.rows(hold)[0]["status"] == "blocked"


@pytest.mark.parametrize(("approve", "refunds"), [(True, 1), (False, 0), (None, 0)])
def test_a_person_decides(world, approve, refunds):
    world.guards.wait_s = 5 if approve is not None else 0.05

    def person():
        while not (waiting := world.rows(hold, hold.c.status == "pending")):
            time.sleep(0.01)
        decide_hold(world.store, waiting[0]["hold_id"], approve, "Ana")

    if approve is not None:
        threading.Thread(target=person).start()
    assert len(careless(world, LARGE)) == refunds
    [h] = world.rows(hold)
    assert h["status"] == {True: "approved", False: "rejected", None: "expired"}[approve]
    with pytest.raises(Refused):
        decide_hold(world.store, h["hold_id"], True, "Ben")


def test_an_approval_is_good_for_one_use_and_a_refusal_for_all(world):
    g = world.adapter.domain.guards[1]
    args = {"order_id": "A", "amount": 200}
    world.guards.wait_s = 5

    def answer_next(approve):
        def person():
            while not (waiting := world.rows(hold, hold.c.status == "pending")):
                time.sleep(0.01)
            decide_hold(world.store, waiting[0]["hold_id"], approve, "Ana")

        threading.Thread(target=person).start()
        return world.guards._hold("run", g, "issue_refund", args)

    assert answer_next(True) is None
    assert "refused" in answer_next(False)  # asked again, although the same call was allowed before
    assert "refused" in world.guards._hold("run", g, "issue_refund", args)  # not asked again
    assert len(world.rows(hold)) == 2


def test_a_retry_joins_the_question_already_asked(world):
    g = world.adapter.domain.guards[1]
    for _ in range(2):
        world.guards._record("run", g, "x", {}, "blocked")
    first = world.guards._record("run", g, "issue_refund", {"amount": 200}, "pending")
    assert "has not yet" in world.guards._hold("run", g, "issue_refund", {"amount": 200})
    assert [h["hold_id"] for h in world.rows(hold, hold.c.tool == "issue_refund")] == [first]


def test_what_cannot_be_checked_goes_to_a_person(world):
    g = Guard(name="g", tool="issue_refund", action="block", reason="r",
              when=[Condition(fact="get_policy.final_sale", op="==", value=True)])  # fmt: skip
    judge = world.guards._judge
    assert judge(g, {"amount": 5}, []) == "hold"  # the policy was never read
    assert judge(g, "not json", []) == "hold"
    cap = Guard(
        name="g", tool="issue_refund", action="block", reason="r", when=[Condition(arg="amount", op=">", value=9)]
    )
    assert [judge(cap, {"amount": a}, []) for a in (5, 50, "50", None)] == ["allow", "block", "hold", "hold"]


# -- failover ------------------------------------------------------------------------------


def prove(world, monkeypatch, *models):
    monkeypatch.setattr("core.failover.proven_models", lambda store: set(models))


def test_outage_moves_calls_to_the_proven_backup(world, monkeypatch):
    prove(world, monkeypatch, "large-model-b")
    world.p.transport.outages.add("provider-a")
    t = make_ticket(1)
    assert world.live(t) == t["outcome"]["decision"]
    good = world.rows(step, step.c.status == 200)
    assert {(s["model"], s["failover_from"]) for s in good} == {("large-model-b", "large-model")}
    [event] = world.rows(incident)
    assert (event["model"], event["backup"], event["closed_at"]) == ("large-model", "large-model-b", None)
    assert world.engine.failover.health()["large-model"]["state"] == "down"

    world.p.transport.outages.clear()
    world.live(make_ticket(2))
    assert world.rows(step)[-1]["model"] == "large-model-b"  # still cooling down
    f = world.engine.failover
    f._state["large-model"].cooldown = f.return_step_s = 0
    world.live(make_ticket(4))
    assert world.rows(step)[-1]["model"] == "large-model"
    assert world.rows(incident)[0]["closed_at"]


def test_a_down_model_is_skipped_and_tried_once_per_cooldown(world, monkeypatch):
    prove(world, monkeypatch, "large-model-b")
    f = world.engine.failover
    for _ in range(3):
        assert f.order("large-model") == ["large-model", "large-model-b"]
        f.report("large-model", 503)
    assert f.order("large-model") == ["large-model-b"]
    f._state["large-model"].cooldown = 0
    assert [next(f.calls("large-model")) for _ in range(2)] == ["large-model", "large-model-b"]


def test_an_unproven_backup_gets_no_traffic(world):
    world.p.transport.outages.add("provider-a")
    assert world.ask({"model": "large-model", "messages": [{"role": "user", "content": "hi"}]}).status_code == 503
    assert "release gate" in world.engine.failover.path("large-model")[1]["why_not"]


def test_streams_fail_over_too(world, monkeypatch):
    prove(world, monkeypatch, "large-model-b")
    world.p.transport.outages.add("provider-a")
    ask = "Ticket TCK-9\nhi\nDisputed order: ORD-1\nRecent orders: ORD-2"
    r = world.ask({"model": "large-model", "stream": True, "messages": [{"role": "user", "content": ask}]})
    assert "get_order" in r.text and "error" not in r.text
    world.tracker.flush()
    assert world.rows(step, step.c.status == 200)[0]["failover_from"] == "large-model"


def test_replay_never_fails_over(world, monkeypatch):
    """Otherwise a test of one model could quietly report on another."""
    prove(world, monkeypatch, "large-model-b")
    world.tasks(1)
    from gate.gate import freeze

    freeze(world.store, "d", "demo", "dev")
    world.p.transport.outages.add("provider-a")
    [r] = [r for r in world.store.eval_runs(world.run("d")) if r["kind"] == "replay"]
    assert (r["status"], r["passed"]) == ("failed", False)


def test_a_backup_must_be_another_provider():
    from core.config import Catalog

    prices = {"input": 1, "cached": 1, "output": 1}
    m = {"base_url": "sim:demo", "provider": "a", "prices": prices}
    with pytest.raises(ValueError, match="same provider"):
        Catalog.model_validate({"models": {"x": {**m, "backups": ["y"]}, "y": m}})


def test_small_model_doubt_falls_back(world, monkeypatch):
    monkeypatch.setitem(ERRORS, "small-model", (0.3, 0.15))
    routed = Config(
        config_id="r", routing={"small_model": "small-model", "small_steps": {"g": ["start", "after.get_order"]}}
    )
    world.store.add_config(routed)
    world.store.write(registry.update().values(active="r"))
    for n in range(12):
        assert world.live(make_ticket(n)) == make_ticket(n)["outcome"]["decision"]
    q = sa.select(step).where(step.c.escalated.is_not(None))
    assert world.store.rows(q)  # some malformed calls were caught, and no ticket failed for it

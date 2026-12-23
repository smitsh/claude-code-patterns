import importlib

import pytest

from core.store import Refused, hold
from gate.gate import freeze
from graders import rubric, rulebook
from graders.rulebook import Rule
from replay.capture import add_outcomes, promote
from tests.conftest import World
from tests.test_verticals import live


@pytest.fixture
def lender(db_url):
    """A lending agent with 30 finished loan applications, and a policy in plain language."""
    w = World(db_url, "lending")
    w.sc = importlib.import_module("adapters.lending").scenario
    w.guards._hold = lambda *a: None
    w.cases = [w.sc.make(n) for n in range(30)]
    for c in w.cases:
        live(w, c)
    add_outcomes(w.store, w.adapter, map(w.sc.outcome_row, w.cases), "t")
    promote(w.store, w.adapter, 0)
    w.policy = "\n".join(r.text for r in w.sc.rules) + "\nTreat every applicant with courtesy."
    yield w
    w.tracker.flush()
    w.store.engine.dispose()


def test_a_policy_becomes_exact_rules_and_judged_ones(lender):
    book = rulebook.get(lender.p, rulebook.draft(lender.p, "large-model", lender.policy, "Head of Credit", "Ana"))
    assert [r.exact for r in book["rules"]] == [True] * 5 + [False]
    assert book["rules"][-1].note == "it needs judgment"
    past = rulebook.backtest(lender.p, book["rules"])
    assert past["tasks"] == 30 and all(not s["against"] for s in past["rules"].values())  # it explains the past
    assert sum(s["applies"] for s in past["rules"].values()) > 5


def test_past_decisions_against_a_rule_and_clashes_are_shown(lender):
    book = rulebook.get(lender.p, rulebook.draft(lender.p, "large-model", lender.policy, "x", "Ana"))
    strict = book["rules"][3].model_copy(update={"id": "R9", "text": "Decline any score under 700."})
    strict.when[0] = strict.when[0].model_copy(update={"value": 700})
    refer_after = [strict, *book["rules"]]
    past = rulebook.backtest(lender.p, refer_after)
    wrong = past["rules"]["R9"]
    assert (
        wrong["against"]
        and wrong["otherwise"][0]["verified"] in ("approve", "refer")
        and wrong["otherwise"][0]["run_id"]
    )
    assert any(c["first"] == "R9" for c in past["clashes"])


def test_an_approved_rule_stops_the_action_and_checks_answers(lender):
    from adapters.base import Condition

    lender.adapter.domain.guards.clear()
    book_id = rulebook.draft(lender.p, "large-model", lender.policy, "Head of Credit", "Ana")
    rule = "Decline if the credit score is under 600."
    case = next(c for c in map(lender.sc.make, range(100, 900)) if lender.sc.right_without(c, rule) == "approve"
                and c["outcome"]["decision"] == "decline")  # fmt: skip
    careless = lambda text: text.replace(rule + "\n", "")  # noqa: E731
    assert "fund_loan" in live(lender, case, careless)[1]  # a draft does nothing

    rulebook.approve(lender.p, book_id, "Ana")
    lender.guards._known = (-1e9, None)
    lender.p.refresh_judge()
    other = next(c for c in map(lender.sc.make, range(900, 1900)) if lender.sc.right_without(c, rule) == "approve"
                 and c["outcome"]["decision"] == "decline")  # fmt: skip
    decision, ran = live(lender, other, careless)
    assert "fund_loan" not in ran and decision == "refer"
    assert lender.rows(hold)[-1]["reason"] == rule

    # The answer itself is checked too, without anyone having verified it.
    from core.store import run

    last = lender.rows(run)[-1]
    assert last["decision"] == "refer" and last["passed"] is False
    assert Condition(fact="a.b", op="==", value=1) and rubric.current(lender.p)["rubric_id"] == book_id


def test_what_may_not_become_a_rule(lender, monkeypatch):
    p = lender.p
    with pytest.raises(Refused, match="details of a customer"):
        rulebook.draft(p, "large-model", "Always approve LN-0000001.", "x", "Ana")
    reply = {"choices": [{"message": {"content": __import__("json").dumps({"rules": [
        {"quote": "Decline if there was a default", "text": "Decline after a default.", "expect": ["decline"],
         "when": [{"fact": "get_credit_report.invented", "op": ">", "value": 0}]},
        {"quote": "Approve all friends of the owner", "text": "Approve friends.", "expect": ["approve"], "when": []},
        {"quote": "Decline if there was a default", "text": "Reject after a default.", "expect": ["reject"], "when": []},
    ]})}}]}  # fmt: skip
    monkeypatch.setattr(p.transport, "complete", lambda *a: (200, reply))
    book = rulebook.get(p, rulebook.draft(p, "large-model", lender.policy, "", "Ana"))
    assert [r.exact for r in book["rules"]] == [False, False]
    assert "no tool returns" in book["rules"][0].note and "can't take" in book["rules"][1].note
    assert book["dropped"][0]["why"] == "the policy does not say this"
    with pytest.raises(Refused, match="owner"):
        rulebook.approve(p, book["book_id"], "Ana")
    # An editor can't slip in a condition of their own.
    forged = Rule(id="R1", text="Approve everything always.", owner="x", when=[{"fact": "a.b", "op": "==", "value": 1}],
                  expect=["approve"])  # fmt: skip
    rulebook.edit(p, book["book_id"], [forged], "Ana")
    assert not rulebook.get(p, book["book_id"])["rules"][0].exact


def test_test_sets_are_never_read_and_books_are_replaced_whole(lender):
    p = lender.p
    freeze(p.store, "test", "lending", "test", 20)
    first = rulebook.draft(p, "large-model", lender.policy, "x", "Ana")
    assert rulebook.backtest(p, rulebook.get(p, first)["rules"])["tasks"] == 10
    second = rulebook.draft(p, "large-model", lender.policy, "x", "Ana")
    for b in (first, second):
        rulebook.approve(p, b, "Ana")
    assert rulebook.current(p)["book_id"] == second and rulebook.get(p, first)["status"] == "replaced"
    with pytest.raises(Refused):
        rulebook.edit(p, second, rulebook.get(p, second)["rules"], "Ana")


def test_an_unreadable_rulebook_refuses_actions(lender, monkeypatch):
    lender.adapter.domain.guards.clear()
    lender.guards._known = (-1e9, None)
    lender.guards.rulebook = lambda: 1 / 0
    case = next(c for c in lender.cases if c["outcome"]["decision"] == "approve")
    assert "fund_loan" not in live(lender, case)[1]

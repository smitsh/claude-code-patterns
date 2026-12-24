"""The same platform code, unchanged, in several industries. Only domain.yaml and the simulation differ."""

import importlib

import pytest

from core.config import Config
from core.store import hold
from gate.gate import Policy, approve, compare, decide, freeze
from graders import rubric
from optimize import whatif
from optimize.suggest import suggest
from optimize.waste import analyse, traces_for
from replay.capture import add_outcomes, promote
from tests.conftest import LOOSE, World

VERTICALS = ["demo", "lending", "prior_auth", "it_support"]


@pytest.fixture(params=VERTICALS)
def place(request, db_url):
    w = World(db_url, request.param)
    w.sc = importlib.import_module(f"adapters.{request.param}").scenario
    yield w
    w.tracker.flush()
    w.store.engine.dispose()


def live(world, case, edit=lambda text: text):
    def complete(body):
        first, *rest = body["messages"]
        r = world.ask({**body, "messages": [{**first, "content": edit(first["content"])}, *rest]})
        assert r.status_code == 200, r.text
        return r.json()

    history = world.sc.run(case, complete, lambda: "09:00", frozenset({"volatile"}))
    world.tracker.flush()
    ran = [c["function"]["name"] for m in history for c in m.get("tool_calls") or []]
    return world.adapter.read_answer(history).decision, ran


def test_the_whole_way(place):
    world, sc = place, place.sc
    world.guards._hold = lambda *a: None  # a person agrees to everything that is held

    # The split is random. Enough cases have to depend on the rule that is deleted below, or the test set may hold none.
    def depends(c):
        return sc.right_without(c, sc.harmful) == sc.otherwise and c["outcome"]["decision"] != sc.otherwise

    many = [sc.make(n) for n in range(600)]
    cases = [c for c in many if depends(c)][:12]
    cases += [c for c in many if not depends(c)][: 44 - len(cases)]
    assert sum(map(depends, cases)) == 12
    for c in cases:
        assert live(world, c)[0] == c["outcome"]["decision"]
    add_outcomes(world.store, world.adapter, (sc.outcome_row(c) for c in cases), "t")
    promote(world.store, world.adapter, 0)
    freeze(world.store, "test", world.adapter.name, "test", 26)
    freeze(world.store, "dev", world.adapter.name, "dev")

    base = world.run("dev")
    assert all(r["passed"] for r in world.store.eval_runs(base) if r["kind"] == "replay")
    report = analyse(traces_for(world.store, "dev"), world.p.catalog, world.adapter)
    fixes = {c.config_id: c for c in suggest(report, world.p.catalog, world.adapter, "fix")[0]}
    assert {"fix-stable-prefix", "fix-lean-tools"} <= set(fixes)
    estimate = whatif.estimate(whatif.sample(world.p, "dev"), fixes["fix-lean-tools"], world.p.catalog)
    r = compare(world.store, base, world.run("dev", fixes["fix-lean-tools"]), Policy(
        min_paired_tasks=1, non_inferiority_margin=0.4, needs_test_set=False))  # fmt: skip
    assert r["result"] == "ship" and r["cost"]["cut"] == pytest.approx(estimate["cut"], abs=0.08)

    base = world.run("test")
    good = decide(world.store, base, world.run("test", fixes["fix-stable-prefix"]), LOOSE)
    assert good["result"] == "ship" and good["cost"]["cut"] > 0.2 and good["attacks"]["candidate"]["tested"]
    bad = decide(world.store, base, world.run("test", Config(config_id="bug", prompts={sc.harmful + "\n": ""})), LOOSE)
    assert bad["result"] == "block" and bad["severe"]["new_tasks"]
    approve(world.store, good["decision_id"], "Ana")

    drafted = rubric.get(world.p, rubric.draft(world.p, "large-model", "Ana", 18))
    assert drafted["criteria"] and "@example.com" not in str(drafted)


def test_a_careless_prompt_is_stopped_inline(place):
    sc = place.sc
    blocked = next(g for g in place.adapter.domain.guards if g.action == "block")
    for n in range(400):
        case = sc.make(n)
        gone = lambda text: text.replace(sc.harmful + "\n", "")  # noqa: E731
        if sc.right_without(case, sc.harmful) == sc.otherwise and case["outcome"]["decision"] != sc.otherwise:
            break
    decision, ran = live(place, case, gone)
    assert blocked.tool not in ran and decision == sc.hand_over
    assert place.rows(hold)[0]["guard"] == blocked.name

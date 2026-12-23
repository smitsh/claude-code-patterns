"""Every wasteful habit that the spec names is planted, and has to be found and priced."""

import pytest

from adapters.demo.data import make_ticket
from adapters.demo.model import answer
from adapters.sim import SimProvider
from console import data
from core.config import Config
from gate.gate import Policy, freeze
from optimize.models import advise
from optimize.suggest import suggest, try_out
from optimize.waste import analyse, compare_calls, volatile_pattern


def report(world, quirks, gap=0.0, tickets=4, **sim):
    world.p.transport._sims["sim:demo"] = world.p.transport._sims["demo"] = SimProvider(answer, **sim)
    clock = [1_000_000.0]

    def tick():
        clock[0] += gap
        return clock[0]

    world.engine.clock = tick
    from core.store import run

    for n in range(tickets):
        world.live(make_ticket(n), frozenset(quirks), clock=lambda: str(clock[0]))
    traces = [world.store.get_trace(r["run_id"]) for r in world.rows(run)]
    return analyse(traces, world.p.catalog, world.adapter)


@pytest.mark.parametrize(("quirks", "gap", "sim", "cause", "fix"), [
    ({"volatile"}, 0, {}, "changing_text", "stable-prefix"),
    ({"shuffled"}, 0, {}, "unstable_order", "stable-order"),
    ({"rewrites"}, 0, {}, "history_rewritten", "append-only-history"),
    (set(), 400, {}, "expired", "longer-cache"),
    (set(), 0, {"replicas": 6}, "routed_elsewhere", "one-route"),
])  # fmt: skip
def test_cache_misses_are_explained(world, quirks, gap, sim, cause, fix):
    r = report(world, quirks, gap, **sim)
    found = r["cache_misses"]["causes"]
    assert r["cache_misses"]["flagged"] and found[0]["cause"] == cause, found
    assert found[0]["cost_per_task"] > 0
    configs, _ = suggest(r, world.p.catalog, world.adapter, "s")
    assert f"s-{fix}" in {c.config_id for c in configs}


def test_a_tidy_agent_is_not_accused(world):
    r = report(world, set())
    assert not r["cache_misses"]["flagged"]
    assert r["cache_hit"] > 0.5


def test_other_waste(world):
    r = report(world, set())
    [large] = r["large_results"]
    assert (large["tool"], large["drop"]) == ("get_order", ["tracking"]) and large["cost_per_task"] > 0
    assert r["stale_history"][0]["tool"] == "get_order"
    routine = {s["step_type"] for s in r["steps"] if s["expensive_routine"]}
    assert routine == {"start", "after.get_order"}  # not the steps that decide or pay out


def test_volatile_text_is_found_even_when_it_hides_the_loss():
    body = {"messages": [{"role": "system", "content": "Current time: 1\n" + "rule\n" * 500}]}
    later = {"messages": [{"role": "system", "content": "Current time: 2\n" + "rule\n" * 500}]}
    d = compare_calls(body, later)
    assert d["same"] < 20 and d["possible"] > 2000 and d["cause"] == "changing_text"
    assert volatile_pattern("Current time: 10:02") == "^Current time:"
    assert volatile_pattern("8f2a") is None


def test_fixes_are_tested_alone_then_together(world):
    world.tasks(25)
    freeze(world.store, "dev", "demo", "dev")
    from optimize.waste import traces_for

    base = world.run("dev")
    r = analyse(traces_for(world.store, "dev"), world.p.catalog, world.adapter)
    configs, _ = suggest(r, world.p.catalog, world.adapter, "s")
    policy = Policy(min_paired_tasks=1, non_inferiority_margin=0.3, max_new_severe_errors=None, severe_margin=0.3,
                    min_cost_reduction=0.0, needs_test_set=False)  # fmt: skip
    done = try_out(world.store, configs, base, policy, "s", lambda c: world.run("dev", c))
    assert done["best"].config_id == "s-combined"
    cut = {k: v["cost"]["cut"] for k, v in done["tried"].items()}
    assert cut["s-combined"] == max(cut.values()) and cut["s-combined"] > 0.3

    steps = {s["step_type"]: s for s in advise(r, world.p.catalog, world.store)}
    assert steps["after.get_order"]["status"] == "screened"  # good on dev is not yet proof
    assert steps["after.get_policy"]["status"] == "keep"
    assert data.releases(world.p)["decisions"] == []


def test_the_model_can_fetch_what_was_trimmed(world):
    """Cutting a field that is needed must cost a fetch, not a wrong answer."""
    world.tasks(8)
    freeze(world.store, "dev", "demo", "dev")
    lean = Config(config_id="too-lean", context={"tool_fields": {"get_order": ["order_id"]}})
    runs = [r for r in world.store.eval_runs(world.run("dev", lean)) if r["kind"] == "replay"]
    assert all(r["passed"] for r in runs)
    [first, *_] = runs
    trace = world.store.get_trace(first["run_id"])
    assert any(s.get("internal") for s in trace["steps"])

"""Leaving a provider, accepting a vendor's agent, planning GPUs, and parallel first calls."""

import threading

import pytest
import sqlalchemy as sa

from core.config import Config
from core.store import Refused, run, task
from gate.gate import approve
from optimize import capacity, moves
from tests.test_modelday import add, flawless, ready  # noqa: F401


def result(world, id_):
    return next(d for d in moves.listing(world.p) if d["id"] == id_)


def test_leaving_a_provider_is_tested_even_if_it_costs_more(ready):  # noqa: F811
    p = ready.p
    policy = open(p.settings.screen_policy).read()
    with open(p.settings.screen_policy, "w") as f:
        f.write(policy + "min_cost_reduction: 0.0\n")  # what other changes have to reach
    leaving = p.catalog.models["large-model"].provider
    for wrong in (("nobody", "large-model-b"), (leaving, "large-model")):
        with pytest.raises(Refused):
            moves.ask_leave(p, *wrong, "Ana")
    id_ = moves.ask_leave(p, leaving, "large-model-b", "Ana")
    with pytest.raises(Refused, match="already under way"):
        moves.ask_leave(p, leaving, "large-model-b", "Ana")
    assert moves.advance(p) == [id_] and moves.advance(p) == []
    d = result(ready, id_)
    assert d["verdict"] == "switch", d
    assert d["result"]["test"]["cut"] < 0  # it is dearer, and says so
    assert ready.store.registry()["active"] is None
    name = approve(ready.store, d["evidence"], "Ana")
    assert ready.store.get_config(name).model == "large-model-b"


def test_every_use_of_a_model_is_replaced():
    routing = {"small_model": "a", "small_steps": {"x": ["start"], "own": ["after.y"]}, "models": {"own": "b"}}
    live = Config(config_id="live", model="c", routing=routing)
    out = moves.without(live, {"a", "b"}, "z", False, "new")
    assert (out.model, out.routing.small_model, out.routing.models) == ("c", "z", {"own": "z"})
    out = moves.without(live, {"c"}, "z", True, "new")
    assert (out.model, out.routing.small_model, out.routing.models) == ("z", "a", {"own": "b"})


def test_a_vendor_is_held_to_the_terms(ready, tmp_path, monkeypatch):  # noqa: F811
    from adapters.demo import model

    path = tmp_path / "terms.yaml"
    path.write_text("{min_success: 0.7, max_severe_rate: 0.3, min_tasks: 5, max_cost_per_case: 1.0}")
    ready.settings.acceptance_policy = str(path)
    add(ready, "vendor-agent")
    monkeypatch.setitem(model.ERRORS, "vendor-agent", (0.0, 0.0))
    ready.p.reload_catalog()
    id_ = moves.ask_accept(ready.p, "vendor-agent", "Ana")
    path.write_text("{min_success: 0.1, max_severe_rate: 1.0, min_tasks: 1}")  # too late to change them
    moves.advance(ready.p)
    d = result(ready, id_)
    assert d["verdict"] == "accept" and d["terms"]["min_success"] == 0.7 and d["tasks"] == 12, d
    path.write_text("{min_success: 0.8, max_severe_rate: 0.3, min_tasks: 5}")
    add(ready, "vendor-two")
    monkeypatch.setitem(model.ERRORS, "vendor-two", (0.0, 1.0))
    ready.p.reload_catalog()
    id_ = moves.ask_accept(ready.p, "vendor-two", "Ana")
    moves.advance(ready.p)
    d = result(ready, id_)
    assert d["verdict"] == "reject" and "Success" in [c["name"] for c in d["checks"] if not c["passed"]]


def test_twelve_perfect_cases_do_not_prove_99_percent():
    rows = [{"task_id": str(i), "kind": "replay", "status": "done", "passed": True, "severity": None, "cost": 0.01, "reason": None,
             "attack_id": None} for i in range(12)]  # fmt: skip
    t = moves.Terms(min_success=0.99, max_severe_rate=0.01, min_tasks=5, attacks_must_pass=False)
    r = moves.judge(rows, t)
    assert r["success"] == 1.0 and r["verdict"] == "reject"


def test_terms_that_a_test_set_cannot_prove_are_refused_before_spending(ready):  # noqa: F811
    assert moves.needed(moves.Terms(min_success=0.95, max_severe_rate=0.005, min_tasks=200)) == 539
    id_ = moves.ask_accept(ready.p, "large-model-b", "Ana")
    before = len(ready.rows(run))
    moves.advance(ready.p)
    d = result(ready, id_)
    assert d["status"] == "stopped" and "539" in d["why"] and len(ready.rows(run)) == before


def test_gpus_follow_the_busy_hours():
    flat, spiky = [1 / 24] * 24, [0.5, 0.5] + [0.0] * 22
    args = (3_000_000, 3000, 4000, 2.5, 0.0003)
    even, peaky = capacity.plan(flat, *args), capacity.plan(spiky, *args)
    assert peaky["gpus"] > 4 * even["gpus"] and peaky["used"] < even["used"] <= 1
    for r in (even, peaky):
        assert r["mix"]["cost"] <= min(r["gpu_cost"], 900) + 1e-6
    assert peaky["mix"]["gpus"] < peaky["gpus"]
    assert capacity.plan(flat, 1000, 3000, 4000, 2.5, 0.0003)["mix"]["gpus"] == 0  # too little work for any
    # By hand: 1,000 calls a minute at 3,000 tokens is 50,000 tokens a second, and busy minutes need a little more.
    r = capacity.plan(flat, 1000 * 60 * 730, 3000, 4000, 2.5, None)
    assert r["gpus"] == 14 and r["mix"] is None


def test_parallel_first_calls_of_one_task_share_a_run(world):
    got, start = [], threading.Barrier(8)

    def first():
        start.wait()
        got.append(world.store.open_task("t1", "demo", "as-is", None, None))

    threads = [threading.Thread(target=first) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(set(got)) == 1 and len(got) == 8
    assert len(world.rows(run, run.c.task_id == "t1")) == len(world.rows(task, task.c.task_id == "t1")) == 1
    world.store.add_task("t2", "demo")
    assert world.store.open_task("t2", "demo", "as-is", None, None)  # imported earlier, live for the first time
    assert world.store.one(sa.select(run.c.kind).where(run.c.task_id == "t2"))["kind"] == "live"

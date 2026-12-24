import random
from datetime import timedelta

import pytest
import sqlalchemy as sa

from core.config import Config
from core.store import Refused, now, registry, rollout, run, task
from gate import rollout as ro
from gate.gate import approve, decide, freeze, rollback
from gateway.tracker import PLAIN
from tests.conftest import LOOSE

FAST = ro.RolloutPolicy(stages=[0.1, 0.5], min_verified=20, min_hours=0, margin=0.1)
NEW = Config(config_id="new", model="large-model-b")


@pytest.fixture
def passed(world):
    """A change that passed the gate, and is waiting for a person."""
    world.tasks(8)
    freeze(world.store, "test", "demo", "test")
    policy = LOOSE.model_copy(update={"min_cost_reduction": None, "attacks_must_pass": False})
    d = decide(world.store, world.run("test"), world.run("test", NEW), policy)
    assert d["result"] == "ship", d["checks"]
    return d["decision_id"]


def traffic(world, n, good=1.0, severe=0.0, cost=0.01, seed=0):
    """New tasks as the tracker would split them. The arguments describe the new side; the old one is flawless."""
    rng, rows = random.Random(seed), []
    for i in range(n):
        tid = f"t{seed}-{i}"
        side = ro.pick(world.store, tid, world.store.registry()["active"])
        new = side == "new"
        ok = not new or rng.random() < good
        rows.append({"run_id": tid, "task_id": tid, "config_id": side, "kind": "live", "attempt": 0, "status": "open",
                     "state": {}, "started_at": now(), "updated_at": now(), "passed": ok,
                     "severity": "x" if new and rng.random() < severe else None,
                     "cost": (cost if new else 0.02) * rng.uniform(0.8, 1.2)})  # fmt: skip
    for r in rows:
        world.store.add_task(r["task_id"], "demo")
    with world.store.engine.begin() as c:
        have = set(run.c.keys())
        c.execute(run.insert(), [{k: v for k, v in r.items() if k in have} for r in rows])
    return rows


def row(world):
    return world.rows(rollout)[-1]


def test_it_grows_in_stages_and_then_goes_live(world, passed):
    ro.start(world.store, passed, "Ana", FAST)
    assert world.store.registry()["active"] is None and ro.tick(world.store, FAST) is None
    rows = traffic(world, 400, seed=1)
    assert 20 < sum(r["config_id"] == "new" for r in rows) < 65  # a tenth, at random
    assert "50%" in ro.tick(world.store, FAST)
    assert ro.tick(world.store, FAST) is None  # the new stage needs evidence of its own
    traffic(world, 200, seed=2)
    assert "all new tasks" in ro.tick(world.store, FAST)
    assert world.store.registry()["active"] == "new" and world.store.registry()["previous"] is None
    assert [e["share"] for e in row(world)["record"]] == [0.1, 0.5, 1.0]
    assert rollback(world.store) is None and world.store.registry()["active"] is None


@pytest.mark.parametrize("harm, why", [({"good": 0.6}, "success is lower"), ({"severe": 0.3}, "severe"),
                                       ({"cost": 0.03}, "costs more")])  # fmt: skip
def test_harm_sends_everyone_back_without_a_person(world, passed, harm, why):
    ro.start(world.store, passed, "Ana", FAST)
    traffic(world, 500, **harm)
    assert why in ro.tick(world.store, FAST)
    assert row(world)["status"] == "reverted" and world.store.registry()["active"] is None
    assert {r["config_id"] for r in traffic(world, 50, seed=9)} == {"as-is"}
    assert ro.start(world.store, passed, "Ana", FAST)["share"] == 0.1  # only if a person approves it again


def test_no_harm_is_not_proof_the_last_step_needs_enough_tasks(world, passed):
    strict = FAST.model_copy(update={"stages": [0.5], "margin": 0.01})
    ro.start(world.store, passed, "Ana", strict)
    traffic(world, 100)
    assert ro.tick(world.store, strict) is None
    n = ro.numbers(world.store, ro.current(world.store), strict)
    assert "proof" in n["missing"][0] and not n["alarms"]


def test_time_counts_too_and_false_alarms_are_rare(world, passed):
    slow = FAST.model_copy(update={"min_hours": 24})
    ro.start(world.store, passed, "Ana", slow)
    traffic(world, 400, good=0.99, cost=0.02)
    assert ro.tick(world.store, slow) is None and row(world)["status"] == "running"
    world.store.write(rollout.update().values(stage_at=now() - timedelta(hours=25)))
    assert "50%" in ro.tick(world.store, slow)


def test_one_at_a_time_and_a_person_can_stop_it(world, passed):
    ro.start(world.store, passed, "Ana", FAST)
    with pytest.raises(Refused):
        approve(world.store, passed, "Ben")
    rollback(world.store)
    assert row(world)["status"] == "stopped"
    with pytest.raises(Refused):
        ro.stop(world.store, "x")


def test_tasks_under_way_keep_their_side(world, passed):
    from adapters.demo.data import make_ticket

    always = FAST.model_copy(update={"stages": [1.0]})
    ro.start(world.store, passed, "Ana", always)
    t = make_ticket(1)
    seen = []

    def clock():
        if len(seen) == 3:
            ro.stop(world.store, "test", "Ana")
        seen.append(1)
        return "09:00"

    world.live(t, frozenset({"volatile"}), clock=clock)
    q = sa.select(run.c.config_id).join(task, task.c.task_id == run.c.task_id).where(task.c.external_id == t["ticket_id"],
                                                                                    run.c.kind == "live")  # fmt: skip
    assert [r["config_id"] for r in world.store.rows(q)] == ["new"] and len(seen) > 3
    world.store.write(registry.update().values(active=None))
    assert PLAIN.config_id == ro.pick(world.store, "x", None)


def test_the_console_tells_one_story_about_the_change(world, passed):
    """Ready, then rolling out, then live, then replaced: always the same entry."""
    from console.flow import changes

    def stage():
        [x] = changes(world.p)["changes"]
        assert x["id"] == passed and x["against"] == "as-is" and x["title"]
        return x["stage"]

    assert stage() == "ready"
    ro.start(world.store, passed, "Ana", FAST)
    assert stage() == "rollout"
    traffic(world, 400, seed=1)
    ro.tick(world.store, FAST)
    traffic(world, 200, seed=2)
    ro.tick(world.store, FAST)
    assert stage() == "live"
    rollback(world.store)
    assert stage() == "replaced"

"""The neocloud loop, against a simulated cloud on a real port that really learns from the uploaded file."""

import json
import threading
import time
from collections import Counter

import pytest
import yaml

from adapters.demo.data import make_ticket
from adapters.neocloud_sim import create_cloud
from console import business
from core.store import Refused, incident, run, specialist, step, task
from gate import rollout
from gate.gate import approve, freeze
from optimize import capacity, modelday
from optimize import specialist as own
from replay.capture import add_outcomes, promote

LOOKUPS = ["start", "after.get_order"]


@pytest.fixture
def ready(world, tmp_path, serve, monkeypatch):
    s = world.settings
    loose = {"min_paired_tasks": 1, "non_inferiority_margin": 0.4, "max_new_severe_errors": 0}
    for name, extra in (("screen", {"needs_test_set": False}), ("release", {})):
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump(loose | extra))
    s.screen_policy, s.release_policy = str(tmp_path / "screen.yaml"), str(tmp_path / "release.yaml")
    s.model_day_budget = 100.0
    world.tasks(16, frozenset())
    freeze(world.store, "test", "demo", "test", 8)
    freeze(world.store, "dev", "demo", "dev")
    world.run("dev")
    tickets = [make_ticket(n) for n in range(100, 130)]
    for t in tickets:
        world.live(t)
    rows = [{"external_id": t["ticket_id"], "label": t["outcome"], "verified_by": "x"} for t in tickets]
    add_outcomes(world.store, world.adapter, rows, "t")
    promote(world.store, world.adapter, 0)
    world.tickets = tickets
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    world.cloud = create_cloud(tmp_path / "cloud", "cloud-secret")
    entry = {"base_url": serve(world.cloud) + "/v1", "api_key_env": "CLOUD_KEY", "approved_for_customer_data": True, "base_models": {
        "open-8b": {"train_usd_per_million": 0.5, "usd_per_hour": 2.5,
                    "prices": {"input": 0.1, "cached": 0.1, "output": 0.1}}}}  # fmt: skip
    s.neoclouds = str(tmp_path / "clouds.yaml")
    world.clouds = lambda **change: open(s.neoclouds, "w").write(yaml.safe_dump({"clouds": {"cloud": entry | change}}))
    world.clouds()
    business.save(world.p, business.Inputs(cases_per_month=100_000), "Ana")
    return world


def finish(world, tries=100):
    for _ in range(tries):
        own.advance(world.p)
        row = world.rows(specialist)[-1]
        if row["status"] in ("done", "stopped"):
            return row
        time.sleep(0.05)
    raise AssertionError(row)


def test_steps_are_measured(ready):
    found = {s["step"]: s for s in own.steps(ready.p)}
    assert found["start"]["alike"] == 1 and found["start"]["usual"] == "calls get_order"
    assert (
        found["start"]["examples"] == len(ready.rows(run, run.c.kind == "live", run.c.passed.is_(True))) >= 25
        and found["start"]["calls_per_day"] == 30
    )
    assert sum(s["share"] for s in found.values()) == pytest.approx(1)
    [offer] = own.offers(ready.p, LOOKUPS)
    assert offer["per_token"] < offer["now"] and offer["dedicated"] == 2.5 * capacity.HOURS
    even = offer["break_even_calls_per_day"]
    assert even / offer["calls_per_day"] * offer["per_token"] == pytest.approx(2.5 * capacity.HOURS)


def test_examples_are_verified_redacted_and_never_from_the_exam(ready):
    good = {r["task_id"] for r in ready.rows(run, run.c.kind == "live", run.c.passed.is_(True))}
    wrong = good.pop()
    ready.store.write(run.update().where(run.c.task_id == wrong).values(passed=False))
    rows, used = own.examples(ready.p, LOOKUPS)
    assert set(used) == good
    exam = {t for d in ("dev", "test") for t in ready.store.dataset_tasks(d)}
    assert not exam & set(used)
    train, check = own.as_files(ready.p, rows)
    text = (train + check).decode()
    names = [t["calls"][0]["result"]["customer_name"] for t in ready.tickets]
    assert not any(n in text for n in names) and "[NAME-" in text
    assert train and check and len(text.splitlines()) == len(rows)
    assert all(json.loads(x)["messages"][-1]["role"] == "assistant" for x in text.splitlines())


def test_the_whole_loop(ready):
    p = ready.p
    own.create(p, "order-lookup", LOOKUPS, "cloud", "open-8b", "Ana", True)
    assert len(ready.cloud.state.files) == 2
    row = finish(ready)
    r = row["record"]
    assert (row["status"], r["verdict"]) == ("done", "switch"), r
    assert not ready.cloud.state.files and r["files"] == []  # the examples are gone from the cloud
    assert ready.store.registry()["active"] is None and modelday.news(p) == []
    assert approve(ready.store, r["evidence"], "Ana") == "as-is+order-lookup"
    p.reload_catalog()
    t = make_ticket(300)
    assert ready.live(t) == t["outcome"]["decision"]
    [mine] = ready.rows(task, task.c.external_id == t["ticket_id"])
    [last] = ready.rows(run, run.c.task_id == mine["task_id"], run.c.kind == "live")
    used = Counter((s["model"], s["step_type"]) for s in ready.rows(step, step.c.run_id == last["run_id"]))
    assert used["order-lookup", "start"] == 1 and {m for m, s in used if s not in LOOKUPS} == {"large-model"}
    ready.cloud.state.down = True  # the cloud goes down, and the model that did the step before takes over
    t = make_ticket(301)
    assert ready.live(t) == t["outcome"]["decision"]
    assert ready.rows(incident, incident.c.model == "order-lookup")
    [x] = own.listing(p)
    assert x["approved_by"] == "Ana" and x["monthly_saving"] > 0


def test_a_step_that_needs_judgment_does_not_pass(ready, tmp_path):
    tight = {"min_paired_tasks": 1, "non_inferiority_margin": 0.02, "max_new_severe_errors": 0, "needs_test_set": False}
    (tmp_path / "screen.yaml").write_text(yaml.safe_dump(tight))
    ready.p.settings.model_day_budget = 100
    own.create(
        ready.p,
        "decider",
        ["after.get_policy", "after.get_order", "start", "after.issue_refund"],
        "cloud",
        "open-8b",
        "Ana",
        True,
    )
    row = finish(ready)
    assert row["record"]["verdict"] == "keep" and ready.store.registry()["active"] is None


def test_nothing_leaves_without_agreement_clearance_and_rights(ready):
    p = ready.p

    def make(name="x", agreed=True, cloud="cloud"):
        return own.create(p, name, LOOKUPS, cloud, "open-8b", "Ana", agreed)

    with pytest.raises(Refused, match="agrees"):
        make(agreed=False)
    with pytest.raises(Refused, match="not in the list"):
        make(cloud="other")
    with pytest.raises(Refused, match="new name"):
        make("large-model")
    m = p.catalog.models
    m["large-model"] = m["large-model"].model_copy(update={"outputs_may_train": False})
    with pytest.raises(Refused, match="written by large-model"):
        make()
    ready.clouds(approved_for_customer_data=False)
    with pytest.raises(Refused, match="cleared"):
        make()
    assert not ready.cloud.state.files and not ready.rows(specialist)


def test_a_cloud_without_that_api_and_a_gpu_by_the_hour(ready):
    ready.clouds(api="manual", base_models={"open-8b": {"train_usd_per_million": 0, "usd_per_hour": 2.5}})
    business.save(ready.p, business.Inputs(cases_per_month=900), "Ana")
    with pytest.raises(Refused, match="never earn that back"):
        own.create(ready.p, "by-hand", LOOKUPS, "cloud", "open-8b", "Ana", True)
    id_ = own.create(ready.p, "by-hand", LOOKUPS, "cloud", "open-8b", "Ana", True, anyway=True)
    assert not ready.cloud.state.files and own.advance(ready.p) == []
    own.register(ready.p, id_, "whatever-it-is-called")
    price = ready.p.catalog.models["by-hand"].prices
    mine = [s for s in own.steps(ready.p) if s["step"] in LOOKUPS]
    a_day = sum(s["calls_per_day"] * (s["input"] + s["output"]) for s in mine) / 1e6 * price.input
    assert a_day == pytest.approx(60)  # 24 hours at $2.50, whatever the volume
    assert finish(ready)["record"]["verdict"] == "keep"  # far too dear for thirty tasks a day


def test_only_one_worker_tests_a_model(ready, monkeypatch):
    own.create(ready.p, "once", LOOKUPS, "cloud", "open-8b", "Ana", True)
    while ready.rows(specialist)[0]["status"] == "training":
        own.advance(ready.p)
    ran = []
    monkeypatch.setattr(own, "prove", lambda p, row, n: ran.append(row["name"]) or time.sleep(0.2))
    both = [threading.Thread(target=own.advance, args=(ready.p,)) for _ in range(2)]
    [t.start() for t in both]
    [t.join() for t in both]
    assert ran == ["once"]


def test_a_gradual_move(ready):
    own.create(ready.p, "gradual", LOOKUPS, "cloud", "open-8b", "Ana", True)
    r = finish(ready)["record"]
    rollout.start(ready.store, r["evidence"], "Ana", rollout.RolloutPolicy())
    assert rollout.current(ready.store)["share"] == 0.05

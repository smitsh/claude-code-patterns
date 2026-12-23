"""Routine fixes that nobody asked for, up to the point where a person decides."""

from datetime import timedelta

import pytest
import yaml

from console import business
from core.store import decision, registry, run, setting, step
from gate.gate import approve, freeze
from optimize import autofix, ops


@pytest.fixture
def ready(world, tmp_path):
    s = world.settings
    loose = {"min_paired_tasks": 1, "non_inferiority_margin": 0.4, "max_new_severe_errors": 0}
    for name, extra in (("screen", {"needs_test_set": False}), ("release", {})):
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump(loose | extra))
    s.screen_policy, s.release_policy = str(tmp_path / "screen.yaml"), str(tmp_path / "release.yaml")
    s.model_day_budget = 100.0
    world.tasks(16)
    freeze(world.store, "test", "demo", "test", 8)
    freeze(world.store, "dev", "demo", "dev")
    world.run("dev")
    business.save(world.p, business.Inputs(cases_per_month=100_000), "Ana")
    return world


def yesterday(world):
    row = world.rows(setting, setting.c.key == "autofix:demo")[0]
    at = (ops.now() - timedelta(hours=30)).isoformat()
    world.store.write(setting.update().where(setting.c.key == "autofix:demo").values(value=row["value"] | {"at": at}))


def test_a_fix_is_found_proven_and_left_to_a_person(ready):
    r = autofix.look(ready.p)
    assert r["result"] == "ship" and r["cut"] > 0.2, r
    assert ready.store.registry()["active"] is None
    [item] = [x for x in ops.today(ready.p) if x["title"] == "A tested fix waits for approval"]
    assert item["screen"] == "releases"
    assert autofix.look(ready.p) is None  # once a day
    yesterday(ready)
    assert autofix.look(ready.p) is None  # and not again while the answer waits
    approve(ready.store, r["decision"], "Ana")
    assert not [x for x in ops.today(ready.p) if x["title"] == "A tested fix waits for approval"]
    assert autofix.reason(ready.p) is None


def test_it_stays_within_the_limits(ready):
    ready.p.settings.model_day_budget = 0
    assert autofix.look(ready.p) is None
    ready.p.settings.model_day_budget = 0.01
    before = len(ready.rows(run))
    assert "the limit is" in autofix.look(ready.p)["why"]
    yesterday(ready)
    ready.p.settings.model_day_budget = 100
    business.save(ready.p, business.Inputs(cases_per_month=1), "Ana")
    assert "earn that back" in autofix.look(ready.p)["why"]
    assert len(ready.rows(run)) == before and not ready.rows(decision)


def test_a_changed_prompt_starts_it_again_on_new_work(ready, monkeypatch):
    monkeypatch.setattr(autofix, "MIN_NEW_DEV", 4)
    monkeypatch.setattr(autofix, "MIN_NEW_TEST", 8)
    from tests.test_operations import history

    history(ready, 20, 0, config="old-fix", prompt="new")
    ready.store.write(registry.update().values(active="old-fix"))
    assert autofix.reason(ready.p) is None
    ready.store.write(step.update().where(step.c.prompt_hash == "new").values(mode="prompt_drift"))
    assert autofix.reason(ready.p)[0] == "prompt:new"
    r = autofix.look(ready.p)
    assert "tasks with the new prompt" in r["why"]  # too early: the old tasks prove nothing about it
    yesterday(ready)
    ready.store.write(
        run.update().where(run.c.config_id == "old-fix").values(started_at=ops.now() - timedelta(hours=1))
    )
    rows = []
    from adapters.demo.data import make_ticket
    from replay.capture import import_tasks

    for i in range(200, 230):
        t = make_ticket(i)
        rows.append({"calls": ready.record(t, frozenset({"volatile"})), "outcome": t["outcome"], "verified_by": "x"})
    import_tasks(ready.store, ready.adapter, rows, "test")
    r = autofix.look(ready.p)
    assert r.get("result") == "ship", r
    assert set(ready.store.dataset_tasks("demo-test-new")).isdisjoint(ready.store.dataset_tasks("test"))

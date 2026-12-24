import pytest
import yaml

from core.config import Config, Prices
from core.store import Refused, decision, model_day, registry
from gate.gate import approve, freeze
from optimize import modelday


@pytest.fixture
def ready(world, tmp_path):
    """The simulated deployment with a dev set, a test set and loose policies, and nothing new in the catalog."""
    s = world.settings
    catalog = tmp_path / "catalog.yaml"
    catalog.write_text(open(s.catalog).read())
    loose = {"min_paired_tasks": 1, "non_inferiority_margin": 0.4, "max_new_severe_errors": 0}
    for name, extra in (("screen", {"needs_test_set": False}), ("release", {})):
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump(loose | extra))
    s.catalog, s.model_day_budget = str(catalog), 100.0
    s.screen_policy, s.release_policy = str(tmp_path / "screen.yaml"), str(tmp_path / "release.yaml")
    world.tasks(24)
    freeze(world.store, "test", "demo", "test", 12)
    freeze(world.store, "dev", "demo", "dev")
    world.run("dev")
    assert modelday.check(world.p) == []  # the first look only takes stock
    return world


def add(world, name="next-model", **change):
    rules = yaml.safe_load(open(world.settings.catalog).read())
    rules["models"][name] = {"base_url": "sim:demo", "provider": "provider-d", "approved_for_customer_data": True,
                             "prices": {"input": 1.0, "cached": 0.1, "output": 5.0}, **change}  # fmt: skip
    with open(world.settings.catalog, "w") as f:
        yaml.safe_dump(rules, f)


def verdict(world, day_id):
    return world.rows(model_day, model_day.c.day_id == day_id)[0]


@pytest.fixture(autouse=True)
def flawless(monkeypatch):
    from adapters.demo import model

    monkeypatch.setitem(model.ERRORS, "next-model", (0.0, 0.0))
    monkeypatch.setattr(model, "LAST_DAY_SLIP", set())


def test_a_good_new_model_is_found_tested_and_waits_for_a_person(ready):
    add(ready)
    [day] = modelday.check(ready.p)
    row = verdict(ready, day)
    r = row["record"]
    assert (row["status"], r["verdict"]) == ("done", "switch"), r
    assert ready.store.registry()["active"] is None
    [d] = ready.rows(decision, decision.c.decision_id == r["evidence"])
    assert d["record"]["versions"]["dataset"]["kind"] == "test"
    assert approve(ready.store, r["evidence"], "Ana") == "as-is+next-model"
    assert modelday.check(ready.p) == []


def test_a_bad_one_is_shown_case_by_case(ready, monkeypatch):
    from adapters.demo import model

    monkeypatch.setitem(model.ERRORS, "next-model", (0.0, 1.0))
    add(ready)
    [day] = modelday.check(ready.p)
    r = verdict(ready, day)["record"]
    assert r["verdict"] == "keep" and "test set was not used" in r["why"]
    cases = modelday.cases(ready.p, day)
    assert cases and all(c["kind"] == "worse" for c in cases)
    assert set(cases[0]["live"]["decisions"]) == {cases[0]["verified"]}
    assert all(c["new"]["answer"]["decision"] != c["verified"] for c in cases)


def test_no_money_is_spent_without_need(ready):
    ready.settings.model_day_budget = 0.0001
    add(ready)
    [day] = modelday.check(ready.p)
    assert verdict(ready, day)["status"] == "stopped" and "limit" in verdict(ready, day)["record"]["why"]
    ready.settings.model_day_budget = 100.0
    add(ready, "dear-model", prices={"input": 30.0, "cached": 3.0, "output": 90.0})
    [day] = modelday.check(ready.p)
    assert "cost more" in verdict(ready, day)["record"]["why"]
    add(ready, "not-cleared", approved_for_customer_data=False)
    assert modelday.check(ready.p) == []
    with pytest.raises(ValueError):
        modelday.start(ready.p, "not-cleared")


def test_lookup_steps_are_tried_on_their_own(ready):
    live = Config(config_id="live", routing={"small_model": "small-model", "small_steps": {"g": ["start"]}})
    ready.store.add_config(live)
    ready.store.write(registry.update().values(active="live"))
    options = modelday._options(ready.p, live, "x", [{"steps": [{"step_type": "start"}, {"step_type": "after.x"}]}])
    assert [(o["steps"], o["config"].model, o["config"].routing.small_model) for o in options] == [
        (["after.x"], "x", "small-model"), (["start"], None, "x")]  # fmt: skip


def test_a_price_change_is_news_and_old_bills_are_not_reused(ready):
    base = modelday._baseline(ready.p, "dev", modelday._live_config(ready.p), 1)
    assert modelday._baseline(ready.p, "dev", modelday._live_config(ready.p), 1) == base
    m = ready.p.catalog.models["large-model"]
    ready.p.catalog.models["large-model"] = m.model_copy(update={"prices": Prices(input=9, cached=1, output=9)})
    assert modelday.news(ready.p) == [("large-model", "price")]
    assert modelday._baseline(ready.p, "dev", modelday._live_config(ready.p), 1) != base


def test_a_broken_catalog_changes_nothing(ready):
    with open(ready.settings.catalog, "w") as f:
        f.write("models: {")
    before = set(ready.p.catalog.models)
    assert modelday.check(ready.p) == [] and set(ready.p.catalog.models) == before
    ready.p.store.write(registry.update().values(active=None))
    with pytest.raises(Refused):
        modelday._test_set(type("P", (), {"adapter": type("A", (), {"name": "other"}), "store": ready.store}))


def test_two_workers_notice_a_new_model_once(ready):
    import threading

    add(ready)
    ready.p.reload_catalog()
    found, together = [], threading.Barrier(4)

    def look():
        together.wait()
        found.extend(modelday.news(ready.p))

    threads = [threading.Thread(target=look) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert found == [("next-model", "new")]

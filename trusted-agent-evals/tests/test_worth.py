"""What the platform spends is charged against what it saves."""

import pytest

from console import business
from core.store import Refused, model_day, overhead, registry, run
from optimize import modelday, worth
from tests.test_modelday import add, flawless, ready  # noqa: F401
from tests.test_operations import history


def test_the_ledger_adds_up(world):
    assert worth.ledger(world.p)["net"] == 0
    history(world, 100, 10, cost=0.10)
    world.store.write(registry.update().values(active="cheap"))
    history(world, 100, 2, cost=0.04, config="cheap", start=500)
    history(world, 20, 1, cost=0.5, config="cheap", start=900)
    world.store.write(run.update().where(run.c.run_id.like("h1-%")).values(kind="replay"))
    worth.charge(world.store, "demo", "judge", 0.25)
    worth.charge(world.store, "demo", "rubric draft", 0.05)
    business.save(world.p, business.Inputs(fee_per_month=3, platform_per_month=1, cases_per_month=10_000), "Ana")
    r = worth.ledger(world.p)
    assert r["saved"] == pytest.approx(100 * 0.06 * 1.04)
    assert r["costs"] == pytest.approx(
        {"replays": 20 * 0.5 * 1.04, "judge": 0.25, "drafting": 0.05, "training": 0, "running": 1, "fee": 3}
    )
    assert r["net"] == pytest.approx(r["saved"] - sum(r["costs"].values())) and r["net"] < 0  # and it says so
    assert r["monthly_net"] == pytest.approx(10_000 * 0.0624 - 4.25)
    assert r["payback_days"] == pytest.approx((10.4 + 0.05) / r["monthly_net"] * 30)


def test_a_test_that_would_not_pay_for_itself_does_not_start(ready):  # noqa: F811
    business.save(ready.p, business.Inputs(cases_per_month=1), "Ana")
    add(ready)
    before = len(ready.rows(run))
    [day] = modelday.check(ready.p)
    [row] = ready.rows(model_day, model_day.c.day_id == day)
    assert row["status"] == "stopped" and "to earn that back" in row["record"]["why"]
    assert len(ready.rows(run)) == before  # nothing was spent
    business.save(ready.p, business.Inputs(cases_per_month=1_000_000), "Ana")
    day = modelday.start(ready.p, "next-model")
    last = ready.rows(model_day, model_day.c.day_id == day)[0]["record"]
    assert last["payback_days"] < 1 and last["verdict"] == "switch"


def test_a_person_may_insist(ready):  # noqa: F811
    business.save(ready.p, business.Inputs(cases_per_month=1), "Ana")
    add(ready)
    ready.p.reload_catalog()
    day = modelday.start(ready.p, "next-model", "asked")
    assert ready.rows(model_day, model_day.c.day_id == day)[0]["status"] == "done"


def test_volume_comes_from_live_work_unless_given(world):
    assert worth.monthly_cases(world.p) == 0
    assert worth.check(world.p, 10, 1, "x") is None  # not known yet
    history(world, 70, 1)
    assert worth.monthly_cases(world.p) == pytest.approx(70 * 30, rel=0.01)
    with pytest.raises(Refused, match="never"):
        worth.check(world.p, 10, 0, "x")


def test_judge_calls_are_charged(world):
    from graders.judge import JudgeGrader

    j = JudgeGrader(world.store, world.p.catalog, world.p.transport, "large-model", "rules", domain="demo")
    j.ask({}, [{"tool": "get_order", "result": {"amount": 1, "delivered_days_ago": 1, "refunded": False}},
                {"tool": "get_policy", "result": {"window_days": 9, "final_sale": False}}], {"decision": "refund"})  # fmt: skip
    assert world.rows(overhead)[0]["usd"] > 0

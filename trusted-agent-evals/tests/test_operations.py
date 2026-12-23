"""The daily watch, budgets, invented cases, business results and the evidence pack."""

import io
import zipfile
from datetime import date, timedelta

import pytest
import yaml

from adapters.demo.data import make_ticket
from console import business, evidence
from core.config import Config
from core.store import Refused, alert, edge, now, run, step, task
from graders import rulebook
from optimize import edges, ops
from replay.capture import add_outcomes, promote
from tests.test_rulebook import lender  # noqa: F401


def history(world, n, days_ago, good=1.0, cost=0.02, prompt="p1", cached=800, config="as-is", start=0):
    at = now() - timedelta(days=days_ago)
    world.store.add_config(Config(config_id=config))
    for i in range(start, start + n):
        t = f"h{days_ago}-{i}"
        world.store.add_task(t, "demo", agent_id="refunds")
        world.store.write(
            run.insert().values(run_id=t, task_id=t, config_id=config, kind="live", status="done", decision="refund",
                                cost=cost * (1 + (i % 5) / 50), passed=i % 100 < good * 100, state={}, started_at=at, updated_at=at),
            step.insert().values(run_id=t, order=0, step_type="start", model="large-model", mode="log_only", status=200,
                                 input_tokens=1000, cached_tokens=cached, output_tokens=50, cost=cost, latency_ms=5,
                                 prompt_hash=prompt))  # fmt: skip


def titles(world):
    return [a["title"] for a in world.rows(alert, alert.c.status == "open")]


def test_all_quiet(world):
    history(world, 100, 5, good=0.98)
    history(world, 100, 0, good=0.96)
    ops.watch(world.p)
    assert [t for t in titles(world) if "backup" not in t] == []


def test_a_drop_in_quality_names_its_likely_cause_and_closes_by_itself(world):
    history(world, 200, 5, good=0.98)
    history(world, 100, 0, good=0.70, prompt="p2")
    new = ops.watch(world.p)
    assert any("Success fell to 70.0%" in f.title and "instructions or tools changed" in f.detail for f in new)
    assert ops.watch(world.p) == []  # it is said once
    ops.seen(world.p, next(x["alert_id"] for x in ops.today(world.p) if "Success" in x["title"]), "Ana")
    assert not any("Success" in x["title"] for x in ops.today(world.p))
    world.store.write(run.update().values(passed=True))
    ops.watch(world.p)
    assert not [a for a in world.rows(alert, alert.c.status != "over") if "Success" in a["title"]]


def test_a_dearer_agent_is_explained(world):
    history(world, 100, 5)
    history(world, 100, 0, cost=0.05, cached=0)
    [f] = [f for f in ops.watch(world.p) if f.key.startswith("cost")]
    assert "rose by 150%" in f.title and "from cache went from 80% to 0%" in f.detail


def test_a_broken_tool_and_a_missing_field(world, monkeypatch):
    monkeypatch.setattr("optimize.ops.SAMPLED", 12)
    for n in range(12):
        world.live(make_ticket(n))
    world.store.write(run.update().values(started_at=now() - timedelta(days=3)))
    for n in range(20, 32):
        t = make_ticket(n)
        for c in t["calls"]:
            if c["tool"] == "get_policy":
                c["result"].pop("comment")
        world.live(t)
    assert any("get_policy no longer returns comment" in f.title for f in ops.watch(world.p))


def test_a_retiring_model_and_a_failed_webhook(world, monkeypatch):
    history(world, 5, 0)
    m = world.p.catalog.models
    m["large-model"] = m["large-model"].model_copy(update={"retires_on": date.today() + timedelta(days=10)})
    sent = []
    monkeypatch.setattr("httpx.Client.post", lambda self, url, headers, json: _refuse(sent, json))
    monkeypatch.setenv("ALERT_WEBHOOK", "https://hooks.invalid/x")
    assert any(f.level == "urgent" and "switched off in 10 days" in f.title for f in ops.watch(world.p))
    assert "large-model" in sent[0]["text"]


def _refuse(sent, json):
    import httpx

    sent.append(json)
    raise httpx.ConnectError("no")


def test_a_hard_budget_stops_new_tasks_only(world, tmp_path):
    rules = tmp_path / "ops.yaml"
    rules.write_text(yaml.safe_dump({"budgets": {"refunds": {"usd_per_day": 0.01, "hard": True}}}))
    world.settings.ops_policy = str(rules)
    t = make_ticket(1)
    seen = []

    def clock():
        world.p._spent = (-1e9, None, {})  # look again at once
        seen.append(1)
        return "x"

    assert world.live(t, frozenset({"volatile"}), {"x-agent-id": "refunds"}, clock) == t["outcome"]["decision"]
    body = {"model": "large-model", "messages": [{"role": "user", "content": "Ticket TCK-9 a new one"}]}
    world.p._spent = (-1e9, None, {})
    r = world.ask(body, **{"x-agent-id": "refunds"})
    assert r.status_code == 403 and r.json()["error"]["type"] == "budget" and len(seen) > 5
    assert not world.rows(task, task.c.external_id == "TCK-9")
    assert any("used" in f.title for f in ops.watch(world.p))


def test_invented_cases_need_a_person_and_stay_apart(lender):  # noqa: F811
    p = lender.p
    with pytest.raises(Refused, match="rulebook first"):
        edges.invent(p, "Ana")
    rulebook.approve(p, rulebook.draft(p, "large-model", lender.policy, "Head of Credit", "Ana"), "Ana")
    p.refresh_judge()
    made = edges.invent(p, "Ana")
    cases = {e["what"]: e for e in edges.listing(p)}
    assert made == len(cases) > 10 and edges.invent(p, "Ana") == 0
    at_limit = cases["get_application.amount is exactly 250,000"]
    assert (
        at_limit["proposed"] == "approve"
        and cases["get_application.amount is just over 250,000"]["proposed"] == "refer"
    )
    assert any(w.startswith("Two rules at once") for w in cases)
    before = len(rulebook._past(p))
    with pytest.raises(Refused, match="confirmed"):
        edges.test(p)
    for e in cases.values():
        edges.confirm(p, e["task_id"], e["proposed"], "Ana")
    r = edges.test(p)
    assert r["right"] == r["cases"] == made, [
        (e["what"], e["last"]) for e in edges.listing(p) if not e["last"]["passed"]
    ]
    careless = Config(config_id="careless", prompts={"Decline if the credit score is under 600.\n": ""})
    p.store.add_config(careless)
    assert edges.test(p, "careless")["right"] < made
    assert len(rulebook._past(p)) == before  # real work is untouched
    assert business.results(p)["cases"] == 30
    with pytest.raises(Refused):
        edges.confirm(p, lender.rows(edge)[0]["task_id"], "approve", "Ben")


def test_business_results_add_up(world):
    history(world, 100, 1, good=0.9)
    assert business.results(world.p)["saved"] is None  # nothing is claimed before the company gives its figures
    business.save(world.p, business.Inputs(hourly_cost=60, minutes_per_case=10, minutes_per_rework=20), "Ana")
    r = business.results(world.p)
    assert (r["resolved"], r["rework"]) == pytest.approx((90, 10))
    assert r["costs"]["rework"] == pytest.approx(200) and r["by_people"] == pytest.approx(1000)
    assert r["saved"] == pytest.approx(1000 - 200 - r["costs"]["models"])
    assert r["hours_saved"] == pytest.approx((1000 - 200) / 60)


def test_the_evidence_pack_is_complete_clean_and_tamper_evident(world):
    t = make_ticket(3)
    world.live(t)
    add_outcomes(
        world.store, world.adapter, [{"external_id": t["ticket_id"], "label": t["outcome"], "verified_by": "x"}], "t"
    )
    promote(world.store, world.adapter, 0)
    pack = evidence.build(world.p, 30, "=Ana")
    assert evidence.check(world.p, pack) == []
    with zipfile.ZipFile(io.BytesIO(pack)) as z:
        files = {n: z.read(n) for n in z.namelist()}
    assert len(files) == 11 and b"simulated" in files["summary.html"]
    name = t["calls"][0]["result"]["customer_name"].encode()
    assert not any(name in x or t["ticket_id"].encode() in x for x in files.values())
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for n, x in files.items():
            z.writestr(n, x + b"\n1,forged" if n == "release_tests.csv" else x)
    assert evidence.check(world.p, out.getvalue()) == ["release_tests.csv was changed"]
    assert evidence.check(world.p, b"nonsense") == ["this is not an evidence pack"]
    assert evidence._csv(["a"], [["=1+1"]]).splitlines()[1] == "'=1+1"

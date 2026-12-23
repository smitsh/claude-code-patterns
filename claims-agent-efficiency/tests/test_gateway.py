import json

import httpx
import pytest

from gateway import context
from gateway.service import BadRequest, Forbidden
from sim.agent import run_claim
from sim.claims import make_claim
from sim.provider import PROFILES, Profile

PERFECT = Profile(0, 0, 0, 0, 0, 0, 0)


@pytest.fixture
def perfect(local):
    local.provider.profiles = dict.fromkeys(PROFILES, PERFECT)
    return local


def live(local, n=0, task="t1"):
    """Drive one live claim, as the customer's agent would."""
    record = make_claim(n)
    results = {(c["tool"], json.dumps(c["args"])): c["result"] for c in record["recorded"]}

    def complete(body, step):
        r = local.gateway.complete(body, task, step)
        assert r.status == 200, r.body
        return r.body

    final = run_claim(record["input"], complete, lambda t, a: results.get((t, json.dumps(a)), {"status": "ok"}))
    return record, final


def steps(local, task="t1"):
    from gateway.store import step

    return local.store.rows(step.select().where(step.c.task_id == task).order_by(step.c.order))


def activate(local, version):
    local.store.set_registry("activate", version, forced=True, active=version)


def simple(model="frontier-model"):
    return {"model": model, "messages": [{"role": "user", "content": "STEP close: x"}]}


def test_log_only_forwards_byte_for_byte_and_traces_cost(perfect):
    perfect.requests = []
    sent = []
    original = perfect.gateway.complete
    perfect.gateway.complete = lambda b, *a, **k: sent.append(json.loads(json.dumps(b))) or original(b, *a, **k)
    record, final = live(perfect)
    assert [json.loads(r.content) for r in perfect.requests] == sent
    assert final == record["verified"]
    task, rows = perfect.store.get_task("t1"), steps(perfect)
    assert len(rows) == 20
    assert task["total_cost"] == pytest.approx(sum(s["cost"] for s in rows))
    assert task["recommendation"] == record["verified"]["recommendation"]
    calls = perfect.store.tool_calls("t1")
    assert [c["kind"] for c in calls].count("write") == 1
    assert all(c["result_ref"] for c in calls)


def test_routing_uses_small_model_for_gathering_only(perfect):
    activate(perfect, "routing-v1")
    live(perfect)
    models = {s["step_type"].split(".")[0]: s["model"] for s in steps(perfect)}
    assert models["extract"] == models["lookup"] == "small-open-model"
    assert models["recommend"] == models["assess"] == "frontier-model"


def test_doubtful_answer_escalates_and_the_subtask_stays_escalated(perfect):
    perfect.provider.profiles["small-open-model"] = Profile(0, 1, 0, 0, 0, 0, 0)  # always drops a field
    activate(perfect, "routing-v1")
    record, final = live(perfect)
    rows = steps(perfect)
    assert final == record["verified"]
    assert [s["escalated"].split(":")[0] for s in rows if s["escalated"]] == ["missing_fields"]
    first = next(i for i, s in enumerate(rows) if s["escalated"])
    assert {s["model"] for s in rows[first + 1 :]} == {"frontier-model"}
    assert perfect.store.get_task("t1")["total_cost"] == pytest.approx(sum(s["cost"] for s in rows))


def test_gateway_fault_forwards_the_original(perfect, monkeypatch):
    activate(perfect, "context-v1")
    monkeypatch.setattr(context, "stabilise", lambda *a: 1 / 0)
    perfect.requests = []
    r = perfect.gateway.complete(simple(), "t1", "close")
    assert (r.status, r.mode) == (200, "fail_open")
    assert json.loads(perfect.requests[0].content) == simple()


def test_database_outage_does_not_stop_the_agent(perfect, monkeypatch):
    def down(*a, **k):
        raise ConnectionError

    for name in ("get_task", "registry", "add_step", "progress"):
        monkeypatch.setattr(perfect.store, name, down)
    assert perfect.gateway.complete(simple(), "t1", "close").status == 200


def test_rewrite_rejected_upstream_falls_back(perfect):
    activate(perfect, "context-v1")
    ok = perfect._upstream

    def picky(request):
        changed = "request_context" in request.content.decode()
        return httpx.Response(400, json={"error": "no"}) if changed else ok(request)

    perfect.gateway.http = httpx.Client(transport=httpx.MockTransport(picky))
    body = simple()
    body["messages"].insert(0, {"role": "system", "content": "Current time: now\nBe good"})
    r = perfect.gateway.complete(body, "t1", "close")
    assert (r.status, r.mode) == (200, "fail_open")


def test_api_key_is_sent_only_when_there_is_one(perfect, monkeypatch):
    perfect.requests = []
    perfect.gateway.complete(simple(), None, "close")
    monkeypatch.setenv("FRONTIER_API_KEY", "k")
    perfect.gateway.complete(simple(), None, "close")
    assert [r.headers.get("authorization") for r in perfect.requests] == [None, "Bearer k"]


def test_small_model_outage_escalates(perfect):
    activate(perfect, "routing-v1")
    ok = perfect._upstream

    def small_down(request):
        if json.loads(request.content)["model"] == "small-open-model":
            raise httpx.ConnectError("down")
        return ok(request)

    perfect.gateway.http = httpx.Client(transport=httpx.MockTransport(small_down))
    assert live(perfect)[1]
    assert steps(perfect)[0]["escalated"] == "upstream_error: 502"


def test_off_switch_applies_mid_claim_but_activation_does_not(perfect):
    activate(perfect, "context-v1")
    assert perfect.gateway.complete(simple(), "t1", "close").mode == "optimize"
    activate(perfect, "baseline")
    assert perfect.gateway.complete(simple(), "t1", "close").mode == "optimize"
    assert perfect.gateway.complete(simple(), "t2", "close").mode == "log_only"
    perfect.store.set_registry("passthrough_on", passthrough=True)
    assert perfect.gateway.complete(simple(), "t1", "close").mode == "passthrough"


def test_unproven_prompt_is_forwarded_unchanged(perfect):
    good = context.prompt_hash(simple(), perfect.configs["context-v1"].context)
    perfect.store.set_registry("activate", "context-v1", prompt_hashes=[good], active="context-v1")
    assert perfect.gateway.complete(simple(), "t1", "close").mode == "optimize"
    new_tool = {**simple(), "tools": [{"type": "function", "function": {"name": "x"}}]}
    assert perfect.gateway.complete(new_tool, "t1", "close").mode == "prompt_drift"


def test_a_denial_is_never_recorded_as_a_recommendation(perfect):
    reply = {"choices": [{"message": {"content": '{"recommendation": "deny", "fields": {}}'}}]}
    perfect.gateway.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=reply)))
    perfect.gateway.complete(simple(), "t1", "recommend")
    assert perfect.store.get_task("t1")["recommendation"] is None
    assert steps(perfect)[0]["cost"] is None  # no usage is reported as unknown, not as free


def test_requests_that_cannot_be_served(perfect):
    with pytest.raises(BadRequest):
        perfect.gateway.complete(simple("other"), "t1", "close")
    with pytest.raises(BadRequest):
        perfect.gateway.complete({**simple(), "stream": True}, "t1", "close")
    perfect.store.create_task("replay-1", "c", "baseline", "r1", "baseline", "s")
    with pytest.raises(Forbidden):
        perfect.gateway.complete(simple(), "replay-1", "close")


def test_payloads_are_encrypted_and_purged(perfect):
    from datetime import timedelta

    from gateway.store import now, tool_call

    record, _ = live(perfect)
    blobs = perfect.store.blobs._data
    name = record["input"]["claimant_name"].encode()
    assert blobs and not any(name in raw for scope in blobs.values() for raw in scope.values())
    args = perfect.store.rows(tool_call.select())[0]["arguments"]
    assert "CLM" not in args
    assert perfect.store.purge_expired()["tasks"] == 0
    assert perfect.store.purge_expired(now() + timedelta(days=91))["tasks"] == 1
    assert not perfect.store.blobs._data and perfect.store.get_task("t1") is None

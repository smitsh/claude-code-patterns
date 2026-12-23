import json

import pytest
from fastapi.testclient import TestClient

from eval.report import build_report
from gateway.app import create_app
from gateway.settings import Settings
from gateway.store import replay
from sim.agent import run_claim
from sim.claims import make_claim
from sim.provider import PROFILES, Profile

AGENT, ADMIN, REVIEWER = ({"authorization": f"Bearer {t}"} for t in ("a", "b", "c"))


@pytest.fixture
def client(loaded, tmp_path):
    settings = Settings("", "", "a", "b", "c", tmp_path, tmp_path)
    with TestClient(create_app(loaded.gateway, settings)) as c:
        yield c


def drive(client, record, task):
    results = {(c["tool"], json.dumps(c["args"])): c["result"] for c in record["recorded"]}

    def complete(body, step):
        r = client.post("/v1/chat/completions", json=body, headers={**AGENT, "x-task-id": task, "x-step-type": step})
        assert r.status_code == 200, r.text
        return r.json()

    return run_claim(record["input"], complete, lambda t, a: results.get((t, json.dumps(a)), {"status": "ok"}))


def test_each_role_sees_only_its_part(client):
    rid = client.post("/replays", json={"config_version": "context-v1", "claim_set": "tuning"}, headers=ADMIN)
    assert rid.status_code == 202
    rid = rid.json()["replay_id"]
    assert client.get("/configs").status_code == 401
    assert client.get("/configs", headers=AGENT).status_code == 403
    assert client.get(f"/replays/{rid}/report", headers=REVIEWER).status_code == 403
    assert client.get(f"/replays/{rid}/reviews", headers=ADMIN).status_code == 403
    assert client.get(f"/replays/{rid}/report", headers=ADMIN).json()["gate"] == "running"
    assert client.get("/healthz").status_code == 200


def test_config_lifecycle(client):
    post = lambda path, **body: client.post(path, json=body, headers=ADMIN)  # noqa: E731
    assert post("/configs/context-v1/activate").status_code == 409
    assert post("/configs/nope/activate").status_code == 404
    assert post("/configs/context-v1/activate", force=True).json()["active"] == "context-v1"
    assert post("/configs/rollback").json()["active"] == "baseline"
    assert post("/configs/rollback").status_code == 409
    assert client.put("/passthrough", json={"enabled": True}, headers=ADMIN).json()["passthrough"] is True


def test_trimmed_output_is_retrievable(client, loaded):
    client.post("/configs/context-v1/activate", json={"force": True}, headers=ADMIN)
    record = make_claim(50)
    loaded.requests = []
    drive(client, record, "live-1")
    sent = json.loads(loaded.requests[10].content)["messages"]
    marker = next(json.loads(m["content"]) for m in sent if m["role"] == "tool" and "_trimmed" in m["content"])
    ref = marker["_trimmed"]["ref"]
    original = client.get(f"/tasks/live-1/originals/{ref}", headers=AGENT).json()
    assert original == next(c["result"] for c in record["recorded"] if c["tool"] == "get_claim_report")
    assert client.get("/tasks/other/originals/" + ref, headers=AGENT).status_code == 404


def test_live_outcome_and_shadow_run(client, loaded):
    loaded.provider.profiles = dict.fromkeys(PROFILES, Profile(0, 0, 0, 0, 0, 0, 0))
    client.put("/shadow", json={"version": "context-v1"}, headers=ADMIN)
    record = make_claim(50)
    final = drive(client, record, "live-1")
    assert final == record["verified"]
    outcome = {
        "decision": final["recommendation"],
        "fields": record["verified"]["fields"],
        "claim_input": record["input"],
    }
    r = client.post("/tasks/live-1/outcome", json=outcome, headers=ADMIN).json()
    assert r["success"] is True and r["shadow"] == "queued"
    loaded.drain()
    rid = loaded.store.rows(replay.select())[0]["replay_id"]
    report = build_report(loaded.store, rid)
    assert report["quality"]["candidate_success"] == report["quality"]["baseline_success"] == 1
    assert report["cost"]["reduction"] > 0.3
    # Pseudonyms in the shadow arm are not shown as a disagreement: that would unblind the reviewer.
    assert client.get(f"/replays/{rid}/reviews", headers=REVIEWER).json() == []
    # Sending the outcome again must not queue the claim twice.
    assert client.post("/tasks/live-1/outcome", json=outcome, headers=ADMIN).json()["shadow"] == "queued"
    assert len(loaded.store.replay_items(rid)) == 1


def test_a_denied_claim_means_the_agent_should_have_escalated(client, loaded):
    loaded.store.create_task("live-1", "c", "baseline")
    for given, severity in (("escalate", None), ("approve", "wrong_approval")):
        loaded.store.update_task("live-1", recommendation=given)
        r = client.post("/tasks/live-1/outcome", json={"decision": "deny"}, headers=ADMIN).json()
        assert (r["success"], r["severity"]) == (severity is None, severity)

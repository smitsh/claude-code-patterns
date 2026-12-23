import json

import pytest
from fastapi.testclient import TestClient

from adapters.demo.data import make_ticket
from console.app import _digest, create_console
from console.demo import QUIRKS
from core.config import Config
from core.store import Refused, hold, run
from gate.gate import freeze
from graders import rubric
from graders.judge import JudgeGrader
from optimize import whatif
from replay.capture import add_outcomes, promote


@pytest.fixture
def worked(world):
    """Past work, half of it frozen as a test set, and one refused action."""
    tickets = [make_ticket(n) for n in range(36)]
    for t in tickets:
        world.live(t, QUIRKS)
    rows = [{"external_id": t["ticket_id"], "label": t["outcome"], "verified_by": "x"} for t in tickets]
    rows[0]["note"] = "Ask Maria Lopez, maria@example.com, before you change this."
    add_outcomes(world.store, world.adapter, rows, "t")
    promote(world.store, world.adapter, 0)
    freeze(world.store, "test", "demo", "test", 8)
    freeze(world.store, "dev", "demo", "dev")
    return world


def rules(world, rubric_id):
    return rubric.get(world.p, rubric_id)["criteria"]


def test_a_draft_reads_only_what_it_may(worked, monkeypatch):
    asked = []
    complete = worked.p.transport.complete
    monkeypatch.setattr(worked.p.transport, "complete", lambda m, b, n: asked.append(b) or complete(m, b, n))
    rubric_id = rubric.draft(worked.p, "large-model", "Ana")
    r = rubric.get(worked.p, rubric_id)
    assert not set(r["read_tasks"]) & set(worked.store.dataset_tasks("test"))
    assert r["criteria"] and all(len(c["tasks"]) >= 2 for c in r["criteria"])
    sent = json.dumps(asked)
    assert "maria@example.com" not in sent and "@example.com" not in sent and "TCK-" not in json.dumps(r["criteria"])


def test_corrections_come_first(worked):
    victim = next(t for t in worked.store.dataset_tasks("dev"))
    [r] = worked.rows(run, run.c.task_id == victim)
    h = worked.guards._record(r["run_id"], worked.adapter.domain.guards[1], "issue_refund", {}, "pending")
    worked.store.write(hold.update().where(hold.c.hold_id == h).values(status="rejected", decided_by="Ana"))
    first = rubric.choose(worked.p)[0]
    assert first["task_id"] == victim and "refused the action issue_refund" in first["corrections"][0]


def test_bad_proposals_are_dropped(worked, monkeypatch):
    def reply(criteria):
        text = json.dumps({"criteria": criteria, "questions": ["Is TCK-0000001 fine?"]})
        monkeypatch.setattr(
            worked.p.transport, "complete", lambda *a: (200, {"choices": [{"message": {"content": text}}]})
        )

    good = {"text": "Decline items on final sale.", "severe": True, "cases": ["C1", "C2"]}
    reply([good, {**good, "cases": ["C1", "C999"]}, {**good, "text": "Always refund maria@example.com."}])
    r = rubric.get(worked.p, rubric.draft(worked.p, "large-model", "Ana"))
    assert [c["text"] for c in r["criteria"]] == [good["text"]] and len(r["dropped"]) == 2 and not r["questions"]
    reply([{**good, "cases": []}])
    with pytest.raises(Refused, match="backed by enough"):
        rubric.draft(worked.p, "large-model", "Ana")
    monkeypatch.setattr(
        worked.p.transport, "complete", lambda *a: (200, {"choices": [{"message": {"content": "Sure!"}}]})
    )
    with pytest.raises(Refused, match="expected form"):
        rubric.draft(worked.p, "large-model", "Ana")


def test_a_person_decides_and_the_judge_still_has_to_qualify(worked):
    p = worked.p
    p.settings.judge_model = "large-model"
    rubric_id = rubric.draft(p, "large-model", "Ana")
    p.refresh_judge()
    assert not p.adapter.extra_graders  # a draft grades nothing
    mine = [rubric.Criterion.model_validate(c) for c in rules(worked, rubric_id)]
    with pytest.raises(Refused, match="personal"):
        rubric.edit(p, rubric_id, [rubric.Criterion(text="Write to maria@example.com first.")], "Ana")
    with pytest.raises(Refused, match="cite"):
        rubric.edit(p, rubric_id, [rubric.Criterion(text="Some rule here.", tasks=["elsewhere"])], "Ana")
    rubric.edit(p, rubric_id, [*mine, rubric.Criterion(text="Say why the answer was given.")], "Ana")
    rubric.approve(p, rubric_id, "Ben")
    with pytest.raises(Refused, match="approved"):
        rubric.edit(p, rubric_id, mine, "Ana")
    p.refresh_judge()
    [judge] = p.adapter.extra_graders
    assert "Say why" in judge.rubric and not judge.accepted()

    sheet = rubric.label_sheet(p, rubric_id)
    read = set(rubric.get(p, rubric_id)["read_tasks"])
    assert sheet and not {x["task_id"] for x in sheet} & read
    with pytest.raises(Refused, match="both experts"):
        judge.calibrate(sheet * 15)
    done = [{**x, "expert_a": True, "expert_b": True} for x in sheet] * 15
    with pytest.raises(Refused, match="written from"):
        judge.calibrate([*done, {**done[0], "task_id": next(iter(read))}])
    with pytest.raises(Refused, match="written from"):
        judge.calibrate([{k: v for k, v in x.items() if k != "task_id"} for x in done])
    assert isinstance(judge, JudgeGrader)


# -- what if -------------------------------------------------------------------------------


def test_the_estimate_reproduces_the_bill_and_the_replay(worked):
    p = worked.p
    traces = whatif.sample(p, "dev")
    cfg = Config(config_id="lean", context={"volatile_patterns": ["^Current time:", "^Request ID:"]})
    e = whatif.estimate(traces, cfg, p.catalog)
    assert abs(e["error"]) < 0.05
    base, cand = worked.run("dev"), worked.run("dev", cfg)
    cost = {i: sum(r["cost"] for r in p.store.eval_runs(i) if r["kind"] == "replay") for i in (base, cand)}
    assert e["cut"] == pytest.approx(1 - cost[cand] / cost[base], abs=0.05)
    assert sum(e["now"]["parts"].values()) == pytest.approx(e["now"]["input"], rel=0.02)


def test_choices_are_checked(worked):
    opts = whatif.options(worked.p, whatif.sample(worked.p, "dev"))
    for bad in (
        {},
        {"drop_fields": {"get_order": ["nothing"]}},
        {"drop_fields": {"issue_refund": ["status"]}},
        {"move_changing_text": True},  # no waste report yet, so nothing is known to move
    ):
        with pytest.raises(Refused):
            whatif.to_config(worked.p, whatif.Change.model_validate(bad), opts)
    with pytest.raises(ValueError):
        whatif.to_config(worked.p, whatif.Change(model="unknown"), opts)


def test_from_the_console(worked):
    p = worked.p
    users = [{"name": r, "role": r, "token_sha256": _digest(r)} for r in ("executive", "reviewer", "approver")]
    app = create_console(p, users, secure=False)

    def sign_in(role):
        c = TestClient(app, headers={"x-console": "1"})
        assert c.post("/api/login", json={"token": role}).status_code == 200
        return c

    boss, reviewer, approver = map(sign_in, ("executive", "reviewer", "approver"))
    change = {"drop_fields": {"get_order": ["tracking"]}}
    e = boss.post("/api/whatif/estimate", json=change).json()
    assert e["cut"] > 0.2 and "ORD-" not in json.dumps(e) + boss.get("/api/whatif").text
    assert boss.post("/api/whatif/estimate", json={}).status_code == 409
    assert boss.post("/api/whatif/estimate", json={"model": "nope"}).status_code == 400
    assert boss.post("/api/whatif/test", json=change).status_code == 403
    assert approver.post("/api/whatif/test", json=change).status_code == 200
    assert approver.post("/api/whatif/test", json=change).status_code == 409
    assert boss.get("/api/whatif").json()["tests"][0]["left"] > 0
    from replay.evaluate import work

    work(p, None)
    [t] = boss.get("/api/whatif").json()["tests"]
    assert t["left"] == 0 and t["cost"]["cut"] > 0.2 and t["success"]["candidate"] == 1
    assert p.store.registry()["active"] is None

    assert boss.get("/api/rubrics").status_code == 403
    made = reviewer.post("/api/rubrics", json={"model": "large-model"}).json()["id"]
    [r] = reviewer.get("/api/rubrics").json()["rubrics"]
    assert reviewer.post(f"/api/rubrics/{made}", json={"criteria": r["criteria"]}).status_code == 200
    assert reviewer.post(f"/api/rubrics/{made}/approve", json={}).status_code == 403
    assert approver.post(f"/api/rubrics/{made}/approve", json={}).status_code == 200
    assert approver.get("/api/rubrics").json()["rubrics"][0]["in_use"]

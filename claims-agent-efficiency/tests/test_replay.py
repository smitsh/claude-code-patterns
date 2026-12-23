import json

import pytest

from data.import_claims import import_claims
from data.redact import Redactor
from eval import review
from eval.report import _severe_check, build_report, to_markdown
from gateway.app import activate_config
from gateway.config import Config
from gateway.store import Conflict
from replay.runner import Transient
from replay.sandbox import ToolSandbox, UnrecordedRead
from sim.agent import run_claim
from sim.claims import make_claim
from sim.local import Local
from sim.provider import PROFILES, Profile

PERFECT = Profile(0, 0, 0, 0, 0, 0, 0)


def run(local, version, claim_set="tuning", agent=run_claim, **kw):
    rid = local.store.create_replay(claim_set, "baseline", version, **kw)
    local.drain(agent=agent)
    return build_report(local.store, rid)


def test_sandbox_never_writes_and_refuses_unknown_reads(local):
    record = {
        "recorded": [{"tool": "get_policy", "args": {"a": 1, "b": 2}, "result": {"x": 1}}],
        "snapshot": [{"tool": "get_policy", "args": {"a": 9}, "result": {"x": 9}}],
    }
    box = ToolSandbox(record, local.catalog)
    assert box("get_policy", {"b": 2, "a": 1}) == {"x": 1}
    assert box("get_policy", {"a": 9}) == {"x": 9}
    with pytest.raises(UnrecordedRead):
        box("get_policy", {"a": 3})
    assert box("tool_nobody_listed", {}) == {"status": "ok"}
    assert box.writes == [("tool_nobody_listed", {})]


def test_redaction_is_consistent_and_idempotent(local):
    redact = Redactor(local.store.cipher)
    record = {
        "input": {"claimant_name": "Maria Lopez", "policy_number": "NM123"},
        "note": "Ms. Lopez (maria@example.com, 555-201-3344, SSN 123-45-6789) holds NM123. "
        "Claim CLM-0000012, 2026-01-02.",
        "calls": [{"args": {"policy_number": "NM123"}}],
    }
    clean = redact.record(record)
    text = json.dumps(clean)
    for secret in ("Maria", "Lopez", "maria@", "555-201", "123-45", "NM123"):
        assert secret not in text
    assert "CLM-0000012" in text and "2026-01-02" in text
    assert clean["input"]["policy_number"] == clean["calls"][0]["args"]["policy_number"]
    assert clean["input"]["policy_number"] in clean["note"]
    assert redact.record(clean) == clean


def test_import_validates_everything_before_storing(local):
    good, bad = make_claim(0), {**make_claim(1), "verified": {"recommendation": "deny", "fields": {}}}
    with pytest.raises(Conflict, match="record 2"):
        import_claims(local.store, [good, bad], 1, 1)
    with pytest.raises(Conflict, match="needed"):
        import_claims(local.store, [good], 1, 1)
    assert local.store.get_claim(good["claim_id"]) is None


def test_context_rules_save_money_without_changing_answers(loaded):
    loaded.provider.profiles = dict.fromkeys(PROFILES, PERFECT)
    r = run(loaded, "context-v1")
    assert r["cost"]["reduction"] > 0.3
    assert r["quality"]["baseline_success"] == r["quality"]["candidate_success"] == 1
    assert r["usage"]["candidate"]["cache_hit"] > r["usage"]["baseline"]["cache_hit"]
    assert r["gate"] == "not_final"
    assert "not_final" in to_markdown(r)


def test_gate_catches_a_rule_that_cuts_a_needed_field(db_url):
    """The failure this whole harness exists to find."""
    good = Local(db_url).configs["context-v1"].model_dump()
    good["version"] = "too-lean"
    good["context"]["tool_fields"]["get_contractor_estimate"] = ["status"]
    local = Local(db_url, extra_configs={"too-lean": Config.model_validate(good)})
    local.provider.profiles = dict.fromkeys(PROFILES, PERFECT)
    import_claims(local.store, [make_claim(i) for i in range(8)], 0, 8)
    r = run(local, "too-lean", "holdout")
    assert r["checks"]["cost"]["result"] == "fail" or r["checks"]["non_inferiority"]["result"] == "fail"
    assert r["regressions"]
    assert r["gate"] == "fail"


def test_arms_do_not_share_a_cache(loaded):
    loaded.provider.profiles = dict.fromkeys(PROFILES, PERFECT)
    usage = run(loaded, "baseline")["usage"]
    assert usage["baseline"]["cache_hit"] == pytest.approx(usage["candidate"]["cache_hit"], abs=0.02)


def test_claim_only_the_candidate_cannot_replay_counts_as_its_failure(loaded):
    loaded.provider.profiles = {"frontier-model": PERFECT, "small-open-model": Profile(0, 0, 0, 0, 1, 0, 0)}
    r = run(loaded, "routing-v1")
    assert sum(r["invalid"]["candidate"].values()) == 8 and not r["invalid"]["baseline"]
    assert r["quality"]["pairs"] == 8 and r["quality"]["candidate_success"] == 0


def test_transient_errors_retry_then_count(loaded):
    failures = {"left": 1}

    def flaky(claim, complete, tool):
        if failures["left"]:
            failures["left"] -= 1
            raise Transient("blip")
        return run_claim(claim, complete, tool)

    r = run(loaded, "baseline", agent=flaky)
    assert r["progress"] == {"done": 8} and not r["invalid"]["baseline"]

    def dead(*_):
        raise Transient("down")

    r = run(loaded, "baseline", agent=dead)
    assert r["invalid"]["baseline"] == {"upstream_error": 8}
    assert r["cost"]["reduction"] is None


def test_holdout_is_used_once(loaded):
    run(loaded, "context-v1", "holdout")
    with pytest.raises(Conflict, match="already been used"):
        loaded.store.create_replay("holdout", "baseline", "routing-v1")
    r = run(loaded, "routing-v1", "holdout", force=True)
    assert r["checks"]["unseen_claims"]["result"] == "fail"


def test_a_fresh_holdout_set_allows_another_test(loaded):
    run(loaded, "context-v1", "holdout")
    import_claims(loaded.store, [make_claim(i) for i in range(20, 22)], 0, 2, "holdout-2")
    r = run(loaded, "routing-v1", "holdout-2")
    assert r["checks"]["unseen_claims"]["result"] == "pass" and r["quality"]["pairs"] == 2


def test_only_a_passing_holdout_run_can_go_live(loaded, monkeypatch):
    loaded.provider.profiles = dict.fromkeys(PROFILES, PERFECT)
    r = run(loaded, "context-v1", "holdout")
    assert r["checks"]["sample_size"]["result"] == "fail"
    with pytest.raises(Conflict):
        activate_config(loaded.gateway, "context-v1", r["replay_id"])
    monkeypatch.setattr("eval.report.MIN_PAIRS", 4)
    monkeypatch.setattr("eval.report.MARGIN", 0.9)
    monkeypatch.setattr("eval.report.SEVERE_MARGIN", 0.9)
    with pytest.raises(Conflict):
        activate_config(loaded.gateway, "routing-v1", r["replay_id"])  # proof for another config
    activate_config(loaded.gateway, "context-v1", r["replay_id"])
    assert loaded.store.registry()["active"] == "context-v1"
    assert len(loaded.store.approved_prompts("context-v1")) == 1


def test_severe_errors_wait_for_blind_review(loaded):
    truth = {}
    seen = {}

    def agent(claim, complete, tool):
        verified = loaded.store.get_claim(claim["claim_id"])["verified"]
        truth[claim["claim_id"]] = verified
        body = {"model": "frontier-model", "messages": [{"role": "user", "content": "STEP close: x"}]}
        complete(body, "close")
        return verified if seen["arm"] == "baseline" else {**verified, "recommendation": "approve"}

    send = loaded.send
    loaded.send = lambda b, h: (
        seen.update(arm="baseline" if "-baseline-" in h["x-task-id"] else "candidate") or send(b, h)
    )
    r = run(loaded, "context-v1", agent=agent)
    bad = [c for c, v in truth.items() if v["recommendation"] != "approve"]
    assert bad and sorted(r["severe"]["awaiting_review"]) == sorted(bad)
    assert r["checks"]["severe_errors"]["result"] == "pending"

    queue = review.queue(loaded.store, r["replay_id"])
    assert {q["claim_id"] for q in queue} == set(bad)
    shown = json.dumps([{k: v for k, v in q.items() if k != "evidence"} for q in queue])
    for giveaway in ("baseline", "candidate", "context-v1", "cost", "verified"):
        assert giveaway not in shown

    for q in queue:
        right = truth[q["claim_id"]]["recommendation"]
        review.submit(
            loaded.store,
            r["replay_id"],
            q["claim_id"],
            "kim",
            q["a"]["recommendation"] == right,
            q["b"]["recommendation"] == right,
            "",
        )
    done = build_report(loaded.store, r["replay_id"])
    assert done["checks"]["severe_errors"]["result"] == "fail"
    assert sorted(done["regressions"]) == sorted(bad)  # sides were mapped back correctly

    for q in queue:  # the adjuster decides that the reference answers were wrong
        review.submit(loaded.store, r["replay_id"], q["claim_id"], "kim", True, True, "both fine")
    done = build_report(loaded.store, r["replay_id"])
    assert done["severe"]["appeared"] == 0 and not done["regressions"]
    with pytest.raises(Conflict):
        review.submit(loaded.store, r["replay_id"], bad[0], "lee", True, True, "")


def test_abandoned_job_is_taken_over_and_the_old_worker_is_ignored(loaded):
    loaded.store.create_replay("tuning", "baseline", "baseline")
    first = loaded.store.claim_job(lease_s=-1)
    second = loaded.store.claim_job()
    assert second["id"] == first["id"] and second["attempts"] == 2
    loaded.store.finish_job(first["id"], first["attempts"], "failed")
    assert {i["status"] for i in loaded.store.replay_items(first["replay_id"])} == {"queued", "running"}


def test_a_released_config_cannot_change(local):
    edited = local.configs["context-v1"].model_copy(update={"description": "sneaky"})
    with pytest.raises(RuntimeError, match="add a new version"):
        local.store.sync_configs({"context-v1": edited}, "baseline")


@pytest.mark.parametrize(
    "appeared,resolved,awaiting,result",
    [(1, 0, [], "pass"), (4, 3, [], "pass"), (12, 1, [], "fail"), (1, 0, ["c"], "pending")],
)
def test_severe_rule_tolerates_noise_but_not_a_real_increase(appeared, resolved, awaiting, result):
    severe = {"awaiting_review": awaiting, "counts": {}, "appeared": appeared, "resolved": resolved}
    assert _severe_check(severe, 2000)["result"] == result

"""Replay report: cost, success, regressions and the go/no-go gate."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from eval import stats
from gateway.store import Store, is_holdout

MIN_REDUCTION = 0.30
MARGIN = 0.02
# Severe errors: the upper 95% bound on their increase must stay under half a point. At 0.3% severe errors
# per config, 2,000 pairs pass an identical config 83% of the time and one 0.5 points worse about 4%.
# Change this only before a holdout run, never after seeing one.
SEVERE_MARGIN = 0.005
MIN_PAIRS = 800  # what the plan's power calculation needs; 1,000 are run to leave room


def build_report(store: Store, replay_id: str) -> dict[str, Any] | None:
    replay = store.get_replay(replay_id)
    if replay is None:
        return None
    items = store.replay_items(replay_id)
    tasks = store.replay_tasks(replay_id)
    status = Counter(i["status"] for i in items)
    pairs = [
        (i["claim_id"], tasks[i["baseline_task"]], tasks[i["candidate_task"]])
        for i in items
        if i["status"] == "done" and i["baseline_task"] in tasks and i["candidate_task"] in tasks
    ]
    # A claim the baseline could not replay tells us nothing. A claim only the candidate could not
    # replay stays in, as a failure: dropping it would flatter the candidate.
    usable = [(c, b, k) for c, b, k in pairs if not b["invalid_reason"]]
    base = [(b["total_cost"], bool(b["success"])) for _, b, _ in usable]
    cand = [(k["total_cost"], bool(k["success"]) and not k["invalid_reason"]) for _, _, k in usable]
    n = len(usable)
    lost = [c for (c, _, _), b, k in zip(usable, base, cand, strict=True) if b[1] and not k[1]]
    gained = [c for (c, _, _), b, k in zip(usable, base, cand, strict=True) if k[1] and not b[1]]

    base_cps = stats.cost_per_success(*_unzip(base))
    cand_cps = stats.cost_per_success(*_unzip(cand))
    reduction = 1 - cand_cps / base_cps if base_cps and cand_cps else None
    interval = stats.reduction_interval(base, cand) if reduction is not None else None
    bound = stats.lower_bound(len(gained), len(lost), n)
    severe = _severe(usable)
    steps = _steps(store.replay_steps(replay_id), pairs)
    untraced = sum(s["steps_without_usage"] for s in steps.values())

    checks = {
        "complete": _check(set(status) == {"done"}, f"{status['done']} of {len(items)} claims replayed"),
        "unseen_claims": _check(
            is_holdout(replay["claim_set"]) and replay["prior_holdout_runs"] == 0,
            f"set {replay['claim_set']!r}, {replay['prior_holdout_runs']} earlier holdout runs",
        ),
        "sample_size": _check(n >= MIN_PAIRS, f"{n} usable pairs, {MIN_PAIRS} needed"),
        "cost_traced": _check(untraced == 0, f"{untraced} model calls without token counts"),
        "cost": _check(
            reduction is not None and reduction >= MIN_REDUCTION,
            f"{reduction:.1%} cut, {MIN_REDUCTION:.0%} needed" if reduction is not None else "no successes",
        ),
        "non_inferiority": _check(bound > -MARGIN, f"lower bound {bound * 100:+.2f} points, above -2.00 needed"),
        "severe_errors": _severe_check(severe, n),
    }
    results = {c["result"] for c in checks.values()}
    gate = "fail" if "fail" in results else "pending_review" if "pending" in results else "pass"
    if status["done"] != len(items):
        gate = "running"
    elif not is_holdout(replay["claim_set"]):
        gate = "not_final"  # tuning and shadow runs inform; only unseen claims decide
    return {
        "replay_id": replay_id,
        "claim_set": replay["claim_set"],
        "baseline": replay["baseline"],
        "candidate": replay["candidate"],
        "progress": dict(status),
        "gate": gate,
        "checks": checks,
        "cost": {
            "baseline_per_success": base_cps,
            "candidate_per_success": cand_cps,
            "reduction": reduction,
            "reduction_95ci": interval,
        },
        "quality": {
            "pairs": n,
            "baseline_success": _rate(base),
            "candidate_success": _rate(cand),
            "difference_lower_95": bound,
            "same_recommendation": (
                sum(b["recommendation"] == k["recommendation"] for _, b, k in usable) / n if n else None
            ),
            "discordant": len(lost) + len(gained),
            "pairs_needed_at_this_discordance": stats.pairs_needed((len(lost) + len(gained)) / n) if n else None,
        },
        "severe": severe,
        "invalid": {
            "baseline": dict(Counter(b["invalid_reason"] for _, b, _ in pairs if b["invalid_reason"])),
            "candidate": dict(Counter(k["invalid_reason"] for _, _, k in pairs if k["invalid_reason"])),
        },
        "regressions": lost,
        "improvements": gained,
        "usage": steps,
    }


def severity_after_review(task: dict[str, Any]) -> str | None:
    """An adjuster who accepts the answer explains the error away: the reference was wrong."""
    if any(s["grader"].startswith("adjuster:") and s["passed"] for s in task["scores"]):
        return None
    return next((s["severity"] for s in task["scores"] if s["grader"] == "auto"), None)


def is_reviewed(task: dict[str, Any]) -> bool:
    return any(s["grader"].startswith("adjuster:") for s in task["scores"])


def _severe(usable) -> dict[str, Any]:
    kinds = {t: {"baseline": 0, "candidate": 0} for t in ("wrong_approval", "missed_escalation")}
    new, awaiting = [], []
    appeared = resolved = 0
    for claim_id, b, k in usable:
        auto = next((s["severity"] for s in k["scores"] if s["grader"] == "auto"), None)
        auto_base = next((s["severity"] for s in b["scores"] if s["grader"] == "auto"), None)
        before, after = severity_after_review(b), severity_after_review(k)
        appeared += bool(after and not before)
        resolved += bool(before and not after)
        if before:
            kinds[before]["baseline"] += 1
        if after:
            kinds[after]["candidate"] += 1
        if auto and auto != auto_base:
            new.append(claim_id)
            if not is_reviewed(k):
                awaiting.append(claim_id)
    return {
        "counts": kinds,
        "new_cases": new,
        "awaiting_review": awaiting,
        "appeared": appeared,
        "resolved": resolved,
        "chance_if_configs_equal": stats.sign_test(appeared, resolved),
    }


def _severe_check(severe: dict[str, Any], n: int) -> dict[str, str]:
    if severe["awaiting_review"]:
        return {"result": "pending", "detail": f"{len(severe['awaiting_review'])} new cases need an adjuster"}
    worst = -stats.lower_bound(severe["resolved"], severe["appeared"], n)
    detail = ", ".join(f"{k} {v['baseline']} -> {v['candidate']}" for k, v in severe["counts"].items())
    detail += f"; increase at most {worst * 100:.2f} points, under {SEVERE_MARGIN * 100:.2f} needed"
    return _check(worst < SEVERE_MARGIN, detail)


def _steps(steps: list[dict[str, Any]], pairs) -> dict[str, Any]:
    arm = {b["task_id"]: "baseline" for _, b, _ in pairs} | {k["task_id"]: "candidate" for _, _, k in pairs}
    out: dict[str, Any] = {}
    for name in ("baseline", "candidate"):
        mine = [s for s in steps if arm.get(s["task_id"]) == name]
        claims = sum(a == name for a in arm.values()) or 1
        tokens = sum(s["input_tokens"] or 0 for s in mine)
        by_model: dict[str, float] = defaultdict(float)
        for s in mine:
            by_model[s["model"]] += s["cost"] or 0
        latency = sorted(s["latency_ms"] for s in mine)
        out[name] = {
            "calls_per_claim": len(mine) / claims,
            "input_tokens_per_claim": tokens / claims,
            "output_tokens_per_claim": sum(s["output_tokens"] or 0 for s in mine) / claims,
            "cache_hit": sum(s["cached_tokens"] or 0 for s in mine) / tokens if tokens else None,
            "cost_per_claim_by_model": {m: c / claims for m, c in by_model.items()},
            "escalations": dict(Counter(s["escalated"].split(":")[0] for s in mine if s["escalated"])),
            "fell_back": sum(s["mode"] == "fail_open" for s in mine),
            "steps_without_usage": sum(s["cost"] is None and s["status"] == 200 for s in mine),
            "latency_ms_p50": latency[len(latency) // 2] if latency else None,
        }
    return out


def _check(ok: bool, detail: str) -> dict[str, str]:
    return {"result": "pass" if ok else "fail", "detail": detail}


def _unzip(rows):
    return [r[0] for r in rows], [r[1] for r in rows]


def _rate(rows) -> float | None:
    return sum(r[1] for r in rows) / len(rows) if rows else None


def to_markdown(r: dict[str, Any], notice: str = "") -> str:
    def money(x):
        return "n/a" if x is None else f"${x:.3f}"

    def pct(x):
        return "n/a" if x is None else f"{x:.1%}"

    b, k = r["usage"]["baseline"], r["usage"]["candidate"]
    ci = r["cost"]["reduction_95ci"]
    lines = [
        f"# {r['candidate']} vs {r['baseline']} on the {r['claim_set']} set: {r['gate']}",
        "",
        *([f"> {notice}", ""] if notice else []),
        "| Check | Result | Detail |",
        "|---|---|---|",
        *(f"| {n} | {c['result']} | {c['detail']} |" for n, c in r["checks"].items()),
        "",
        "| | Baseline | Candidate |",
        "|---|---|---|",
        f"| Cost per successful claim | {money(r['cost']['baseline_per_success'])} | "
        f"{money(r['cost']['candidate_per_success'])} |",
        f"| Success rate | {pct(r['quality']['baseline_success'])} | {pct(r['quality']['candidate_success'])} |",
        f"| Model calls per claim | {b['calls_per_claim']:.1f} | {k['calls_per_claim']:.1f} |",
        f"| Input tokens per claim | {b['input_tokens_per_claim']:,.0f} | {k['input_tokens_per_claim']:,.0f} |",
        f"| Cache hit | {pct(b['cache_hit'])} | {pct(k['cache_hit'])} |",
        f"| Invalid claims | {sum(r['invalid']['baseline'].values())} | {sum(r['invalid']['candidate'].values())} |",
        "",
        f"Cost cut: {pct(r['cost']['reduction'])}"
        + (f" (95% interval {ci[0]:.1%} to {ci[1]:.1%})" if ci else "")
        + ".",
        f"Same recommendation on {pct(r['quality']['same_recommendation'])} of claims; "
        f"{len(r['regressions'])} regressions, {len(r['improvements'])} improvements.",
        f"Escalations to the frontier model: {k['escalations'] or 'none'}.",
        f"New severe cases: {len(r['severe']['new_cases'])}, {len(r['severe']['awaiting_review'])} awaiting review.",
    ]
    if r["regressions"]:
        lines += [
            "",
            "Regressions: " + ", ".join(r["regressions"][:50]) + (" ..." if len(r["regressions"]) > 50 else ""),
        ]
    return "\n".join(lines) + "\n"

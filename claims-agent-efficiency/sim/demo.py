"""Run weeks 1-5 of the plan, then activation, on synthetic claims.

    python -m sim.demo                 # 300 tuning + 2,000 holdout claims, several minutes
    python -m sim.demo --tuning 40 --holdout 100

Reports go to reports/. Claims, models, error rates and adjuster reviews are all simulated.
"""

from __future__ import annotations

import argparse
import multiprocessing
import os
import shutil
import tempfile
import time
from pathlib import Path

from data.import_claims import import_claims
from eval import review
from eval.report import MARGIN, MIN_REDUCTION, build_report, to_markdown
from gateway.app import activate_config
from gateway.settings import ROOT
from gateway.store import Store
from sim.claims import make_claim
from sim.local import Local

FALLBACK = "context-v1"
NOTICE = (
    "Simulated: synthetic claims, invented model error rates, an ideal cache and stand-in adjuster "
    "reviews. This shows that the pipeline works. It is not evidence about any real model or claim."
)


def _work(db_url: str, blob_dir: str) -> None:
    Local(db_url, blob_dir=Path(blob_dir)).drain()


def drain(db_url: str, blob_dir: str, processes: int) -> None:
    ctx = multiprocessing.get_context("spawn")
    ps = [ctx.Process(target=_work, args=(db_url, blob_dir)) for _ in range(processes)]
    for p in ps:
        p.start()
    for p in ps:
        p.join()
        if p.exitcode:
            raise SystemExit("a replay worker crashed")


def simulate_reviews(store: Store, replay_id: str) -> int:
    """Stand in for the adjuster. Synthetic reference answers are right by construction."""
    n = 0
    for item in review.queue(store, replay_id):
        if item["required"]:
            truth = store.get_claim(item["claim_id"])["verified"]
            review.submit(
                store,
                replay_id,
                item["claim_id"],
                "simulated",
                item["a"] == truth,
                item["b"] == truth,
                "simulated review",
            )
            n += 1
    return n


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--tuning", type=int, default=300)
    p.add_argument("--holdout", type=int, default=2000)
    p.add_argument("--seed", type=int, default=1, help="a new seed gives claims no earlier run has seen")
    p.add_argument("--processes", type=int, default=os.cpu_count() or 1)
    p.add_argument("--out", type=Path, default=ROOT / "reports")
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    work = tempfile.mkdtemp(prefix="claims-demo-")
    db_url, blob_dir = f"sqlite:///{work}/demo.db", f"{work}/blobs"
    try:
        run(a, db_url, blob_dir)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run(a: argparse.Namespace, db_url: str, blob_dir: str) -> None:
    local = Local(db_url, blob_dir=Path(blob_dir))
    store = local.store
    print(
        "week 1:",
        import_claims(store, [make_claim(i, a.seed) for i in range(a.tuning + a.holdout)], a.tuning, a.holdout),
    )

    def replay(claim_set: str, version: str) -> dict:
        started = time.monotonic()
        rid = store.create_replay(claim_set, "baseline", version, replay_id=f"demo-{claim_set}-{version}")
        drain(db_url, blob_dir, a.processes)
        reviewed = simulate_reviews(store, rid)
        r = build_report(store, rid)
        (a.out / f"{claim_set}-{version}.md").write_text(to_markdown(r, NOTICE))
        q, c = r["quality"], r["cost"]
        print(
            f"  {version:<11} {claim_set:<9} cut {c['reduction']:6.1%}  success {q['baseline_success']:.1%} -> "
            f"{q['candidate_success']:.1%}  bound {q['difference_lower_95'] * 100:+.2f}  gate {r['gate']}"
            f"  ({reviewed} simulated reviews, {time.monotonic() - started:.0f}s)"
        )
        return r

    print("weeks 2-3: baseline against itself")
    same = replay("tuning", "baseline")["quality"]
    print(
        f"  same recommendation on {same['same_recommendation']:.1%}; at this disagreement the final test "
        f"needs {same['pairs_needed_at_this_discordance']} pairs"
    )

    print("week 4: variants on the tuning set (these inform the choice, they do not decide it)")
    variants = [replay("tuning", v) for v, c in local.configs.items() if c.mode == "optimize"]
    good = [
        r
        for r in variants
        if r["cost"]["reduction"] >= MIN_REDUCTION
        and r["quality"]["candidate_success"] - r["quality"]["baseline_success"] > -MARGIN
    ]
    if not good:
        raise SystemExit("no variant is worth testing on the holdout set")
    best = min(good, key=lambda r: r["cost"]["candidate_per_success"])["candidate"]

    if final_test(replay, local, best, "holdout"):
        return
    if best != FALLBACK:
        # The plan's fallback for a small model that fails the gate. The first holdout set has been
        # seen, so this needs claims nobody has looked at.
        fresh = [make_claim(i, a.seed) for i in range(a.tuning + a.holdout, a.tuning + 2 * a.holdout)]
        import_claims(store, fresh, 0, a.holdout, "holdout-2")
        final_test(replay, local, FALLBACK, "holdout-2")


def final_test(replay, local: Local, version: str, claim_set: str) -> bool:
    print(f"week 5: {version}, once, on unseen claims")
    r = replay(claim_set, version)
    for name, check in r["checks"].items():
        print(f"    {check['result']:<8}{name:<16}{check['detail']}")
    if r["gate"] != "pass":
        print("  gate not passed, so nothing is activated")
        return False
    activate_config(local.gateway, version, r["replay_id"])
    print("  activated:", local.store.registry()["active"])
    return True


if __name__ == "__main__":
    main()

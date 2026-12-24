"""How many GPUs an own model needs: enough for busy minutes, without paying for idle ones.

The daily pattern comes from the last weeks of live work and the volume from the figure on Business results. Calls are
taken to arrive independently of each other within an hour, so a campaign that sends everyone at once is not covered.
Only totals leave this function, so the result can be given to a neocloud as a forecast.
"""

from __future__ import annotations

from collections import Counter
from math import ceil, sqrt
from statistics import NormalDist
from typing import Any

import sqlalchemy as sa

from core.platform import Platform
from core.store import Refused, run, step, task

HOURS = 730  # in a month
QUIET = 0.99  # share of minutes in which a dedicated setup has to keep up on its own


def profile(p: Platform, chosen: list[str]) -> list[float]:
    """Share of a day's calls in each hour (UTC)."""
    from optimize.specialist import _today

    where, _ = _today(p)
    rows = p.store.rows(sa.select(run.c.started_at).join(step, step.c.run_id == run.c.run_id).join(task, task.c.task_id == run.c.task_id)
                        .where(*where, task.c.domain == p.adapter.name, step.c.step_type.in_(chosen)))  # fmt: skip
    if not rows:
        raise Refused("choose at least one step that live tasks go through")
    seen = Counter(r["started_at"].hour for r in rows)
    return [seen[h] / len(rows) for h in range(24)]


def plan(shape: list[float], calls_per_month: float, tokens_per_call: float, gpu_tokens_per_s: float, usd_per_hour: float,
         usd_per_call: float | None) -> dict[str, Any]:  # fmt: skip
    """The GPUs that carry everything, and the cheapest mix of GPUs with a price per token for the rest."""
    unit = NormalDist()
    per_minute = [s * calls_per_month / (HOURS / 24) / 60 for s in shape]
    one = gpu_tokens_per_s * 60 / tokens_per_call  # calls a minute that one GPU can do

    def overflow(gpus: int) -> float:
        """Calls a month that don't fit, from the expected excess over the capacity in each hour's minutes."""
        total = 0.0
        for rate in per_minute:
            if rate:
                z = (gpus * one - rate) / sqrt(rate)
                total += sqrt(rate) * (unit.pdf(z) - z * (1 - unit.cdf(z))) * 60 * HOURS / 24
        return max(0.0, min(calls_per_month, total))

    busy = max(per_minute)
    peak = busy + unit.inv_cdf(QUIET) * sqrt(busy)
    alone = max(1, ceil(peak / one))
    out = {"peak_calls_per_minute": peak, "calls_per_minute_per_gpu": one, "gpus": alone, "gpu_cost": alone * usd_per_hour * HOURS,
           "used": sum(per_minute) / 24 / (alone * one), "mix": None}  # fmt: skip
    if usd_per_call is not None:
        # Past the point where a GPU costs more than all the calls, more of them can't be cheaper.
        most = min(alone, ceil(usd_per_call * calls_per_month / (usd_per_hour * HOURS)))
        options = [
            (n * usd_per_hour * HOURS + (overflow(n) if n else calls_per_month) * usd_per_call, n)
            for n in range(most + 1)
        ]
        cost, n = min(options)
        out["mix"] = {
            "gpus": n,
            "cost": cost,
            "per_token_calls": (overflow(n) if n else calls_per_month) / calls_per_month,
        }
    return out

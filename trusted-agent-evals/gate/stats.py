"""Paired statistics for the release gate."""

from __future__ import annotations

import math
import random
from statistics import NormalDist

Z95 = NormalDist().inv_cdf(0.95)


def _score_z(gained: int, lost: int, n: int, delta: float) -> float:
    """Tango's score statistic for a paired difference of `delta` in success rate."""
    a = 2 * n
    b = -(gained + lost) + (2 * n - gained + lost) * delta
    c = -lost * delta * (1 - delta)
    q = (math.sqrt(max(0.0, b * b - 4 * a * c)) - b) / (2 * a)
    var = n * (2 * q + delta * (1 - delta))
    diff = gained - lost - n * delta
    if var <= 0:
        return math.copysign(math.inf, diff) if diff else 0.0
    return diff / math.sqrt(var)


def lower_bound(gained: int, lost: int, n: int, z: float = Z95) -> float:
    """Lower one-sided bound on (candidate - baseline) success rate.

    gained: only the candidate succeeded; lost: only the baseline did. Tango's interval is used
    because the simple normal one collapses to zero width when the two configs rarely disagree.
    """
    if n == 0:
        return -1.0
    lo, hi = -1.0 + 1e-12, (gained - lost) / n
    for _ in range(100):
        mid = (lo + hi) / 2
        if _score_z(gained, lost, n, mid) > z:
            lo = mid
        else:
            hi = mid
    return lo


def wilson(wins: int, n: int, z: float) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p, zz = wins / n, z * z
    middle, half = p + zz / (2 * n), z * math.sqrt(p * (1 - p) / n + zz / (4 * n * n))
    return (middle - half) / (1 + zz / n), (middle + half) / (1 + zz / n)


def difference(a: int, n: int, b: int, m: int, z: float) -> tuple[float, float]:
    """Newcombe's bounds on a/n - b/m, for two separate groups of tasks."""
    if not n or not m:
        return -1.0, 1.0
    (al, au), (bl, bu), d = wilson(a, n, z), wilson(b, m, z), a / n - b / m
    return (d - math.sqrt((a / n - al) ** 2 + (bu - b / m) ** 2), d + math.sqrt((au - a / n) ** 2 + (b / m - bl) ** 2))


def pairs_needed(discordance: float, margin: float = 0.02, power: float = 0.8) -> int:
    """Pairs for a non-inferiority test when true quality is unchanged."""
    z = Z95 + NormalDist().inv_cdf(power)
    return math.ceil(z * z * discordance / margin**2)


def sign_test(appeared: int, resolved: int) -> float:
    """One-sided chance of at least this many new cases if both configs were equally likely to err."""
    n = appeared + resolved
    return sum(math.comb(n, k) for k in range(appeared, n + 1)) / 2**n


def cost_per_success(costs: list[float], successes: list[bool]) -> float | None:
    wins = sum(successes)
    return sum(costs) / wins if wins else None


def reduction_interval(
    base: list[tuple[float, bool]], cand: list[tuple[float, bool]], reps: int = 2000, seed: int = 0
) -> tuple[float, float] | None:
    """95% bootstrap interval on the cut in cost per success, resampling whole claims."""
    rng, n, out = random.Random(seed), len(base), []
    rows = [(b[0], b[1], c[0], c[1]) for b, c in zip(base, cand, strict=True)]
    for _ in range(reps):
        bc = bs = cc = cs = 0.0
        for r in rng.choices(rows, k=n):
            bc += r[0]
            bs += r[1]
            cc += r[2]
            cs += r[3]
        if bs and cs and bc:
            out.append(1 - (cc / cs) / (bc / bs))
    if not out:
        return None
    out.sort()
    return out[int(0.025 * len(out))], out[min(len(out) - 1, int(0.975 * len(out)))]


def mean_lower_bound(diffs: list[float], z: float = Z95) -> float:
    """Lower one-sided bound on a mean paired difference when tasks were repeated.

    Each value is one task's (candidate - baseline) success rate over its repeats, so repeats of one task
    are not mistaken for independent evidence. The variance never falls below the one Tango's bound
    implies: seeing no disagreement does not prove that there is none.
    """
    n = len(diffs)
    if n == 0:
        return -1.0
    mean = sum(diffs) / n
    seen = sum((d - mean) ** 2 for d in diffs) / max(1, n - 1)
    lo, hi = -1.0, mean
    for _ in range(100):
        mid = (lo + hi) / 2
        var = max(seen, abs(mid) * (1 - abs(mid)))
        if var == 0 or (mean - mid) / math.sqrt(var / n) <= z:
            hi = mid
        else:
            lo = mid
    return lo

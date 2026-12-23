import math
import random

import pytest

from eval import stats
from eval.cost_model import SCENARIOS


def test_cost_model_reproduces_the_plan():
    today, context, routed = SCENARIOS.values()
    assert [round(x, 3) for x in (today, context, routed)] == [0.647, 0.368, 0.209]
    assert round(1 - context / today, 2) == 0.43
    assert round(1 - routed / today, 2) == 0.68


def test_power_matches_the_plan():
    assert 750 < stats.pairs_needed(0.05) <= 800


@pytest.mark.parametrize("gained,lost,n", [(3, 9, 200), (25, 25, 1000), (0, 4, 300), (12, 2, 50)])
def test_lower_bound_against_brute_force_likelihood(gained, lost, n):
    """At the bound, the score statistic built from a numerically fitted null must equal z."""
    delta = stats.lower_bound(gained, lost, n)

    def loglik(q):  # q = P(only baseline succeeds); P(only candidate) = q + delta
        p, rest = q + delta, 1 - 2 * q - delta
        if min(p, q, rest) <= 0:
            return -math.inf
        return gained * math.log(p) + lost * math.log(q) + (n - gained - lost) * math.log(rest)

    lo, hi = max(0, -delta), (1 - delta) / 2
    for _ in range(200):
        a, b = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        lo, hi = (a, hi) if loglik(a) < loglik(b) else (lo, b)
    q = (lo + hi) / 2
    z = (gained - lost - n * delta) / math.sqrt(n * (2 * q + delta - delta**2))
    assert z == pytest.approx(stats.Z95, abs=1e-3)


def test_no_disagreement_still_leaves_uncertainty():
    assert -0.02 < stats.lower_bound(0, 0, 1000) < 0
    assert stats.lower_bound(0, 0, 60) < -0.02


def test_false_pass_rate_is_about_five_percent():
    """A config that is truly 2 points worse should pass about 1 time in 20."""
    rng, passes, runs = random.Random(1), 0, 1500
    for _ in range(runs):
        draws = [rng.random() for _ in range(1000)]
        lost = sum(d < 0.035 for d in draws)
        gained = sum(0.035 <= d < 0.05 for d in draws)
        passes += stats.lower_bound(gained, lost, 1000) > -0.02
    assert 0.03 < passes / runs < 0.07


def test_cost_per_success():
    assert stats.cost_per_success([1, 1, 2], [True, False, True]) == 2
    assert stats.cost_per_success([1], [False]) is None


def test_sign_test():
    assert stats.sign_test(0, 0) == 1
    assert stats.sign_test(5, 0) == pytest.approx(1 / 32)

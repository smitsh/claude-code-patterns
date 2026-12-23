"""The plan's cost model, so its assumptions can be replaced with measured numbers.

python -m eval.cost_model
"""

from __future__ import annotations

from gateway.config import Prices

FRONTIER = Prices(input=3, cached=0.30, output=15)
SMALL = Prices(input=0.40, cached=0.10, output=1.60)
CLAIMS_PER_MONTH = 200_000


def per_claim(
    input_tokens: float,
    hit: float,
    output_tokens: float = 10_000,
    small_share: float = 0.0,
    overhead: float = 0.0,
) -> float:
    cached = input_tokens * hit
    frontier = FRONTIER.cost(input_tokens, cached, output_tokens)
    small = SMALL.cost(input_tokens, cached, output_tokens)
    return ((1 - small_share) * frontier + small_share * small) * (1 + overhead)


SCENARIOS = {
    "Today": per_claim(360_000, 0.60),
    "Context fixes": per_claim(260_000, 0.80),
    "Context fixes + routing": per_claim(260_000, 0.80, small_share=0.60, overhead=0.15),
}


def main() -> None:
    today = SCENARIOS["Today"]
    print(f"{'Scenario':<26}{'Per claim':>10}{'Monthly':>12}{'Cut':>6}")
    for name, cost in SCENARIOS.items():
        print(f"{name:<26}{cost:>10.3f}{cost * CLAIMS_PER_MONTH:>12,.0f}{1 - cost / today:>6.0%}")


if __name__ == "__main__":
    main()

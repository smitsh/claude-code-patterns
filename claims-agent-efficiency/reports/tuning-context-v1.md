# context-v1 vs baseline on the tuning set: not_final

> Simulated: synthetic claims, invented model error rates, an ideal cache and stand-in adjuster reviews. This shows that the pipeline works. It is not evidence about any real model or claim.

| Check | Result | Detail |
|---|---|---|
| complete | pass | 300 of 300 claims replayed |
| unseen_claims | fail | set 'tuning', 0 earlier holdout runs |
| sample_size | fail | 300 usable pairs, 800 needed |
| cost_traced | pass | 0 model calls without token counts |
| cost | pass | 65.9% cut, 30% needed |
| non_inferiority | fail | lower bound -3.38 points, above -2.00 needed |
| severe_errors | fail | wrong_approval 0 -> 1, missed_escalation 0 -> 1; increase at most 1.99 points, under 0.50 needed |

| | Baseline | Candidate |
|---|---|---|
| Cost per successful claim | $0.680 | $0.232 |
| Success rate | 99.0% | 97.7% |
| Model calls per claim | 20.0 | 20.0 |
| Input tokens per claim | 376,678 | 242,291 |
| Cache hit | 59.0% | 98.4% |
| Invalid claims | 0 | 0 |

Cost cut: 65.9% (95% interval 65.2% to 66.6%).
Same recommendation on 96.7% of claims; 7 regressions, 3 improvements.
Escalations to the frontier model: none.
New severe cases: 2, 0 awaiting review.

Regressions: CLM-0100083, CLM-0100467, CLM-0100535, CLM-0101286, CLM-0101387, CLM-0102059, CLM-0102093

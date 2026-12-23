# baseline vs baseline on the tuning set: not_final

> Simulated: synthetic claims, invented model error rates, an ideal cache and stand-in adjuster reviews. This shows that the pipeline works. It is not evidence about any real model or claim.

| Check | Result | Detail |
|---|---|---|
| complete | pass | 300 of 300 claims replayed |
| unseen_claims | fail | set 'tuning', 0 earlier holdout runs |
| sample_size | fail | 300 usable pairs, 800 needed |
| cost_traced | pass | 0 model calls without token counts |
| cost | fail | 1.4% cut, 30% needed |
| non_inferiority | pass | lower bound -0.93 points, above -2.00 needed |
| severe_errors | fail | wrong_approval 1 -> 1, missed_escalation 1 -> 2; an equal config would look this bad 50% of the time |

| | Baseline | Candidate |
|---|---|---|
| Cost per successful claim | $0.697 | $0.687 |
| Success rate | 96.7% | 98.0% |
| Model calls per claim | 20.0 | 20.0 |
| Input tokens per claim | 376,663 | 376,663 |
| Cache hit | 59.0% | 59.0% |
| Invalid claims | 0 | 0 |

Cost cut: 1.4% (95% interval -1.4% to 4.0%).
Same recommendation on 94.7% of claims; 6 regressions, 10 improvements.
Escalations to the frontier model: none.
New severe cases: 3, 0 awaiting review.

Regressions: CLM-0000202, CLM-0000284, CLM-0000509, CLM-0000625, CLM-0000645, CLM-0000694

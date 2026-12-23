# baseline vs baseline on the tuning set: not_final

> Simulated: synthetic claims, invented model error rates, an ideal cache and stand-in adjuster reviews. This shows that the pipeline works. It is not evidence about any real model or claim.

| Check | Result | Detail |
|---|---|---|
| complete | pass | 300 of 300 claims replayed |
| unseen_claims | fail | set 'tuning', 0 earlier holdout runs |
| sample_size | fail | 300 usable pairs, 800 needed |
| cost_traced | pass | 0 model calls without token counts |
| cost | fail | 0.7% cut, 30% needed |
| non_inferiority | pass | lower bound -1.20 points, above -2.00 needed |
| severe_errors | fail | wrong_approval 1 -> 2, missed_escalation 1 -> 0; increase at most 1.41 points, under 0.50 needed |

| | Baseline | Candidate |
|---|---|---|
| Cost per successful claim | $0.690 | $0.685 |
| Success rate | 97.7% | 98.3% |
| Model calls per claim | 20.0 | 20.0 |
| Input tokens per claim | 376,678 | 376,678 |
| Cache hit | 59.0% | 59.0% |
| Invalid claims | 0 | 0 |

Cost cut: 0.7% (95% interval -1.4% to 3.0%).
Same recommendation on 96.3% of claims; 4 regressions, 6 improvements.
Escalations to the frontier model: none.
New severe cases: 2, 0 awaiting review.

Regressions: CLM-0100050, CLM-0100204, CLM-0101072, CLM-0101178

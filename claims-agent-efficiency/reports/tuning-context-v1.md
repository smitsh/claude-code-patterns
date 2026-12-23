# context-v1 vs baseline on the tuning set: not_final

> Simulated: synthetic claims, invented model error rates, an ideal cache and stand-in adjuster reviews. This shows that the pipeline works. It is not evidence about any real model or claim.

| Check | Result | Detail |
|---|---|---|
| complete | pass | 300 of 300 claims replayed |
| unseen_claims | fail | set 'tuning', 0 earlier holdout runs |
| sample_size | fail | 300 usable pairs, 800 needed |
| cost_traced | pass | 0 model calls without token counts |
| cost | pass | 66.5% cut, 30% needed |
| non_inferiority | pass | lower bound -1.49 points, above -2.00 needed |
| severe_errors | pass | wrong_approval 1 -> 1, missed_escalation 2 -> 1; an equal config would look this bad 81% of the time |

| | Baseline | Candidate |
|---|---|---|
| Cost per successful claim | $0.685 | $0.230 |
| Success rate | 98.3% | 98.7% |
| Model calls per claim | 20.0 | 20.0 |
| Input tokens per claim | 376,663 | 242,289 |
| Cache hit | 59.0% | 98.4% |
| Invalid claims | 0 | 0 |

Cost cut: 66.5% (95% interval 65.8% to 67.1%).
Same recommendation on 97.0% of claims; 4 regressions, 5 improvements.
Escalations to the frontier model: none.
New severe cases: 2, 0 awaiting review.

Regressions: CLM-0000015, CLM-0000344, CLM-0000734, CLM-0001268

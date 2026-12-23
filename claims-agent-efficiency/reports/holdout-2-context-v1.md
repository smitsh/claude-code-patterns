# context-v1 vs baseline on the holdout-2 set: fail

> Simulated: synthetic claims, invented model error rates, an ideal cache and stand-in adjuster reviews. This shows that the pipeline works. It is not evidence about any real model or claim.

| Check | Result | Detail |
|---|---|---|
| complete | pass | 1000 of 1000 claims replayed |
| unseen_claims | pass | set 'holdout-2', 0 earlier holdout runs |
| sample_size | pass | 1000 usable pairs, 800 needed |
| cost_traced | pass | 0 model calls without token counts |
| cost | pass | 66.2% cut, 30% needed |
| non_inferiority | pass | lower bound -1.47 points, above -2.00 needed |
| severe_errors | fail | wrong_approval 1 -> 2, missed_escalation 2 -> 2; an equal config would look this bad 50% of the time |

| | Baseline | Candidate |
|---|---|---|
| Cost per successful claim | $0.679 | $0.229 |
| Success rate | 99.1% | 98.5% |
| Model calls per claim | 20.0 | 20.0 |
| Input tokens per claim | 376,648 | 242,292 |
| Cache hit | 59.1% | 98.6% |
| Invalid claims | 0 | 0 |

Cost cut: 66.2% (95% interval 65.9% to 66.5%).
Same recommendation on 97.6% of claims; 15 regressions, 9 improvements.
Escalations to the frontier model: none.
New severe cases: 4, 0 awaiting review.

Regressions: CLM-0001301, CLM-0001550, CLM-0001572, CLM-0001737, CLM-0001755, CLM-0001765, CLM-0001767, CLM-0001839, CLM-0001856, CLM-0001909, CLM-0002005, CLM-0002071, CLM-0002079, CLM-0002099, CLM-0002129

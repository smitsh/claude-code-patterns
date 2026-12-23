# routing-v1 vs baseline on the tuning set: not_final

> Simulated: synthetic claims, invented model error rates, an ideal cache and stand-in adjuster reviews. This shows that the pipeline works. It is not evidence about any real model or claim.

| Check | Result | Detail |
|---|---|---|
| complete | pass | 300 of 300 claims replayed |
| unseen_claims | fail | set 'tuning', 0 earlier holdout runs |
| sample_size | fail | 300 usable pairs, 800 needed |
| cost_traced | pass | 0 model calls without token counts |
| cost | pass | 85.3% cut, 30% needed |
| non_inferiority | fail | lower bound -3.22 points, above -2.00 needed |
| severe_errors | fail | wrong_approval 0 -> 1, missed_escalation 0 -> 0; an equal config would look this bad 50% of the time |

| | Baseline | Candidate |
|---|---|---|
| Cost per successful claim | $0.685 | $0.101 |
| Success rate | 98.3% | 97.3% |
| Model calls per claim | 20.0 | 20.1 |
| Input tokens per claim | 376,663 | 242,593 |
| Cache hit | 59.0% | 97.8% |
| Invalid claims | 0 | 1 |

Cost cut: 85.3% (95% interval 84.7% to 85.8%).
Same recommendation on 96.0% of claims; 8 regressions, 5 improvements.
Escalations to the frontier model: {'missing_fields': 19, 'schema_failure': 12, 'conflicting_facts': 12}.
New severe cases: 1, 0 awaiting review.

Regressions: CLM-0000186, CLM-0000207, CLM-0000464, CLM-0000615, CLM-0000635, CLM-0000856, CLM-0001092, CLM-0001128

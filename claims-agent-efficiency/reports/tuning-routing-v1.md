# routing-v1 vs baseline on the tuning set: not_final

> Simulated: synthetic claims, invented model error rates, an ideal cache and stand-in adjuster reviews. This shows that the pipeline works. It is not evidence about any real model or claim.

| Check | Result | Detail |
|---|---|---|
| complete | pass | 300 of 300 claims replayed |
| unseen_claims | fail | set 'tuning', 0 earlier holdout runs |
| sample_size | fail | 300 usable pairs, 800 needed |
| cost_traced | pass | 0 model calls without token counts |
| cost | pass | 85.1% cut, 30% needed |
| non_inferiority | fail | lower bound -4.85 points, above -2.00 needed |
| severe_errors | fail | wrong_approval 2 -> 2, missed_escalation 1 -> 0; increase at most 1.12 points, under 0.50 needed |

| | Baseline | Candidate |
|---|---|---|
| Cost per successful claim | $0.685 | $0.102 |
| Success rate | 98.3% | 96.0% |
| Model calls per claim | 20.0 | 20.1 |
| Input tokens per claim | 376,678 | 242,954 |
| Cache hit | 59.0% | 97.8% |
| Invalid claims | 0 | 0 |

Cost cut: 85.1% (95% interval 84.6% to 85.7%).
Same recommendation on 94.7% of claims; 12 regressions, 5 improvements.
Escalations to the frontier model: {'conflicting_facts': 15, 'missing_fields': 16, 'schema_failure': 9}.
New severe cases: 2, 0 awaiting review.

Regressions: CLM-0100247, CLM-0100417, CLM-0100516, CLM-0100586, CLM-0100670, CLM-0100841, CLM-0100853, CLM-0101044, CLM-0101236, CLM-0101257, CLM-0101346, CLM-0102106

# routing-v1 vs baseline on the holdout set: fail

> Simulated: synthetic claims, invented model error rates, an ideal cache and stand-in adjuster reviews. This shows that the pipeline works. It is not evidence about any real model or claim.

| Check | Result | Detail |
|---|---|---|
| complete | pass | 1000 of 1000 claims replayed |
| unseen_claims | pass | set 'holdout', 0 earlier holdout runs |
| sample_size | pass | 1000 usable pairs, 800 needed |
| cost_traced | pass | 0 model calls without token counts |
| cost | pass | 85.5% cut, 30% needed |
| non_inferiority | pass | lower bound -1.55 points, above -2.00 needed |
| severe_errors | fail | wrong_approval 2 -> 6, missed_escalation 1 -> 4; an equal config would look this bad 5% of the time |

| | Baseline | Candidate |
|---|---|---|
| Cost per successful claim | $0.688 | $0.100 |
| Success rate | 97.8% | 97.4% |
| Model calls per claim | 20.0 | 20.1 |
| Input tokens per claim | 376,659 | 242,809 |
| Cache hit | 59.1% | 98.1% |
| Invalid claims | 0 | 1 |

Cost cut: 85.5% (95% interval 85.2% to 85.8%).
Same recommendation on 95.8% of claims; 25 regressions, 21 improvements.
Escalations to the frontier model: {'missing_fields': 54, 'conflicting_facts': 50, 'schema_failure': 34}.
New severe cases: 10, 0 awaiting review.

Regressions: CLM-0000006, CLM-0000021, CLM-0000112, CLM-0000373, CLM-0000447, CLM-0000456, CLM-0000472, CLM-0000518, CLM-0000536, CLM-0000585, CLM-0000587, CLM-0000733, CLM-0000770, CLM-0000834, CLM-0000862, CLM-0000945, CLM-0000986, CLM-0001026, CLM-0001038, CLM-0001111, CLM-0001114, CLM-0001123, CLM-0001182, CLM-0001200, CLM-0001297

# context-v1 vs baseline on the holdout set: pass

> Simulated: synthetic claims, invented model error rates, an ideal cache and stand-in adjuster reviews. This shows that the pipeline works. It is not evidence about any real model or claim.

| Check | Result | Detail |
|---|---|---|
| complete | pass | 2000 of 2000 claims replayed |
| unseen_claims | pass | set 'holdout', 0 earlier holdout runs |
| sample_size | pass | 2000 usable pairs, 800 needed |
| cost_traced | pass | 0 model calls without token counts |
| cost | pass | 66.6% cut, 30% needed |
| non_inferiority | pass | lower bound -0.25 points, above -2.00 needed |
| severe_errors | pass | wrong_approval 10 -> 6, missed_escalation 2 -> 5; increase at most 0.36 points, under 0.50 needed |

| | Baseline | Candidate |
|---|---|---|
| Cost per successful claim | $0.687 | $0.229 |
| Success rate | 98.0% | 98.4% |
| Model calls per claim | 20.0 | 20.0 |
| Input tokens per claim | 376,641 | 242,289 |
| Cache hit | 59.1% | 98.6% |
| Invalid claims | 0 | 0 |

Cost cut: 66.6% (95% interval 66.3% to 66.9%).
Same recommendation on 96.5% of claims; 31 regressions, 40 improvements.
Escalations to the frontier model: none.
New severe cases: 11, 0 awaiting review.

Regressions: CLM-0100005, CLM-0100091, CLM-0100275, CLM-0100333, CLM-0100428, CLM-0100491, CLM-0100628, CLM-0100638, CLM-0100684, CLM-0100898, CLM-0100905, CLM-0100998, CLM-0101031, CLM-0101126, CLM-0101409, CLM-0101414, CLM-0101440, CLM-0101467, CLM-0101522, CLM-0101561, CLM-0101675, CLM-0101709, CLM-0101755, CLM-0101809, CLM-0101819, CLM-0101831, CLM-0101878, CLM-0101913, CLM-0101957, CLM-0102076, CLM-0102268

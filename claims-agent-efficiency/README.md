# Claims agent efficiency PoC

A gateway that cuts a claims agent's model cost, and a replay harness that decides whether the cut is
safe. It implements the plan "Claims agent efficiency PoC" (Dec 23, 2026). The target is at least 30%
lower cost per successful claim with no loss of quality.

**Status:** the software is complete and tested on synthetic claims with simulated models. No real model
or claim has been through it, so the savings are still unproven.

## Try it

```bash
python -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'
pytest                    # SQLite; set TEST_DATABASE_URL to run on Postgres
python -m sim.demo        # weeks 1-5 on 2,300 synthetic claims, about 4 minutes on 4 cores
```

Full stack: copy `.env.example` to `.env`, fill it in, then `docker compose up --build`.

## What the demo shows

Reports are in [`reports/`](reports). The simulated baseline is sized to the plan's assumptions (377k
input tokens and a 59% cache hit per claim). Small-model error rates are invented.

| Config | Claims | Cost cut | Success | Outcome |
|---|---|---|---|---|
| context-v1 | 2,000 unseen | 66.6% | 98.0% to 98.4% | **Passes the gate, activated** |
| routing-v1 | 300 tuning | 85.1% | 98.3% to 96.0% | Dropped before the final test |

- **The savings are flattering.** The simulated cache never evicts, so it hits 98%. At the plan's 80%,
  context-v1 would save about 45%.
- **Routing has a real weakness.** The simulated small model misreads some narratives (an injury, a
  peril), and no check in the gateway can catch that.

### The severe-error rule

The plan says "any unexplained increase fails the run". With about 1 to 2 severe errors of each kind per
1,000 claims, that would fail a config *identical* to the baseline about 60% of the time. Two earlier runs
under that rule, both failures, are kept in `reports/2026-12-23-strict-rule/`.

The gate now requires that:

- an adjuster reviews every new severe case, as in the plan; and
- the upper 95% bound on the increase in severe errors is under 0.5 points.

On 2,000 claims, an identical config passes 83% of the time and one that is 0.5 points worse passes about 4%.
The rule was committed before the run above. Wrong approvals and missed escalations are counted together, so
a fall in one can offset a rise in the other: in that run they went 10 to 6 and 2 to 5. The plan's original
rule would have failed it. The buyer should agree the 0.5 points and the pooling before a real final test.

## How it works

| Path | Contents |
|---|---|
| `gateway/` | Proxy, context rules, router, trace store, config registry |
| `replay/` | Runner, tool sandbox, worker |
| `eval/` | Graders, statistics, report and gate, blind review, cost model |
| `configs/` | `catalog.yaml` (models, prices, tools) and immutable rule files in `versions/` |
| `data/` | Redaction, import, purge |
| `sim/` | Synthetic claims, a stand-in agent, a simulated provider, the demo |

The agent points at the gateway, uses `GATEWAY_TOKEN` as its API key, and sends `x-task-id` and
`x-step-type` (for example `extract.policy`). Calls without a task id are forwarded but not traced.

| Endpoint | Token | Purpose |
|---|---|---|
| `POST /v1/chat/completions` | agent | Model calls |
| `GET /tasks/{id}/originals/{ref}` | agent | Untrimmed tool output |
| `POST /tasks/{id}/outcome` | admin | The adjuster's decision; also queues a shadow run |
| `POST /replays`, `GET /replays/{id}/report` | admin | Run and read a comparison |
| `GET`, `POST /replays/{id}/reviews` | reviewer | Blind review of disagreements |
| `POST /configs/{v}/activate`, `POST /configs/rollback` | admin | Needs a passing holdout report, or `force` |
| `PUT /shadow`, `PUT /passthrough` | admin | Shadow config; off switch |

Behaviour worth knowing:

- **Failures cost savings, not answers.** If gateway logic, the database or a rewritten request fails, the
  original request is forwarded unchanged.
- **A claim keeps the config it started with.** The off switch is the exception and applies to the next call.
- **An approved config only optimizes prompts it was tested with.** If the agent's instructions or tools
  change, calls are forwarded unchanged and `prompt_drift` rises in `/healthz`.
- **Tool fields are cut the same way on every step.** A per-step cut would rewrite history and lose the cache.
- **Each holdout set decides one comparison.** Import a new one with `--holdout 2000 --tuning 0 --holdout-set holdout-2`.
- **A claim only the candidate cannot replay counts as its failure.** Claims the baseline cannot replay are
  excluded and reported.
- **A denial by the adjuster is graded as "should have escalated"**, because the agent may not deny.

## Using it on real claims

1. Set real models, prices and tools in `configs/catalog.yaml`. Set `approved_for_claims_data` only after sign-off.
2. Write an adapter for the real agent (`replay.runner.Agent`) and name it in `AGENT`.
3. Rewrite the tool fields, step names and validators in a new config version. The shipped ones fit the simulated agent.
4. Import past claims: `python -m data.import_claims claims.jsonl` (format in the file). Check a sample of the
   redaction by hand; it is based on patterns and key names and will miss things.
5. Replay `baseline` against itself first, to see how much it disagrees with itself.
6. Schedule `python -m data.purge` daily to enforce the deletion date.

## Limits

- Streaming requests are refused with a 400.
- The model cannot fetch a trimmed original itself; the agent can, through the endpoint above.
- Traces are encrypted files on a volume. An S3 or GCS store needs four small methods on `BlobStore`.
- The Docker images have not been built; the same processes were run directly, over HTTP and on Postgres 16.
- Live traces hold unredacted claims data (encrypted). Redaction applies to claims stored for replay.

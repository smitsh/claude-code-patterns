# Trusted agent evals

A prototype that sits between a company's AI agents and their model providers. It records what the agents do, finds
wasted spending, tests cheaper setups on the company's own past work, and lets a change go live only after it has
passed a statistical check and a named person has approved it. It also stops risky actions before they happen and
switches to a proven backup model when a provider goes down.

**All included models, tasks and figures are simulated.** The demo agent has waste planted in it, so its savings say
nothing about what a real agent would save. That takes a replay of your own traffic at your own prices.

## Try it

```bash
pip install -e ".[dev]"
agenteval demo --quick     # about half a minute; leave out --quick for the full 1,000-task test
```

Open the printed address and sign in with one of the printed tokens. Tickets keep arriving. Under **Review** you can
allow or refuse an action while the agent waits. Under **Reliability** you can take a provider down.

| Screen | What it answers |
|---|---|
| Today | What needs a person right now? |
| Business results | What does a solved case cost with people's time included, and does the platform pay for itself? |
| Overview | What do the agents cost, what has been saved, and is quality holding? |
| Savings | Where is money wasted, and which fixes held up when tested? |
| What if | What would another context setup cost, and does it still give right answers? |
| Own models | Which narrow steps could a small model of your own do, and did it hold up? |
| New models | A model appeared or a price changed: is it worth switching, on our own past work? |
| Models | Which model should each step use, and on what evidence? |
| Vendors | Could we leave a provider? Does a vendor's agent meet the agreed terms? |
| Reliability | What happens when a provider fails, and did quality hold? |
| Releases | What was tested, what passed, who approved it? |
| Review | Which actions wait for a person? |
| Worth a look | Which tasks do support, sales or monitoring systems flag? |
| Rulebook | What does our written policy forbid, and what would those rules have stopped? |
| Invented cases | What happens in rare cases that have not come up yet? |
| Rubrics | Which rules does the AI judge follow, and which past work do they come from? |
| Connections | Which other systems supply outcomes, hints, policies and traces? |
| Evidence | What can we hand to an auditor? |
| Traces, Audit log | What exactly happened, and who looked at it? |

## Connect an existing agent

Two settings and no code change, for agents that use OpenAI's Chat Completions or Responses API, or Anthropic's Messages API:

```bash
OPENAI_BASE_URL=https://your-gateway/v1      OPENAI_API_KEY=<gateway token>
ANTHROPIC_BASE_URL=https://your-gateway      ANTHROPIC_API_KEY=<gateway token>
```

The official OpenAI, Anthropic and OpenAI Agents SDKs are tested against it, streaming included. Settings that can't be
carried over are dropped and named in the `x-gateway-ignored` header. `previous_response_id` and tools that the provider
runs itself are refused.

Optional headers: `x-agent-id` (your registry's id), `x-task-id`, `x-external-id`, `x-step-type`. Without them the gateway works out which
calls belong together. Send verified results to `POST /v1/outcomes` as they become known; they grade live traffic and
make past tasks usable for tests. `agenteval otel` sends spans, without content, to an OpenTelemetry collector.

### LangGraph, Deep Agents and other frameworks

Point the framework's model at the gateway. Nothing else changes:

```python
model = ChatOpenAI(model="your-model", base_url="https://your-gateway/v1", api_key=GATEWAY_TOKEN)
agent = create_deep_agent(model=model, subagents=[...])  # or create_agent(model, tools)
```

`tests/test_frameworks.py` runs both frameworks for real against the simulated model, with streaming and with two
sub-agents at the same time. A sub-agent is linked to the agent that called it by the text it was handed. Its cost counts
towards that task, and guards check its actions too. If your framework's hand-over tool isn't called `task`, name it
under `delegates` in `domain.yaml`.

Limits: a main agent and its sub-agents are replayed separately, not as one team. A replay of the main agent is marked
invalid if it words a hand-over differently from the recording. The Claude Agent SDK uses the Messages API, but has not been
tested here.

Describe your domain in a `domain.yaml` (tools, decisions, severe errors, guards, personal fields) and your models in a
`catalog.yaml`. See `adapters/demo` and `configs/demo`; `adapters/claims` runs an agent from its own code instead.

## From waste to release

```bash
agenteval dataset freeze test --kind test --limit 1000
agenteval dataset freeze dev
agenteval run --dataset dev --config as-is
agenteval suggest --dataset dev --test --out suggested      # each fix alone, then combined
agenteval run --dataset test --config as-is
agenteval run --dataset test --config suggested/fix-combined.yaml
agenteval gate --baseline RUN --candidate RUN --policy policies/noisy-agent.yaml
agenteval approve DECISION --by "Name"
agenteval rollback
```

The command is `agenteval` because `eval` is built into every shell.

- **Replays touch nothing real.** Tool calls are answered from the recording. A read that was never recorded ends the
  run, and a write is only noted down.
- **A test set is used once per change.** Suggestions, what-if tests and rubrics never read it.
- **Two policies are included.** `default.yaml` allows no new severe error at all. An agent that makes rare random
  errors can fail that against an identical copy of itself, so `noisy-agent.yaml` limits the rise to 0.5 points instead.
  The demo uses the second. Which one is acceptable is your decision.

**After approval it moves gradually.** A release starts with a small share of new tasks and grows only while success and
severe errors hold (`policies/rollout.yaml`); otherwise it steps back by itself. A task keeps the setup it began with.

**Routine fixes need nobody to ask.** Once a day the worker looks for waste, tests the fixes and leaves the result for a
person. It does so again when the agent's prompt changes and the approved fix no longer applies.

### Does it pay for itself?

Every replay, judge call, training run and fee is charged against what was saved, under Business results or with
`agenteval worth`. A test that nobody asked for is refused if its cost can't be earned back within `max_payback_days`
(90, in `policies/ops.yaml`), or if it exceeds `MODEL_DAY_BUDGET`. At low volume, testing can cost more than it saves,
and the screen says so.

### New models, leaving a provider, accepting a vendor

```bash
agenteval model-day --model NEW                # also runs by itself when the catalog changes
agenteval leave provider-a --to other-model    # may cost more; quality has to hold
agenteval accept vendor-agent                  # fixed terms, from policies/acceptance.yaml
```

The terms are fixed when the test is asked for. If the test set is too small to prove them, nothing is spent.

### Models of your own, at a neocloud

Under **Own models**, or with `agenteval specialist`: pick narrow steps that are answered alike, export their verified and
redacted examples, train a small open model at a cloud listed in `NEOCLOUDS`, prove it on tasks it never saw, and move over
gradually with today's model as backup. The screen compares prices per token with dedicated GPUs, and works out how many
GPUs your daily pattern needs. Clouds with OpenAI-style file and fine-tuning endpoints are driven directly; for others, set
`api: manual`, take the file there yourself and register the result. **Check that the terms of the model that wrote the
examples allow training on them.** Only a simulated cloud has been used so far.

### What-if analysis

The estimate rewrites recorded calls as the gateway would and prices them, with no model call. It assumes that the
agent takes the same steps, and says nothing about right or wrong answers. The test then replays development tasks.
In the demo, using the small model for everything looks about 93% cheaper, and the replay blocks it because success
falls from 99.8% to 82%. The estimates match the replays closely there partly because both use a simple cache model;
real providers' caches are less predictable, so the screen shows how well the method reproduces the actual bill.

### Rubrics from past work

`agenteval rubric draft --model MODEL --by NAME`, or the Rubrics screen, drafts grading rules from redacted finished
tasks. It reads cases first where a person overruled the agent. Each rule cites the tasks behind it, and rules with
too little support are set aside for a person to judge. Then:

1. A person edits and approves the rubric. The model it is sent to must be cleared for customer data.
2. `agenteval rubric labels ID --out labels.jsonl` writes answers from *other* tasks for two experts to label.
3. `agenteval calibrate-judge labels.jsonl` needs 100 labels, 90% agreement and no missed severe error. It refuses
   tasks that the rubric was written from.

The judge (`JUDGE_MODEL`) only grades tasks without a verified outcome. Until step 3 passes, it grades nothing.

### Rulebook from policy, invented cases

Paste a policy, and a model turns it into exact rules and points for the judge. Each rule is tried on past work, and none
counts until someone approves it. **Invented cases** are variations on real ones; a person confirms the right answer
before a case is used.

## Connections

29 services in seven groups (support and CRM, BI, product analytics, monitoring, payments, agent traces, policy documents),
plus SQL and webhooks. They supply verified outcomes, hints, policies and past traces, and alerts can go to Datadog, Splunk, New Relic, PagerDuty and Slack.
Only the *names* of the variables that hold secrets are stored. The connectors were built from the services' documented
APIs and tested against stand-ins, **not against live accounts**.

## Sensitive data

- Personal data is replaced with stable placeholders before anything is stored, and stored content is encrypted.
- Records expire after `RETENTION_DAYS` (90); `agenteval purge` deletes them.
- Executives see totals only. Opening a trace, revealing details, approving and refusing are logged with a name.
- Only models marked `approved_for_customer_data` can be called, backups included.
- One deployment serves one customer. `agenteval customer NAME --domain D --gateway-port P --console-port Q` writes the next one,
  with its own database, storage, keys and network.
- People can sign in with the company's identity provider (OpenID Connect): see `console/sso.py` for `OIDC_CONFIG`.

**What this does not cover yet:** redaction works from patterns and field names and will miss things, so check a sample
with `agenteval sample` before relying on it. The gateway redacts what it *stores*; your provider still receives the
prompt as the agent sent it. There are no customer-managed keys, and there
has been no outside security review. Single sign-on has been tested against a simulated identity provider only.

## Failover

List backups in the catalog, each on another provider. A backup gets traffic only if it is cleared for customer data and
has passed the gate on your tasks. After three failures a model is skipped for 30 seconds, then tried with one call. A
stream can move to the backup until its first words have been sent, not after.

Traffic moves to a backup at a pace that starts low and doubles every ten seconds, within the backup's limits, so an outage
doesn't become a burst that takes the backup down too. Calls wait up to `MAX_WAIT_S`; urgent ones (`x-priority: high`)
go first. In a sudden outage some calls are refused rather than sent all at once.

## Run it

```bash
cp .env.example .env                                          # fill in the three secrets
agenteval user "Ana Example" approver                          # prints a token, and an entry for users.yaml
docker compose up --build
```

Put a TLS proxy in front. The Docker files have **not** been built or run yet: no Docker was available when they were
written. Without Docker, set the variables of `core/platform.py` and run `agenteval serve gateway`, `agenteval serve
console` and `agenteval worker`.

## Tests

```bash
pytest                                                                  # SQLite
TEST_DATABASE_URL=postgresql+psycopg://user@host/empty_db pytest        # drops all tables in that database
```

## Speed

Measured on one 4-core machine that also ran Postgres, the load generator and a provider that answers in 200 ms:

| Calls a second | Gateway processes | Median | 95th percentile |
|---|---|---|---|
| 50 | none (direct) | 203 ms | 204 ms |
| 50 | 1 | 210 ms | 215 ms |
| 100 | 1 | too many: about 84 a second were answered, with waits of 2 s | |
| 100 | 2 (`--processes 2`) | 225 ms | 276 ms |

These were short runs with short conversations. Set `GATEWAY_REPLICAS` if you run more gateways, so that they share the providers' limits.

## Known limits

- Everything has run on simulated models only. No real provider, neocloud, identity provider or connected service was called.
- An action waiting for a person keeps the agent's request open, and occupies a server thread.
- Failover state is kept per gateway process.
- New versions create missing tables but don't change existing ones, so an upgrade that alters a table needs a migration.

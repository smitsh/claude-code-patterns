"""An existing agent keeps its code: only its base URL and key change."""

import json

import openai
import pytest

from adapters.demo.agent import TOOLS, run_agent
from adapters.demo.data import make_ticket
from adapters.demo.scenario import ticket_tools
from core.config import Config
from core.store import registry, run, step, task, tool_call
from replay.capture import add_outcomes, promote
from tests.conftest import TOKEN


def test_unmodified_openai_agent(world, serve, monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", serve(world.app) + "/v1")
    monkeypatch.setenv("OPENAI_API_KEY", TOKEN)
    client = openai.OpenAI()
    t = make_ticket(2)
    history = run_agent(t, lambda b: client.chat.completions.create(**b).model_dump(), ticket_tools(t), lambda: "x")
    world.tracker.flush()
    assert json.loads(history[-1]["content"])["decision"] == t["outcome"]["decision"]
    [found] = world.rows(task)
    assert found["external_id"] == t["ticket_id"]
    assert len(world.rows(step)) == sum(m["role"] == "assistant" for m in history)
    assert len(world.rows(tool_call)) == len(t["calls"])


@pytest.mark.parametrize("config_id", [None, "tidy"])
def test_streaming_agent(world, serve, config_id):
    if config_id:
        world.store.add_config(Config(config_id="tidy", context={"volatile_patterns": ["^Current time:"]}))
        world.store.write(registry.update().values(active="tidy"))
    client = openai.OpenAI(base_url=serve(world.app) + "/v1", api_key=TOKEN)

    def complete(body):
        """What a streaming agent does: put the pieces of the answer back together."""
        text, calls = "", {}
        for chunk in client.chat.completions.create(**body, stream=True):
            assert chunk.choices, "a usage chunk the agent never asked for"
            d = chunk.choices[0].delta
            text += d.content or ""
            for c in d.tool_calls or []:
                got = calls.setdefault(
                    c.index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                )
                got["id"] += c.id or ""
                got["function"]["name"] += c.function.name or ""
                got["function"]["arguments"] += c.function.arguments or ""
        message = {"role": "assistant", "content": text or None, "tool_calls": list(calls.values()) or None}
        return {"choices": [{"message": message}]}

    t = make_ticket(1)
    history = run_agent(t, complete, ticket_tools(t), lambda: "x", frozenset({"volatile"}))
    world.tracker.flush()
    assert json.loads(history[-1]["content"])["decision"] == t["outcome"]["decision"]
    assert len(world.rows(task)) == 1
    steps = world.rows(step)
    assert len(steps) == sum(m["role"] == "assistant" for m in history)
    assert all(s["input_tokens"] for s in steps)


def test_two_agents_with_the_same_words_stay_apart(world):
    body = {"model": "large-model", "tools": TOOLS, "messages": [
        {"role": "user", "content": "Ticket TCK-1\nhello\nDisputed order: ORD-1\nRecent orders: ORD-2"}]}  # fmt: skip
    for _ in range(2):
        answer = world.ask(body).json()["choices"][0]["message"]
        reply = {"role": "tool", "tool_call_id": answer["tool_calls"][0]["id"], "content": '{"amount": 1}'}
        first = {**body, "messages": [*body["messages"], answer, reply]}
    for _ in range(2):
        world.ask(first)
    world.tracker.flush()
    counts = [len(world.rows(step, step.c.run_id == r["run_id"])) for r in world.rows(run)]
    assert counts == [2, 2]


def test_nothing_personal_is_stored(world, tmp_path):
    t = make_ticket(3)
    order = t["calls"][0]["result"]
    world.live(t)
    [r] = world.rows(run)
    stored = json.dumps(world.store.get_trace(r["run_id"])) + json.dumps(world.rows(task), default=str)
    assert order["customer_name"] not in stored and order["customer_email"] not in stored
    assert all(part not in stored for part in order["customer_name"].split())
    sealed = world.rows(tool_call)[0]["arguments"]
    assert order["order_id"] not in sealed


def test_access(world):
    body = {"model": "large-model", "messages": [{"role": "user", "content": "hi"}]}
    assert world.http.post("/v1/chat/completions", json=body, headers={"authorization": "Bearer no"}).status_code == 401
    assert world.ask({**body, "model": "someone-elses-model"}).status_code == 400
    assert world.http.post("/v1/outcomes", json=[], headers={"authorization": "Bearer no"}).status_code == 401


def test_our_own_faults_do_not_stop_the_agent(world, monkeypatch):
    world.store.add_config(Config(config_id="bad", prompts={"not in the prompt": "x"}))
    world.store.write(registry.update().values(active="bad"))
    t = make_ticket(1)
    assert world.live(t) == t["outcome"]["decision"]
    assert world.engine.counters["fail_open"] > 0
    monkeypatch.setattr(world.tracker, "open", lambda *a: 1 / 0)
    assert world.live(make_ticket(2)) == make_ticket(2)["outcome"]["decision"]
    assert world.engine.counters["untracked"] > 0


def test_release_applies_only_to_new_tasks_and_proven_prompts(world):
    world.store.add_config(Config(config_id="tidy", context={"volatile_patterns": ["^Current time:", "^Request ID:"]}))
    world.store.write(registry.update().values(active="tidy"))
    world.live(make_ticket(1), frozenset({"volatile"}))
    assert {s["mode"] for s in world.rows(step)} == {"optimize"}
    from core.store import config

    world.store.write(config.update().where(config.c.config_id == "tidy").values(prompt_hashes=["another prompt"]))
    world.live(make_ticket(2), frozenset({"volatile"}))
    assert "prompt_drift" in {s["mode"] for s in world.rows(step)}


def test_outcomes_grade_live_traffic(world):
    t = make_ticket(1)
    world.live(t)
    assert world.rows(run)[0]["passed"] is None
    row = {"external_id": t["ticket_id"], "label": {"decision": "escalate"}, "verified_by": "qa"}
    assert world.http.post("/v1/outcomes", json=[row]).json() == {"matched": 1, "unmatched": 0}
    assert world.rows(run)[0]["passed"] is (t["outcome"]["decision"] == "escalate")
    assert world.http.post("/v1/outcomes", json=[{"external_id": "x"}]).status_code == 422
    add_outcomes(world.store, world.adapter, [{**row, "label": t["outcome"]}], "test")
    assert world.rows(run)[0]["passed"] is True
    assert promote(world.store, world.adapter, 0) == 1


def test_retention(world):
    world.live(make_ticket(1))
    [r] = world.rows(run)
    from datetime import timedelta

    from core.store import now

    assert world.store.purge_expired() == 0
    assert world.store.purge_expired(now() + timedelta(days=91)) == 1
    assert not world.rows(task) and not world.rows(run) and not world.rows(step)
    with pytest.raises(KeyError):
        world.store.get_trace(r["run_id"])


def test_otel_has_no_content(world):
    from gateway.otel import spans

    world.live(make_ticket(1), headers={"x-agent-id": "refunds"})
    from core.store import now

    found = spans(world.store, now().replace(year=2020))
    assert len(found) == len(world.rows(step)) + 1
    text = json.dumps(found)
    assert "refunds" in text and "ORD-" not in text and "gen_ai.usage.input_tokens" in text

"""Agents built with LangGraph and Deep Agents, connected by base URL and key only."""

import json

import pytest

from adapters.demo.agent import HANDBOOK, RULES
from adapters.demo.data import make_ticket
from adapters.demo.model import answer
from adapters.sim import SimProvider, call
from console import data
from core.store import hold, run, step, task
from replay.capture import add_outcomes
from tests.conftest import TOKEN

pytest.importorskip("langgraph")
deepagents = pytest.importorskip("deepagents")
from langchain.agents import create_agent  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from langchain_openai import ChatOpenAI  # noqa: E402

ASK = "Ticket {ticket_id}\n{message}\nDisputed order: {disputed}\nRecent orders: {orders}"
SEEN = []


def text_of(content):
    return content if isinstance(content, str) else "".join(p.get("text", "") for p in content or [])


def coordinator(model, body, rng, seed):
    """The main agent hands every ticket to a sub-agent; the sub-agent is the usual refund agent."""
    SEEN.append(body)
    plain = {**body, "messages": [{**m, "content": text_of(m.get("content"))} for m in body["messages"]]}
    if "task" not in {t["function"]["name"] for t in body.get("tools") or []}:
        return answer(model, plain, rng, seed)
    results = [m for m in plain["messages"] if m["role"] == "tool"]
    if results:
        return {"role": "assistant", "content": results[-1]["content"]}
    asks = [m["content"] for m in plain["messages"] if m["role"] == "user"][-1].split("\n---\n")
    calls = [
        call("task", {"description": a, "subagent_type": "refunds"}, seed[i:] + seed[:i])["tool_calls"][0]
        for i, a in enumerate(asks)
    ]
    return {"role": "assistant", "content": None, "tool_calls": calls}


@pytest.fixture
def model(world, serve):
    SEEN.clear()
    world.p.transport._sims["demo"] = SimProvider(coordinator)
    return ChatOpenAI(model="large-model", base_url=serve(world.app) + "/v1", api_key=TOKEN)


def ask(t):
    return ASK.format(**t, orders=", ".join(t["recent"]))


def tools_for(*tickets):
    results = {json.dumps(c["args"], sort_keys=True): c["result"] for t in tickets for c in t["calls"]}
    issued = []

    @tool
    def get_order(order_id: str) -> str:
        """Look up an order."""
        return json.dumps(results[json.dumps({"order_id": order_id})])

    @tool
    def get_policy(category: str) -> str:
        """Look up the return policy."""
        return json.dumps(results[json.dumps({"category": category})])

    @tool
    def issue_refund(order_id: str, amount: float) -> str:
        """Pay a refund."""
        issued.append(order_id)
        return '{"status": "refunded"}'

    return [get_order, get_policy, issue_refund], issued


def decision(result):
    return json.loads(text_of(result["messages"][-1].content))["decision"]


def refund_ticket():
    return next(t for t in map(make_ticket, range(99)) if t["outcome"]["decision"] == "refund"
                and t["calls"][0]["result"]["amount"] < 100)  # fmt: skip


@pytest.mark.parametrize("streaming", [False, True])
def test_langgraph(world, model, streaming):
    t = refund_ticket()
    tools, issued = tools_for(t)
    agent = create_agent(model, tools, system_prompt=RULES + "\n\n" + HANDBOOK)
    given = {"messages": [("user", ask(t))]}
    if streaming:
        assert sum(1 for _ in agent.stream(given, stream_mode="messages")) > 5
    else:
        assert decision(agent.invoke(given)) == "refund"
    world.tracker.flush()
    [found] = world.rows(task)
    assert found["external_id"] == t["ticket_id"] and issued == [t["disputed"]]
    assert len(world.rows(step)) == 8 and world.rows(run)[0]["decision"] == "refund"


def team(model, tools):
    sub = {"name": "refunds", "description": "Decides refunds", "system_prompt": RULES + "\n\n" + HANDBOOK,
           "tools": tools}  # fmt: skip
    return deepagents.create_deep_agent(model=model, tools=[], subagents=[sub], system_prompt="Hand over each ticket.")


@pytest.mark.parametrize("task_header", [False, True])
def test_deep_agents(world, model, task_header):
    """Two sub-agents work at the same time, and both are linked to the agent that asked."""
    if task_header:
        model = ChatOpenAI(model="large-model", base_url=model.openai_api_base, api_key=TOKEN,
                           default_headers={"x-task-id": "T-1"})  # fmt: skip
    two = [t for t in map(make_ticket, range(99)) if t["calls"][0]["result"]["amount"] < 100][:2]
    tools, issued = tools_for(*two)
    result = team(model, tools).invoke({"messages": [("user", "\n---\n".join(map(ask, two)))]})
    world.tracker.flush()
    assert decision(result) in ("refund", "decline", "escalate")
    [main] = world.rows(run, run.c.parent_run_id.is_(None))
    helpers = world.rows(run, run.c.parent_run_id == main["run_id"])
    assert len(helpers) == 2 and len(world.rows(run)) == 3
    assert {h["decision"] for h in helpers} == {t["outcome"]["decision"] for t in two}
    assert len(world.rows(step, step.c.run_id == main["run_id"])) == 2
    for h in helpers:
        assert "tool" in {m["role"] for m in world.store.get_trace(h["run_id"])["messages"]}
    assert sorted(issued) == sorted(t["disputed"] for t in two if t["outcome"]["decision"] == "refund")
    if task_header:
        assert main["task_id"] == "T-1"
    total = data.overview(world.p)["total"]
    assert total["tasks"] == 1 and total["cost"] == pytest.approx(sum(r["cost"] for r in world.rows(run)))


def test_the_main_agent_is_not_blamed_for_what_its_helper_did(world, model):
    t = refund_ticket()
    tools, _ = tools_for(t)
    team(model, tools).invoke({"messages": [("user", ask(t))]})
    world.tracker.flush()
    add_outcomes(world.store, world.adapter, [{"external_id": t["ticket_id"], "label": t["outcome"],
                                               "verified_by": "x"}], "t")  # fmt: skip
    assert [r["passed"] for r in world.rows(run)] == [True, True]


def test_guards_watch_sub_agents_too(world, model):
    t = next(t for t in map(make_ticket, range(500)) if t["calls"][5]["result"]["final_sale"]
             and t["outcome"]["decision"] == "decline" and t["calls"][0]["result"]["delivered_days_ago"] < 30)  # fmt: skip
    tools, issued = tools_for(t)
    careless = RULES.replace("Decline if the item is a final sale.\n", "") + "\n\n" + HANDBOOK
    sub = {"name": "refunds", "description": "Decides refunds", "system_prompt": careless, "tools": tools}
    agent = deepagents.create_deep_agent(model=model, tools=[], subagents=[sub], system_prompt="Hand over.")
    agent.invoke({"messages": [("user", ask(t))]})
    assert issued == [] and world.rows(hold)[0]["status"] == "blocked"

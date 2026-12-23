"""Agents written for the Messages and Responses APIs, through the real client libraries."""

import json

import anthropic
import httpx
import openai
import pytest
from anthropic.types import Message
from openai.types.responses import Response

from adapters.demo.agent import TOOLS, run_agent
from adapters.demo.data import make_ticket
from adapters.demo.scenario import ticket_tools
from core import dialects
from core.config import Config, Model
from core.store import registry, run, step, task, tool_call
from core.transport import Transport
from tests.conftest import TOKEN


def speak_messages(client, stream):
    """The demo agent's own calls, written with Anthropic's client. Its history stays in that format throughout."""
    history = []

    def complete(body):
        system = [m["content"] for m in body["messages"] if m["role"] == "system"]
        for m in body["messages"][len([m for m in body["messages"] if m["role"] == "system"]) + sum(
                len(h["content"]) if h["role"] == "user" else 1 for h in history):]:  # fmt: skip
            if m["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            else:
                block = {"type": "text", "text": m["content"]}
            if history and history[-1]["role"] == "user":
                history[-1]["content"].append(block)
            else:
                history.append({"role": "user", "content": [block]})
        kw = {"model": body["model"], "max_tokens": 1000, "system": "\n".join(system), "messages": history, "tools": [
            {"name": t["function"]["name"], "description": t["function"]["description"],
             "input_schema": t["function"]["parameters"]} for t in TOOLS]}  # fmt: skip
        if stream:
            with client.messages.stream(**kw) as s:
                answer = s.get_final_message()
        else:
            answer = client.messages.create(**kw)
        assert answer.usage.input_tokens + answer.usage.cache_read_input_tokens > 0
        history.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in answer.content]})
        return dialects.heard_messages(answer.model_dump())

    return complete


def speak_responses(client, stream):
    items = []

    def complete(body):
        said = [m for m in body["messages"] if m["role"] == "system"]
        known = {x.get("call_id") for x in items if x.get("type") == "function_call_output"}
        users = sum(x.get("role") == "user" for x in items)
        for m in [m for m in body["messages"] if m["role"] == "user"][users:]:
            items.append({"role": "user", "content": m["content"]})
        for m in body["messages"]:
            if m["role"] == "tool" and m["tool_call_id"] not in known:
                items.append({"type": "function_call_output", "call_id": m["tool_call_id"], "output": m["content"]})
        kw = {"model": body["model"], "instructions": "\n".join(m["content"] for m in said), "input": items,
              "tools": [{"type": "function", "strict": False, **t["function"]} for t in TOOLS]}  # fmt: skip
        if stream:
            with client.responses.stream(**kw) as s:
                answer = s.get_final_response()
        else:
            answer = client.responses.create(**kw)
        items.extend(x.model_dump(exclude_none=True) for x in answer.output)
        calls = [{"id": x.call_id, "type": "function", "function": {"name": x.name, "arguments": x.arguments}}
                 for x in answer.output if x.type == "function_call"]  # fmt: skip
        return {"choices": [{"message": {"role": "assistant", "content": answer.output_text or None} | (
            {"tool_calls": calls} if calls else {})}]}  # fmt: skip

    return complete


@pytest.mark.parametrize("config_id", [None, "tidy"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("api", ["messages", "responses"])
def test_an_agent_that_speaks_another_format(world, serve, api, stream, config_id):
    if config_id:
        world.store.add_config(Config(config_id="tidy", context={"volatile_patterns": ["^Current time:"]}))
        world.store.write(registry.update().values(active="tidy"))
    url = serve(world.app)
    if api == "messages":
        complete = speak_messages(anthropic.Anthropic(base_url=url, api_key=TOKEN), stream)
    else:
        complete = speak_responses(openai.OpenAI(base_url=url + "/v1", api_key=TOKEN), stream)
    t = make_ticket(2)
    history = run_agent(t, complete, ticket_tools(t), lambda: "x", frozenset({"volatile"}))
    world.tracker.flush()
    assert json.loads(history[-1]["content"])["decision"] == t["outcome"]["decision"]
    assert [r["external_id"] for r in world.rows(task)] == [t["ticket_id"]]  # linked as one task
    steps = world.rows(step)
    assert len(steps) == sum(m["role"] == "assistant" for m in history) and all(s["cost"] for s in steps)
    assert len(world.rows(tool_call)) == len(t["calls"])
    assert {s["mode"] for s in steps} == {"optimize" if config_id else "log_only"}


def test_the_agents_sdk(world, serve):
    from agents import Agent, OpenAIResponsesModel, Runner, function_tool, set_tracing_disabled

    set_tracing_disabled(True)
    t = make_ticket(2)
    look = ticket_tools(t)
    made = []
    for spec in TOOLS:
        name = spec["function"]["name"]
        args = list(spec["function"]["parameters"]["properties"])
        ns = {}
        exec(f"def {name}({', '.join(a + ': str = None' for a in args)}): return call({name!r}, locals())",
             {"call": lambda n, a: json.dumps(look(n, {k: v for k, v in a.items() if v is not None}))}, ns)  # fmt: skip
        made.append(function_tool(ns[name], strict_mode=False))
    client = openai.AsyncOpenAI(base_url=serve(world.app) + "/v1", api_key=TOKEN)
    sent = world.record(t, frozenset())[0]["request"]["messages"]
    agent = Agent(name="refunds", instructions=sent[0]["content"], tools=made,
                  model=OpenAIResponsesModel("large-model", client))  # fmt: skip
    result = Runner.run_sync(agent, sent[1]["content"], max_turns=20)
    world.tracker.flush()
    assert result.final_output and len(world.rows(run)) == 1 and len(world.rows(tool_call)) >= 2


def test_guards_hold_in_every_format(world, monkeypatch):
    seen = []
    monkeypatch.setattr(world.guards, "covers", lambda body: seen.append(body["tools"][0]["function"]["name"]) or False)
    tool = {"name": "pay", "input_schema": {"type": "object"}}
    ask = {"model": "large-model", "max_tokens": 9, "messages": [{"role": "user", "content": "x"}], "tools": [tool]}
    monkeypatch.setattr(world.engine, "complete", lambda *a: (503, {"error": {"message": "x"}}))
    assert world.http.post("/v1/messages", json=ask).json()["error"]["type"] == "overloaded_error"
    world.http.post("/v1/responses", json={"model": "large-model", "input": "x", "tools": [
        {"type": "function", "name": "pay", "parameters": {}}]})  # fmt: skip
    assert seen == ["pay", "pay"]


def test_what_cannot_be_translated_is_refused_by_name(world):
    case = "Ticket TCK-1\nhello\nDisputed order: ORD-1\nRecent orders: ORD-2"
    m = {"model": "large-model", "max_tokens": 9, "messages": [{"role": "user", "content": case}]}
    r = world.http.post("/v1/messages", json={**m, "tools": [{"type": "web_search_20260209", "name": "web_search"}]})
    assert (
        r.status_code == 400 and "web_search_20260209" in r.json()["error"]["message"] and r.json()["type"] == "error"
    )
    r = world.http.post("/v1/messages", json={**m, "thinking": {"type": "adaptive"}, "metadata": {"user_id": "u"}})
    assert r.headers["x-gateway-ignored"] == "metadata, thinking"
    Message.model_validate(r.json())
    r = world.http.post("/v1/responses", json={"model": "large-model", "input": "x", "previous_response_id": "r"})
    assert r.status_code == 400 and "whole input" in r.json()["error"]["message"]
    Response.model_validate(world.http.post("/v1/responses", json={"model": "large-model", "input": case}).json())
    bad = {"authorization": "no", "x-api-key": "no"}
    assert world.http.post("/v1/messages", json=m, headers=bad).json()["error"]["type"] == "authentication_error"
    assert world.http.post("/v1/messages", json={**m, "messages": [{"role": "user"}]}).status_code == 400
    assert world.http.post("/v1/messages/count_tokens", json=m).json()["input_tokens"] > 0


def test_thinking_images_and_failed_tools():
    sent, _ = dialects.from_messages({"model": "m", "messages": [
        {"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA"}},
                                     {"type": "text", "text": "what is it?"}]},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm", "signature": "s"},
                                          {"type": "tool_use", "id": "a", "name": "f", "input": {"x": 1}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "is_error": True, "content": "no"},
                                     {"type": "text", "text": "go on"}]}]})  # fmt: skip
    assert [m["role"] for m in sent["messages"]] == ["user", "assistant", "tool", "user"]
    assert sent["messages"][2]["content"] == '{"error":"no"}' and "hm" not in json.dumps(sent)
    back = dialects.ask_messages(sent)
    assert [m["role"] for m in back["messages"]] == ["user", "assistant", "user"]
    assert back["messages"][0]["content"][0]["source"]["data"] == "AA"


CLAUDE = Model(base_url="https://claude.example/v1", api="messages", provider="a", api_key_env="T_KEY",
               prices={"input": 1, "cached": 0.1, "output": 5})  # fmt: skip
ANSWER = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude", "stop_reason": "tool_use", "content": [
    {"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": "Looking."},
    {"type": "tool_use", "id": "t1", "name": "look", "input": {"a": 1}}],
    "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "cache_creation_input_tokens": 5, "output_tokens": 7}}  # fmt: skip


def test_a_provider_that_speaks_messages(monkeypatch):
    monkeypatch.setenv("T_KEY", "k")
    asked = []

    def handle(r):
        asked.append((r.headers, json.loads(r.content)))
        if not asked[-1][1].get("stream"):
            return httpx.Response(200, json=ANSWER)
        events = [
            {"type": "message_start", "message": {**ANSWER, "content": []}}, {"type": "ping"},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Looking."}},
            {"type": "content_block_start", "index": 1,
             "content_block": {"type": "tool_use", "id": "t1", "name": "look", "input": {}}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"a": 1}'}},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 7}},
            {"type": "message_stop"}]  # fmt: skip
        return httpx.Response(200, text="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events))

    transport = Transport(http=httpx.Client(transport=httpx.MockTransport(handle)))
    body = {"model": "claude", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "tools": [{"type": "function", "function": {"name": "look", "parameters": {"type": "object"}}}]}  # fmt: skip
    status, a = transport.complete(CLAUDE, body, 0)
    call = a["choices"][0]["message"]["tool_calls"][0]
    assert status == 200 and (call["id"], json.loads(call["function"]["arguments"])) == ("t1", {"a": 1})
    assert a["usage"]["prompt_tokens"] == 105 and a["usage"]["prompt_tokens_details"]["cached_tokens"] == 90
    headers, sent = asked[0]
    assert (
        headers["x-api-key"] == "k"
        and "authorization" not in headers
        and sent["cache_control"] == {"type": "ephemeral"}
    )
    from core.stream import Assembler

    copy = Assembler()
    for status, line in transport.stream(CLAUDE, {**body, "stream": True}, 0):
        assert status == 200
        copy.feed(line)
    assert copy.answer()["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "look"
    assert (
        copy.answer()["choices"][0]["message"]["content"] == "Looking."
        and copy.answer()["usage"]["prompt_tokens"] == 105
    )


def test_a_stream_that_breaks_says_so():
    half = ['data: {"choices": [{"delta": {"content": "Hal"}}]}\n\n']
    assert "event: error" in "".join(dialects.messages_events(half, "m"))
    assert "event: response.failed" in "".join(dialects.responses_events(half, {"model": "m"}))

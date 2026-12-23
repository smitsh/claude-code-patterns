"""Anthropic's Messages API and OpenAI's Responses API, translated to and from chat completions.

Everything inside works on one format, so guards, traces, tests and savings are the same for every agent. What cannot
be translated without changing what the agent asked for is refused by name. What only tunes the provider is left out,
and named in the x-gateway-ignored header.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterable, Iterator
from typing import Any


class Unsupported(Exception):
    """This request can't be translated faithfully."""


FINISH = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens", "content_filter": "refusal"}
STOPPED = {"end_turn": "stop", "tool_use": "tool_calls", "max_tokens": "length", "refusal": "content_filter"}
MAX_TOKENS = 16_000  # Messages wants a limit; chat completions doesn't


def _dump(x: Any) -> str:
    return json.dumps(x, separators=(",", ":"), ensure_ascii=False)


def _text(content: Any, what: str) -> str:
    if content is None or isinstance(content, str):
        return content or ""
    for b in content:
        if b.get("type") not in ("text", "input_text", "output_text", "refusal"):
            raise Unsupported(f"{b.get('type')} in {what} is not supported")
    return "\n".join(b.get("text") or b.get("refusal") or "" for b in content)


def _parts(blocks: list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    """User content: a plain string if it is all text, because every provider takes that."""
    out = []
    for b in blocks:
        kind = b.get("type")
        if kind in ("text", "input_text"):
            out.append({"type": "text", "text": b["text"]})
        elif kind == "image":
            s = b["source"]
            if s["type"] not in ("url", "base64"):
                raise Unsupported(f"an image given as {s['type']} is not supported")
            url = s["url"] if s["type"] == "url" else f"data:{s['media_type']};base64,{s['data']}"
            out.append({"type": "image_url", "image_url": {"url": url}})
        elif kind == "input_image" and b.get("image_url"):
            out.append({"type": "image_url", "image_url": {"url": b["image_url"]}})
        else:
            raise Unsupported(f"{kind} in a message is not supported")
    if all(p["type"] == "text" for p in out):
        return "\n".join(p["text"] for p in out)
    return out


def _call(id_: str, name: str, arguments: str) -> dict[str, Any]:
    return {"id": id_, "type": "function", "function": {"name": name, "arguments": arguments}}


def _schema(fmt: dict[str, Any]) -> dict[str, Any]:
    given = {k: fmt[k] for k in ("name", "schema", "strict") if fmt.get(k) is not None}
    return {"type": "json_schema", "json_schema": {"name": "answer", **given}}


# -- an agent that speaks Messages --------------------------------------------------------------

MESSAGES_KEYS = {"model", "messages", "system", "tools", "tool_choice", "max_tokens", "stop_sequences", "stream",
                 "temperature", "top_p", "output_config"}  # fmt: skip


def from_messages(body: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """A Messages request as chat completions, and the names of what was left out."""
    if body.get("container") or body.get("mcp_servers"):
        raise Unsupported(
            "containers and MCP servers run by the provider are not supported: guards could not see their actions"
        )
    messages: list[dict[str, Any]] = []
    if system := _text(body.get("system"), "the system prompt"):
        messages.append({"role": "system", "content": system})
    for m in body.get("messages") or []:
        blocks = [{"type": "text", "text": m["content"]}] if isinstance(m["content"], str) else m["content"]
        if m["role"] == "assistant":
            messages.append(_assistant(blocks))
            continue
        if m["role"] == "system":
            messages.append({"role": "system", "content": _text(blocks, "a system message")})
            continue
        for b in blocks:
            if b["type"] == "tool_result":
                text = _text(b.get("content"), "a tool result")
                messages.append({"role": "tool", "tool_call_id": b["tool_use_id"],
                                 "content": _dump({"error": text}) if b.get("is_error") else text})  # fmt: skip
        if rest := [b for b in blocks if b["type"] != "tool_result"]:
            messages.append({"role": "user", "content": _parts(rest)})
    out = {"model": body.get("model"), "messages": messages}
    if tools := body.get("tools"):
        for t in tools:
            if t.get("type", "custom") != "custom":
                raise Unsupported(
                    f"the provider's own tool {t['type']} is not supported: guards could not see its actions"
                )
        out["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                                          "parameters": t["input_schema"]}} for t in tools]  # fmt: skip
    if choice := body.get("tool_choice"):
        named = {"type": "function", "function": {"name": choice.get("name")}}
        out["tool_choice"] = {"auto": "auto", "any": "required", "none": "none", "tool": named}[choice["type"]]
        if choice.get("disable_parallel_tool_use"):
            out["parallel_tool_calls"] = False
    config = body.get("output_config") or {}
    if config.get("effort"):
        out["reasoning_effort"] = config["effort"]
    if config.get("format"):
        out["response_format"] = _schema(config["format"])
    for ours, theirs in (
        ("max_tokens", "max_tokens"),
        ("temperature", "temperature"),
        ("top_p", "top_p"),
        ("stop", "stop_sequences"),
    ):
        if body.get(theirs) is not None:
            out[ours] = body[theirs]
    return _streamed(out, body), sorted(k for k in set(body) - MESSAGES_KEYS if body[k] is not None)


def _assistant(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"role": "assistant", "content": None}
    calls = []
    for b in blocks:
        if b["type"] == "text":
            out["content"] = (out["content"] or "") + b["text"]
        elif b["type"] == "tool_use":
            calls.append(_call(b["id"], b["name"], _dump(b["input"])))
        elif b["type"] not in ("thinking", "redacted_thinking"):  # its own notes, which only its provider can read
            raise Unsupported(f"{b['type']} in an answer is not supported")
    return out | ({"tool_calls": calls} if calls else {})


def _streamed(out: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    return out | ({"stream": True, "stream_options": {"include_usage": True}} if body.get("stream") else {})


def _object(text: str) -> dict[str, Any]:
    try:
        found = json.loads(text or "{}")
        return found if isinstance(found, dict) else {}
    except ValueError:
        return {}


def _spent(usage: dict[str, Any] | None) -> tuple[int, int, int]:
    """(fresh input, cached input, output)"""
    u = usage or {}
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    return max(0, (u.get("prompt_tokens") or 0) - cached), cached, u.get("completion_tokens") or 0


def _messages_usage(usage: dict[str, Any] | None) -> dict[str, int]:
    fresh, cached, out = _spent(usage)
    return {
        "input_tokens": fresh,
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": 0,
        "output_tokens": out,
    }


def to_messages(answer: dict[str, Any], model: str) -> dict[str, Any]:
    choice = answer["choices"][0]
    m, content = choice["message"], []
    if m.get("content"):
        content.append({"type": "text", "text": m["content"]})
    for c in m.get("tool_calls") or []:
        content.append({"type": "tool_use", "id": c["id"], "name": c["function"]["name"],
                        "input": _object(c["function"]["arguments"])})  # fmt: skip
    reason = "tool_use" if m.get("tool_calls") else FINISH.get(choice.get("finish_reason"), "end_turn")
    return {"id": f"msg_{uuid.uuid4().hex}", "type": "message", "role": "assistant", "content": content,
            "model": answer.get("model") or model, "stop_reason": reason,
            "stop_sequence": None, "usage": _messages_usage(answer.get("usage"))}  # fmt: skip


ERRORS = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error", 404: "not_found_error",
          413: "request_too_large", 429: "rate_limit_error", 503: "overloaded_error"}  # fmt: skip


def messages_error(status: int, message: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": ERRORS.get(status, "api_error"), "message": message}}


def _chunks(lines: Iterable[str]) -> Iterator[dict[str, Any] | None]:
    """Parsed chunks; None once the stream says it is done."""
    for line in lines:
        text = line.strip().removeprefix("data:").strip()
        if text == "[DONE]":
            yield None
        elif line.startswith("data:") and text:
            try:
                yield json.loads(text)
            except ValueError:
                yield {"error": {"message": "the provider's answer could not be read"}}


def messages_events(lines: Iterable[str], model: str) -> Iterator[str]:
    """Chat completion chunks as Messages events, one by one as they arrive."""

    def event(kind: str, **data: Any) -> str:
        return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n"

    index, open_, finish, usage, calls, ended = -1, None, "stop", None, False, False
    yield event("message_start", message={
        "id": f"msg_{uuid.uuid4().hex}", "type": "message", "role": "assistant", "model": model, "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": _messages_usage(None)})  # fmt: skip
    for chunk in _chunks(lines):
        if chunk is None:
            ended = True
            break
        if chunk.get("error"):
            yield event("error", error={"type": "api_error", "message": _why(chunk)})
            return
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices") or []:
            finish, delta = choice.get("finish_reason") or finish, choice.get("delta") or {}
            if delta.get("content"):
                if open_ != "text":
                    if open_ is not None:
                        yield event("content_block_stop", index=index)
                    index, open_ = index + 1, "text"
                    yield event("content_block_start", index=index, content_block={"type": "text", "text": ""})
                yield event("content_block_delta", index=index, delta={"type": "text_delta", "text": delta["content"]})
            for c in delta.get("tool_calls") or []:
                calls, fn = True, c.get("function") or {}
                if open_ != c["index"]:
                    if open_ is not None:
                        yield event("content_block_stop", index=index)
                    index, open_ = index + 1, c["index"]
                    yield event("content_block_start", index=index,
                                content_block={"type": "tool_use", "id": c.get("id"), "name": fn.get("name"),
                                               "input": {}})  # fmt: skip
                if fn.get("arguments"):
                    yield event("content_block_delta", index=index,
                                delta={"type": "input_json_delta", "partial_json": fn["arguments"]})  # fmt: skip
    if not ended:
        yield event("error", error={"type": "api_error", "message": "stream interrupted"})
        return
    if open_ is not None:
        yield event("content_block_stop", index=index)
    reason = "tool_use" if calls else FINISH.get(finish, "end_turn")
    yield event("message_delta", delta={"stop_reason": reason, "stop_sequence": None}, usage=_messages_usage(usage))
    yield event("message_stop")


def _why(body: Any) -> str:
    e = body.get("error") if isinstance(body, dict) else None
    return str(e.get("message") if isinstance(e, dict) else e or "the model provider failed")


# -- an agent that speaks Responses -------------------------------------------------------------

RESPONSES_KEYS = {"model", "input", "instructions", "tools", "tool_choice", "parallel_tool_calls", "max_output_tokens",
                  "temperature", "top_p", "reasoning", "text", "stream", "prompt_cache_key"}  # fmt: skip


def from_responses(body: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    for k in ("previous_response_id", "conversation", "prompt", "background"):
        if body.get(k):
            raise Unsupported(f"{k} relies on a conversation kept by the provider; send the whole input with each call")
    messages: list[dict[str, Any]] = []
    if body.get("instructions"):
        messages.append({"role": "system", "content": body["instructions"]})
    items = body.get("input") or []
    for x in [{"role": "user", "content": items}] if isinstance(items, str) else items:
        kind = x.get("type", "message")
        last = messages[-1] if messages and messages[-1]["role"] == "assistant" else None
        if kind == "message" and x["role"] == "assistant":
            messages.append({"role": "assistant", "content": _text(x["content"], "an answer")})
        elif kind == "message":
            role = "system" if x["role"] == "developer" else x["role"]
            content = x["content"] if isinstance(x["content"], str) else _parts(x["content"])
            messages.append({"role": role, "content": content})
        elif kind == "function_call":
            if last is None:
                messages.append(last := {"role": "assistant", "content": None})
            last.setdefault("tool_calls", []).append(_call(x["call_id"], x["name"], x["arguments"]))
        elif kind == "function_call_output":
            messages.append(
                {"role": "tool", "tool_call_id": x["call_id"], "content": _text(x["output"], "a tool result")}
            )
        elif kind != "reasoning":  # its own notes, which only its provider can read
            raise Unsupported(f"{kind} in the input is not supported")
    out: dict[str, Any] = {"model": body.get("model"), "messages": messages}
    if tools := body.get("tools"):
        for t in tools:
            if t["type"] != "function":
                raise Unsupported(
                    f"the provider's own tool {t['type']} is not supported: guards could not see its actions"
                )
        out["tools"] = [{"type": "function", "function": {k: t[k] for k in ("name", "description", "parameters", "strict")
                                                          if t.get(k) is not None}} for t in tools]  # fmt: skip
    choice = body.get("tool_choice")
    if isinstance(choice, str):
        out["tool_choice"] = choice
    elif choice:
        if choice.get("type") != "function":
            raise Unsupported(f"tool_choice {choice.get('type')} is not supported")
        out["tool_choice"] = {"type": "function", "function": {"name": choice["name"]}}
    fmt = (body.get("text") or {}).get("format") or {}
    if fmt.get("type") == "json_schema":
        out["response_format"] = _schema(fmt)
    elif fmt.get("type") == "json_object":
        out["response_format"] = {"type": "json_object"}
    if effort := (body.get("reasoning") or {}).get("effort"):
        out["reasoning_effort"] = effort
    for ours, theirs in (("max_completion_tokens", "max_output_tokens"), ("temperature", "temperature"), ("top_p", "top_p"),
                         ("parallel_tool_calls", "parallel_tool_calls"), ("prompt_cache_key", "prompt_cache_key")):  # fmt: skip
        if body.get(theirs) is not None:
            out[ours] = body[theirs]
    return _streamed(out, body), sorted(k for k in set(body) - RESPONSES_KEYS if body[k] not in (None, False, [], {}))


def _said(text: str, id_: str) -> dict[str, Any]:
    return {"type": "message", "id": id_, "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}  # fmt: skip


def _asked(c: dict[str, Any], id_: str) -> dict[str, Any]:
    return {"type": "function_call", "id": id_, "call_id": c["id"], "name": c["function"]["name"],
            "arguments": c["function"]["arguments"], "status": "completed"}  # fmt: skip


def _response(id_: str, body: dict[str, Any], model: str, output: list[Any], usage: dict[str, Any] | None, finish: str | None,
              status: str = "completed") -> dict[str, Any]:  # fmt: skip
    fresh, cached, out = _spent(usage)
    cut = {"length": "max_output_tokens", "content_filter": "content_filter"}.get(finish or "")
    return {"id": id_, "object": "response", "created_at": int(time.time()), "model": model, "output": output, "error": None,
            "status": "incomplete" if cut else status, "incomplete_details": {"reason": cut} if cut else None,
            "instructions": body.get("instructions"), "metadata": body.get("metadata") or {}, "tools": body.get("tools") or [],
            "tool_choice": body.get("tool_choice") or "auto", "parallel_tool_calls": body.get("parallel_tool_calls") is not False,
            "temperature": body.get("temperature"), "top_p": body.get("top_p"), "store": False,
            "usage": usage and {"input_tokens": fresh + cached, 
                                "input_tokens_details": {"cached_tokens": cached, "cache_write_tokens": 0},
                                "output_tokens": out, "output_tokens_details": {"reasoning_tokens": 0},
                                "total_tokens": fresh + cached + out}}  # fmt: skip


def to_responses(answer: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    choice = answer["choices"][0]
    m, id_ = choice["message"], uuid.uuid4().hex
    output = [_said(m["content"], f"msg_{id_}")] if m.get("content") else []
    output += [_asked(c, f"fc_{id_}_{i}") for i, c in enumerate(m.get("tool_calls") or [])]
    return _response(
        f"resp_{id_}",
        body,
        answer.get("model") or body["model"],
        output,
        answer.get("usage"),
        choice.get("finish_reason"),
    )


def responses_error(status: int, message: str) -> dict[str, Any]:
    return {"error": {"message": message, "type": ERRORS.get(status, "server_error"), "code": None, "param": None}}


def responses_events(lines: Iterable[str], body: dict[str, Any]) -> Iterator[str]:
    base, n = uuid.uuid4().hex, 0
    id_, output, finish, usage, ended = f"resp_{base}", [], "stop", None, False
    open_: dict[str, Any] | None = None  # the item being written: {key, item}

    def event(kind: str, **data: Any) -> str:
        nonlocal n
        n += 1
        return f"event: {kind}\ndata: {json.dumps({'type': kind, 'sequence_number': n - 1, **data})}\n\n"

    def close() -> Iterator[str]:
        nonlocal open_
        if open_ is None:
            return
        item, at = open_["item"], {"output_index": len(output), "item_id": open_["item"]["id"]}
        item["status"], open_ = "completed", None
        if item["type"] == "message":
            part = item["content"][0]
            yield event("response.output_text.done", **at, content_index=0, text=part["text"], logprobs=[])
            yield event("response.content_part.done", **at, content_index=0, part=part)
        else:
            yield event("response.function_call_arguments.done", **at, arguments=item["arguments"], name=item["name"])
        yield event("response.output_item.done", output_index=len(output), item=item)
        output.append(item)

    begun = _response(id_, body, body["model"], [], None, None, "in_progress")
    yield event("response.created", response=begun)
    yield event("response.in_progress", response=begun)
    failed = None
    for chunk in _chunks(lines):
        if chunk is None:
            ended = True
            break
        if chunk.get("error"):
            failed = _why(chunk)
            break
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices") or []:
            finish, delta = choice.get("finish_reason") or finish, choice.get("delta") or {}
            if delta.get("content"):
                if open_ is None or open_["key"] != "text":
                    yield from close()
                    item = _said("", f"msg_{base}_{len(output)}")
                    open_ = {"key": "text", "item": item}
                    at = {"output_index": len(output), "item_id": item["id"]}
                    yield event("response.output_item.added", output_index=len(output),
                                item={**item, "status": "in_progress", "content": []})  # fmt: skip
                    yield event("response.content_part.added", **at, content_index=0, part=item["content"][0])
                open_["item"]["content"][0]["text"] += delta["content"]
                yield event("response.output_text.delta", **at, content_index=0, delta=delta["content"], logprobs=[])
            for c in delta.get("tool_calls") or []:
                fn = c.get("function") or {}
                if open_ is None or open_["key"] != c["index"]:
                    yield from close()
                    item = _asked(_call(c.get("id"), fn.get("name"), ""), f"fc_{base}_{len(output)}")
                    open_ = {"key": c["index"], "item": item}
                    at = {"output_index": len(output), "item_id": item["id"]}
                    yield event(
                        "response.output_item.added", output_index=len(output), item={**item, "status": "in_progress"}
                    )
                if fn.get("arguments"):
                    open_["item"]["arguments"] += fn["arguments"]
                    yield event("response.function_call_arguments.delta", **at, delta=fn["arguments"])
    if failed or not ended:
        whole = _response(id_, body, body["model"], output, usage, None, "failed")
        whole["error"] = {"code": "server_error", "message": failed or "stream interrupted"}
        yield event("response.failed", response=whole)
        return
    yield from close()
    whole = _response(id_, body, body["model"], output, usage, finish)
    yield event("response.incomplete" if whole["status"] == "incomplete" else "response.completed", response=whole)


# -- a provider that speaks Messages ------------------------------------------------------------


def ask_messages(body: dict[str, Any]) -> dict[str, Any]:
    """A chat completions request for a Claude model. Its prompt cache only works through its own API."""
    system, messages = [], []

    def add(role: str, blocks: list[dict[str, Any]]) -> None:
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"] += blocks
        elif blocks:
            messages.append({"role": role, "content": blocks})

    for m in body["messages"]:
        content = m.get("content")
        if m["role"] in ("system", "developer"):
            system.append({"type": "text", "text": _text(content, "the system prompt")})
        elif m["role"] == "tool":
            add(
                "user",
                [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": _text(content, "a tool result")}],
            )
        elif m["role"] == "assistant":
            blocks = [{"type": "text", "text": t}] if (t := _text(content, "an answer").rstrip()) else []
            add("assistant", blocks + [{"type": "tool_use", "id": c["id"], "name": c["function"]["name"],
                                        "input": _object(c["function"]["arguments"])} for c in m.get("tool_calls") or []])  # fmt: skip
        else:
            add(
                "user",
                [{"type": "text", "text": content}]
                if isinstance(content, str)
                else [_their_part(p) for p in content or []],
            )
    out: dict[str, Any] = {"model": body["model"], "messages": messages, "cache_control": {"type": "ephemeral"},
                           "max_tokens": body.get("max_completion_tokens") or body.get("max_tokens") or MAX_TOKENS}  # fmt: skip
    if system:
        out["system"] = system
    if tools := body.get("tools"):
        out["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                         "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
                        for t in tools]  # fmt: skip
        choice = body.get("tool_choice") or "auto"
        kind = {"auto": "auto", "required": "any", "none": "none"}
        out["tool_choice"] = (
            {"type": kind[choice]} if isinstance(choice, str) else {"type": "tool", "name": choice["function"]["name"]}
        )
        if body.get("parallel_tool_calls") is False and out["tool_choice"]["type"] != "none":
            out["tool_choice"]["disable_parallel_tool_use"] = True
    if body.get("stop"):
        out["stop_sequences"] = [body["stop"]] if isinstance(body["stop"], str) else body["stop"]
    config = {"effort": body["reasoning_effort"]} if body.get("reasoning_effort") else {}
    if (fmt := body.get("response_format") or {}).get("type") == "json_schema":
        config["format"] = {"type": "json_schema", "schema": fmt["json_schema"]["schema"]}
    if config:
        out["output_config"] = config
    return out | ({"stream": True} if body.get("stream") else {})  # temperature and top_p: newer models refuse them


def _their_part(p: dict[str, Any]) -> dict[str, Any]:
    if p["type"] == "text":
        return {"type": "text", "text": p["text"]}
    if p["type"] != "image_url":
        raise Unsupported(f"{p['type']} in a message is not supported")
    url = p["image_url"]["url"]
    if url.startswith("data:"):
        kind, data = url[5:].split(";base64,", 1)
        return {"type": "image", "source": {"type": "base64", "media_type": kind, "data": data}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def _chat_usage(u: dict[str, Any]) -> dict[str, Any]:
    cached = u.get("cache_read_input_tokens") or 0
    total = (u.get("input_tokens") or 0) + cached + (u.get("cache_creation_input_tokens") or 0)
    out = u.get("output_tokens") or 0
    return {"prompt_tokens": total, "completion_tokens": out, "total_tokens": total + out,
            "prompt_tokens_details": {"cached_tokens": cached}}  # fmt: skip


def heard_messages(answer: dict[str, Any]) -> dict[str, Any]:
    """A Messages answer as chat completions."""
    m = _assistant(answer["content"])
    return {"id": answer["id"], "object": "chat.completion", "created": int(time.time()), "model": answer["model"],
            "choices": [{"index": 0, "message": m, "finish_reason": STOPPED.get(answer.get("stop_reason"), "stop")}],
            "usage": _chat_usage(answer["usage"])}  # fmt: skip


def heard_events(lines: Iterable[str]) -> Iterator[str]:
    """Messages events as chat completion chunks."""
    head: dict[str, Any] = {"object": "chat.completion.chunk", "created": int(time.time())}
    usage: dict[str, Any] = {}
    calls: dict[int, int] = {}

    def chunk(delta: dict[str, Any], finish: str | None = None) -> str:
        return "data: " + json.dumps({**head, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

    for line in lines:
        if not line.startswith("data:"):
            continue
        e = json.loads(line[5:])
        kind = e["type"]
        if kind == "message_start":
            head |= {"id": e["message"]["id"], "model": e["message"]["model"]}
            usage |= e["message"].get("usage") or {}
            yield chunk({"role": "assistant"})
        elif kind == "content_block_start" and e["content_block"]["type"] == "tool_use":
            calls[e["index"]] = len(calls)
            b = e["content_block"]
            yield chunk({"tool_calls": [{"index": calls[e["index"]], **_call(b["id"], b["name"], "")}]})
        elif kind == "content_block_delta" and e["delta"]["type"] == "text_delta":
            yield chunk({"content": e["delta"]["text"]})
        elif kind == "content_block_delta" and e["delta"]["type"] == "input_json_delta":
            yield chunk(
                {"tool_calls": [{"index": calls[e["index"]], "function": {"arguments": e["delta"]["partial_json"]}}]}
            )
        elif kind == "message_delta":
            usage |= {k: v for k, v in (e.get("usage") or {}).items() if v is not None}
            yield chunk({}, STOPPED.get(e["delta"].get("stop_reason"), "stop"))
        elif kind == "error":
            yield "data: " + json.dumps({"error": e["error"]})
            return
        elif kind == "message_stop":
            yield "data: " + json.dumps({**head, "choices": [], "usage": _chat_usage(usage)})
            yield "data: [DONE]"

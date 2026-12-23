"""A simulated neocloud: it takes training files, trains, and serves the result, over the usual HTTP API.

The training is real, if tiny. It learns from the uploaded file alone which tool comes next and where each argument was
copied from. So too few examples, or a step that needs judgment, give a model that is wrong, and the release gate has
something to catch. How well it does says nothing about a real open model.
"""

from __future__ import annotations

import hmac
import json
import re
import threading
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Annotated, Any

from fastapi import Body, FastAPI, Header, HTTPException, Request

ID = re.compile(r"\b[A-Z][A-Z0-9]*-[\w-]*\d\w*")


def _loads(x: Any) -> Any:
    try:
        return json.loads(x)
    except (TypeError, ValueError):
        return x


def _leaves(x: Any, path: str = ""):
    if isinstance(x, dict):
        for k, v in x.items():
            yield from _leaves(v, f"{path}.{k}" if path else k)
    elif not isinstance(x, list):
        yield path, x


def _view(messages: list[dict[str, Any]]) -> tuple[list[str], dict[str, Any]]:
    """(tools called so far, every value that an argument could be copied from)"""
    asked = "\n".join(m["content"] for m in messages if m["role"] == "user" and isinstance(m.get("content"), str))
    values: dict[str, Any] = {f"id:{i}": x for i, x in enumerate(dict.fromkeys(ID.findall(asked)))}
    for line in asked.splitlines():
        label, sep, rest = line.partition(": ")
        if sep and len(label) < 40:
            values.setdefault(f"line:{label}", rest.strip())
    called, seen = [], Counter()
    names = {c["id"]: c["function"]["name"] for m in messages for c in m.get("tool_calls") or []}
    for m in messages:
        if m["role"] == "tool":
            tool = names.get(m["tool_call_id"], "?")
            called.append(tool)
            for path, v in _leaves(_loads(m["content"])):
                values[f"result:{tool}:{seen[tool]}:{path}"] = v
            seen[tool] += 1
    return called, values


def _keys(called: list[str], values: dict[str, Any]) -> list[str]:
    """From the most to the least particular."""
    ids = sum(k.startswith("id:") for k in values)
    return [json.dumps([called, ids]), json.dumps([called]), json.dumps([called[-1:], "last"])]


def train(rows: list[dict[str, Any]]) -> dict[str, Any]:
    acts: dict[str, Counter[str]] = defaultdict(Counter)
    sources: dict[str, Counter[str]] = defaultdict(Counter)
    for r in rows:
        *before, answer = r["messages"]
        called, values = _view(before)
        calls = answer.get("tool_calls") or []
        act = json.dumps([c["function"]["name"] for c in calls] or answer.get("content"))
        for key in _keys(called, values):
            acts[key][act] += 1
            for i, c in enumerate(calls):
                args = _loads(c["function"]["arguments"])
                for name, given in (args if isinstance(args, dict) else {}).items():
                    spot = json.dumps([key, act, i, name])
                    found = [k for k, v in values.items() if v == given and type(v) is type(given)]
                    sources[spot].update(found or ["always:" + json.dumps(given)])
    return {"acts": {k: c.most_common(1)[0][0] for k, c in acts.items()},
            "sources": {k: max(c, key=lambda s: (c[s], -len(s))) for k, c in sources.items()}}  # fmt: skip


def answer(weights: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    called, values = _view(body["messages"])
    for key in _keys(called, values):
        act = weights["acts"].get(key)
        if act is None:
            continue
        names = json.loads(act)
        if not isinstance(names, list):
            return {"role": "assistant", "content": names}
        calls = []
        for i, name in enumerate(names):
            args = {}
            for spot, source in weights["sources"].items():
                where = json.loads(spot)
                if where[:3] == [key, act, i]:
                    kind, _, rest = source.partition(":")
                    value = json.loads(rest) if kind == "always" else values.get(source)
                    if value is not None:
                        args[where[3]] = value
            function = {"name": name, "arguments": json.dumps(args)}
            calls.append({"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function", "function": function})
        return {"role": "assistant", "content": None, "tool_calls": calls}
    return {"role": "assistant", "content": ""}  # it never saw anything like this


def create_cloud(folder: Path, key: str, training_s: float = 0.0) -> FastAPI:
    app = FastAPI(title="Simulated neocloud", docs_url=None, redoc_url=None, openapi_url=None)
    folder.mkdir(parents=True, exist_ok=True)
    files: dict[str, bytes] = {}
    jobs: dict[str, dict[str, Any]] = {}
    models = {x["name"]: x["weights"] for x in (json.loads(f.read_text()) for f in folder.glob("*.json"))}
    app.state.files, app.state.down = files, False

    def check(authorization: str) -> None:
        if app.state.down:
            raise HTTPException(503, "simulated outage")
        if not hmac.compare_digest(authorization.encode(), f"Bearer {key}".encode()):
            raise HTTPException(401, "bad key")

    @app.post("/v1/files")
    async def upload(request: Request, authorization: Annotated[str, Header()] = ""):
        check(authorization)
        async with request.form() as form:
            data = await form["file"].read()
        id_ = f"file-{uuid.uuid4().hex[:12]}"
        files[id_] = data
        return {"id": id_, "object": "file", "purpose": "fine-tune", "bytes": len(data)}

    @app.delete("/v1/files/{id_}")
    def delete(id_: str, authorization: Annotated[str, Header()] = ""):
        check(authorization)
        if files.pop(id_, None) is None:
            raise HTTPException(404, "no such file")
        return {"id": id_, "deleted": True}

    @app.post("/v1/fine_tuning/jobs")
    def start(body: Annotated[dict[str, Any], Body()], authorization: Annotated[str, Header()] = ""):
        check(authorization)
        if body["training_file"] not in files:
            raise HTTPException(404, "no such file")
        id_, data = f"ftjob-{uuid.uuid4().hex[:12]}", files[body["training_file"]]
        job = jobs[id_] = {"id": id_, "object": "fine_tuning.job", "model": body["model"], "status": "running",
                           "fine_tuned_model": None}  # fmt: skip

        def work():
            try:
                weights = train([json.loads(x) for x in data.decode().splitlines() if x])
                time.sleep(training_s)
                name = f"ft:{body['model']}:{body.get('suffix', 'own')}:{id_[-6:]}"
                (folder / f"{id_}.json").write_text(json.dumps({"name": name, "weights": weights}))
                models[name] = weights
                job.update(fine_tuned_model=name, status="succeeded")
            except Exception:
                job["status"] = "failed"

        threading.Thread(target=work, daemon=True).start()
        return job

    @app.get("/v1/fine_tuning/jobs/{id_}")
    def look(id_: str, authorization: Annotated[str, Header()] = ""):
        check(authorization)
        if id_ not in jobs:
            raise HTTPException(404, "no such job")
        return jobs[id_]

    @app.post("/v1/chat/completions")
    def chat(body: Annotated[dict[str, Any], Body()], authorization: Annotated[str, Header()] = ""):
        check(authorization)
        if body["model"] not in models:
            raise HTTPException(404, "no such model")
        message = answer(models[body["model"]], body)
        size, out = len(json.dumps([body["messages"], body.get("tools")])) // 4, len(json.dumps(message)) // 4
        reason = "tool_calls" if message.get("tool_calls") else "stop"
        return {"id": f"chatcmpl-{uuid.uuid4().hex[:16]}", "object": "chat.completion", "created": int(time.time()),
                "model": body["model"], "choices": [{"index": 0, "message": message, "finish_reason": reason}],
                "usage": {"prompt_tokens": size, "completion_tokens": out, "total_tokens": size + out}}  # fmt: skip

    return app

"""The way in for existing agents: point their model base URL here and change nothing else.

OPENAI_BASE_URL=http://gateway:8000/v1
OPENAI_API_KEY=<GATEWAY_TOKEN>
"""

import hmac
import json
import logging
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import anyio.to_thread
import httpx
from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from connectors.sync import add_signal, when
from core import dialects
from core.config import UnknownModel
from core.engine import Engine, RunState, no_room, tokens_of
from core.failover import NoCapacity, should_move
from core.store import Refused
from core.stream import Assembler, to_events
from core.trace import infer_step
from gateway.guard import Guards
from gateway.tracker import PLAIN, OverBudget, Tracker
from replay.capture import add_outcomes

log = logging.getLogger("gateway")
THREADS = 400


def _events(lines: Iterator[str], headers: dict[str, str]) -> StreamingResponse:
    r = StreamingResponse(lines, media_type="text/event-stream", headers=headers)
    r.lines = lines  # as they are, for an endpoint that translates them
    return r


def create_app(engine: Engine, tracker: Tracker, guards: Guards, token: str) -> FastAPI:
    @asynccontextmanager
    async def room(_):
        # A call that waits its turn, or for a person, occupies a thread. The usual 40 would soon be used up.
        anyio.to_thread.current_default_thread_limiter().total_tokens = THREADS
        yield

    app = FastAPI(title="Agent gateway", lifespan=room, docs_url=None, redoc_url=None, openapi_url=None)

    def check(authorization: str) -> None:
        if not hmac.compare_digest(authorization.removeprefix("Bearer ").encode(), token.encode()):
            raise HTTPException(401, "bad gateway token")

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "counters": dict(engine.counters)}

    @app.get("/v1/models")
    def models(authorization: Annotated[str, Header()] = ""):
        check(authorization)
        return {"object": "list", "data": [{"id": m, "object": "model"} for m in engine.catalog.models]}

    @app.post("/v1/outcomes")
    def outcomes(rows: Annotated[list[dict[str, Any]], Body()], authorization: Annotated[str, Header()] = ""):
        """What turned out to be right, sent whenever it is known: {external_id, label, verified_by}."""
        check(authorization)
        if any("label" not in r or not r.get("verified_by") or not (r.get("task_id") or r.get("external_id"))
               for r in rows):  # fmt: skip
            raise HTTPException(422, "each outcome needs label, verified_by, and task_id or external_id")
        try:
            return add_outcomes(tracker.store, tracker.adapter, rows, "api")
        except Refused as e:
            raise HTTPException(422, str(e)) from e

    @app.post("/v1/signals")
    def signals(rows: Annotated[list[dict[str, Any]], Body()], authorization: Annotated[str, Header()] = ""):
        """Hints from any system that can call a webhook, such as Segment: {external_id, source, value, at}."""
        check(authorization)
        if any(not r.get("external_id") or not r.get("source") or r.get("value") is None for r in rows):
            raise HTTPException(422, "each signal needs external_id, source and value")
        counts = {"matched": 0, "unmatched": 0, "known": 0}
        for r in rows:
            found = add_signal(
                tracker, str(r["external_id"]), str(r["source"])[:80], str(r["value"]), when(r.get("at"))
            )
            counts[found] += 1
        return counts

    @app.post("/v1/chat/completions")
    def chat(request: Request, body: Annotated[dict[str, Any], Body()], authorization: Annotated[str, Header()] = ""):
        check(authorization)
        return serve(request, body)

    # The same path for agents that speak another format: translated on the way in and out, and nowhere else.

    @app.post("/v1/messages")
    def messages(request: Request, body: Annotated[dict[str, Any], Body()], authorization: Annotated[str, Header()] = "",
                 x_api_key: Annotated[str, Header()] = ""):  # fmt: skip
        return _translated(request, body, x_api_key or authorization, dialects.from_messages, dialects.messages_error,
                           lambda a: dialects.to_messages(a, body["model"]),
                           lambda lines: dialects.messages_events(lines, body["model"]))  # fmt: skip

    @app.post("/v1/messages/count_tokens")
    def count(body: Annotated[dict[str, Any], Body()], authorization: Annotated[str, Header()] = "",
              x_api_key: Annotated[str, Header()] = ""):  # fmt: skip
        """An estimate, for agents that decide with it when to shorten their history."""
        check(x_api_key or authorization)
        try:
            return {"input_tokens": tokens_of(dialects.from_messages(body)[0])}
        except (dialects.Unsupported, KeyError, TypeError) as e:
            return JSONResponse(dialects.messages_error(400, str(e)), 400)

    @app.post("/v1/responses")
    def responses(
        request: Request, body: Annotated[dict[str, Any], Body()], authorization: Annotated[str, Header()] = ""
    ):
        return _translated(request, body, authorization, dialects.from_responses, dialects.responses_error,
                           lambda a: dialects.to_responses(a, body), lambda lines: dialects.responses_events(lines, body))  # fmt: skip

    def _translated(request, body, key, read, error, whole, events):
        try:
            check(key)
            sent, ignored = read(body)
        except HTTPException as e:
            return JSONResponse(error(e.status_code, str(e.detail)), e.status_code)
        except dialects.Unsupported as e:
            return JSONResponse(error(400, str(e)), 400)
        except (KeyError, TypeError, AttributeError) as e:
            return JSONResponse(error(400, f"the request is not in the expected form ({type(e).__name__}: {e})"), 400)
        try:
            r = serve(request, sent)
        except HTTPException as e:
            return JSONResponse(error(e.status_code, str(e.detail)), e.status_code)
        headers = {k: v for k, v in r.headers.items() if k.startswith("x-gateway") or k == "retry-after"}
        if ignored:
            headers["x-gateway-ignored"] = ", ".join(ignored)
        if isinstance(r, StreamingResponse):
            return StreamingResponse(events(r.lines), media_type="text/event-stream", headers=headers)
        answer = json.loads(r.body)
        if r.status_code != 200:
            why = answer.get("error") if isinstance(answer, dict) else None
            text = why.get("message") if isinstance(why, dict) else str(why or "the model provider failed")
            return JSONResponse(error(r.status_code, text), r.status_code, headers=headers)
        return JSONResponse(whole(answer), headers=headers)

    def serve(request: Request, body: dict[str, Any]) -> JSONResponse | StreamingResponse:
        try:
            engine.catalog.approved(body.get("model"))
        except UnknownModel as e:
            raise HTTPException(400, str(e)) from e
        if not body.get("messages"):
            raise HTTPException(400, "messages is required")
        run_id = None
        try:
            run_id, state = tracker.open(body, dict(request.headers))
        except OverBudget as e:
            error = {"message": str(e), "type": "budget"}  # 403, because a client would keep retrying a 429
            return JSONResponse({"error": error}, 403)
        except Exception:
            log.exception("could not track this call; forwarding it untraced")
            engine.counters["untracked"] += 1
            state = RunState(PLAIN, live=True, mode="log_only")
        guarded = guards.covers(body)
        if guarded:  # also when untracked, passed through or log-only: guards are not an optimization
            state.guard = lambda messages, proposed: _guard(run_id, messages, proposed)
        step_type = request.headers.get("x-step-type") or infer_step(body["messages"])
        headers = {"x-gateway-mode": state.mode}

        if body.get("stream") and state.mode != "optimize" and not guarded:
            return _events(_relay(run_id, state, body, step_type), headers)
        # A changed request may need a retry, and a guarded one a verdict, before the agent may see anything.
        # Those are answered in full first and then streamed.
        whole = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
        status, answer = engine.complete(state, whole, step_type)
        _finish(run_id, state, whole, status, answer)
        if body.get("stream") and status == 200:
            usage = (body.get("stream_options") or {}).get("include_usage", False)
            lines = (line + "\n\n" for line in to_events(answer, usage))
            return _events(lines, headers)
        wait = (answer.get("error") or {}).get("retry_after") if status == 503 and isinstance(answer, dict) else None
        return JSONResponse(answer, status, headers=headers | ({"retry-after": str(wait)} if wait else {}))

    def _guard(run_id, messages, proposed) -> dict[str, str]:
        try:
            return guards.refusals(run_id, messages, proposed)
        except Exception:
            log.exception("a guard failed; refusing the action")
            engine.counters["guard_failed"] += 1
            covered = guards.tools()
            why = "This action could not be checked, so it was not carried out."
            return {c["id"]: why for c in proposed["tool_calls"] if c["function"]["name"] in covered}

    def _finish(run_id, state, body, status, answer) -> None:
        if run_id is None:
            return
        try:
            if status == 200:
                tracker.answered(run_id, body, answer, state)
        except Exception:
            log.exception("could not link this answer")
            engine.counters["unlinked"] += 1
        tracker.save(run_id, state)

    def _relay(run_id, state, body, step_type):
        """Pass the provider's stream straight through, keeping a copy for the trace."""
        wants_usage = (body.get("stream_options") or {}).get("include_usage", False)
        sent = {**body, "stream_options": {**(body.get("stream_options") or {}), "include_usage": True}}
        whole = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
        copy, status, at, started = Assembler(), 200, engine.clock(), time.monotonic()
        held, wanted = None, body["model"]
        original = dict(whole)
        try:
            for status, name, line in _first_working_stream(state, body["model"], sent, at):
                whole["model"] = name
                if status != 200:
                    yield "data: " + line.replace("\n", " ") + "\n\n"
                    continue
                chunk = copy.feed(line)
                if chunk and chunk.get("usage") and not chunk.get("choices") and not wants_usage:
                    continue  # we asked for usage, the agent did not
                if line.startswith("data:") and line[5:].strip() == "[DONE]":
                    held = line  # link first: the agent may send its next call the moment it sees this
                    continue
                yield line + "\n\n"
        except Exception as e:
            log.warning("stream broke: %s", type(e).__name__)
            status = 502
            yield "data: " + json.dumps({"error": {"message": "stream interrupted", "type": "upstream_error"}}) + "\n\n"
        finally:
            answer = copy.answer() if status == 200 else {"error": {"message": f"status {status}"}}
            latency = int((time.monotonic() - started) * 1000)
            moved = whole["model"] != wanted
            engine.record(state, whole, original if moved else whole, answer, step_type, status, state.mode, at,
                          latency, failover_from=wanted if moved else None)  # fmt: skip
            _finish(run_id, state, whole, status, answer)
        if held:
            yield held + "\n\n"

    def _first_working_stream(state, wanted, sent, at):
        """Fail over until something has been sent to the agent; after that, a stream cannot be restarted."""
        paced, last = engine.failover, None
        try:
            names = paced.calls(wanted, state.key, tokens_of(sent), state.priority) if paced else [wanted]
            for name in names:
                begun, status = False, 502
                try:
                    for status, line in engine.transport.stream(
                        engine.catalog.approved(name), {**sent, "model": name}, at
                    ):
                        if should_move(status):
                            last = status, name, line
                            break
                        begun = True
                        yield status, name, line
                except httpx.HTTPError:
                    status = 502
                    last = status, name, json.dumps({"error": {"message": "model provider unavailable"}})
                    if begun:
                        raise
                finally:
                    if paced:
                        paced.report(name, status, engine.transport.retry_after)
                if begun:
                    engine.counters["failed_over"] += name != wanted
                    return
        except NoCapacity as e:
            last = 503, wanted, json.dumps(no_room(e))
        if last:
            yield last

    return app

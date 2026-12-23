"""Turn a stream of anonymous model calls into tasks, with no change to the agent.

An agent resends its conversation on every call, and that conversation contains the answers we returned
earlier. So each answer leaves a fingerprint, and the next request that contains it belongs to the same run.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
import uuid
from collections import Counter
from typing import Any

import sqlalchemy as sa

from adapters.base import Adapter
from core.config import Config
from core.context import prompt_hash
from core.engine import RunState
from core.store import Store, config, link, run
from core.trace import add_step, conversation, new_trace, tool_calls, unpack
from graders.base import grade_live
from sdk.redact import Redactor

log = logging.getLogger("tracker")
PLAIN = Config(config_id="as-is", description="The agent exactly as it is today.")


class Tracker:
    def __init__(self, store: Store, adapter: Adapter, counters: Counter[str], link_ttl_s: float = 7 * 86400):
        self.store, self.adapter, self.counters, self.link_ttl = store, adapter, counters, link_ttl_s
        store.add_config(PLAIN)
        self._queue: queue.Queue = queue.Queue(maxsize=10_000)
        threading.Thread(target=self._writer, daemon=True, name="trace-writer").start()

    # -- finding the run -------------------------------------------------------------------

    def _state_key(self, messages: list[dict[str, Any]], upto: int) -> str:
        """Fingerprint of the conversation up to one assistant message; volatile system text is left out."""
        core = [_essence(m) for m in messages[: upto + 1] if m["role"] not in ("system", "developer")]
        return self.store.cipher.mac("chain:" + json.dumps(core))

    def _find(self, messages: list[dict[str, Any]]) -> str | None:
        last = next((i for i in range(len(messages) - 1, -1, -1) if messages[i]["role"] == "assistant"), None)
        if last is None:
            return None
        # Provider-issued tool call ids are unique, so they survive an agent that edits its history.
        ids = [c["id"] for m in reversed(messages) for c in m.get("tool_calls") or []][:5]
        keys = [self._state_key(messages, last), *(self.store.cipher.mac("call:" + i) for i in ids)]
        with self.store.engine.begin() as c:
            for key in keys:
                # Two identical conversations can be open at once: prefer one nobody has continued yet.
                row = c.execute(sa.select(link).where(link.c.state == key, link.c.at > time.time() - self.link_ttl)
                                .order_by(link.c.used, link.c.id.desc()).limit(1)).first()  # fmt: skip
                if row:
                    c.execute(link.update().where(link.c.id == row.id).values(used=True))
                    return row.run_id
        return None

    def open(self, body: dict[str, Any], headers: dict[str, str]) -> tuple[str, RunState]:
        messages = body["messages"]
        explicit = headers.get("x-task-id")
        run_id = None
        if explicit:
            q = sa.select(run.c.run_id).where(run.c.task_id == explicit, run.c.kind == "live")
            found = self.store.one(q.order_by(run.c.started_at.desc()))
            run_id = found and found["run_id"]
        else:
            run_id = self._find(messages)
        if run_id is None:
            run_id = self._new(explicit, body, headers)
        row = self.store.get_run(run_id)
        cfg = self.store.get_config(row["config_id"])
        state = RunState(cfg, key=run_id, live=True, mode=self._mode(cfg, body), **row["state"])
        return run_id, state

    def _new(self, explicit: str | None, body: dict[str, Any], headers: dict[str, str]) -> str:
        task_id = explicit or uuid.uuid4().hex
        external = headers.get("x-external-id") or self.adapter.external_id(body["messages"])
        self.store.add_task(task_id, self.adapter.name, agent_id=headers.get("x-agent-id"), external_id=external)
        # A task keeps the config it started with, so a release never breaks its cache half way.
        return self.store.start_run(task_id, self.store.registry()["active"] or PLAIN.config_id, "live")

    def _mode(self, cfg: Config, body: dict[str, Any]) -> str:
        if not cfg.changes_requests:
            return "log_only"
        if self.store.registry()["passthrough"]:
            return "passthrough"
        proven = self.store.one(sa.select(config.c.prompt_hashes).where(config.c.config_id == cfg.config_id))
        if proven["prompt_hashes"] and prompt_hash(body, cfg.context) not in proven["prompt_hashes"]:
            self.counters["prompt_drift"] += 1
            return "prompt_drift"
        return "optimize"

    # -- after the answer ------------------------------------------------------------------

    def answered(self, run_id: str, body: dict[str, Any], answer: dict[str, Any], state: RunState) -> None:
        """Runs before the agent gets its answer, so that its next call can be matched."""
        message = answer["choices"][0]["message"]
        chain = [*body["messages"], message]
        keys = [self._state_key(chain, len(chain) - 1)]
        keys += [self.store.cipher.mac("call:" + c["id"]) for c in message.get("tool_calls") or []]
        with self.store.engine.begin() as c:
            c.execute(link.insert(), [{"state": k, "run_id": run_id, "used": False, "at": time.time()} for k in keys])
            c.execute(run.update().where(run.c.run_id == run_id).values(state=state.dump()))

    def save(self, run_id: str, state: RunState) -> None:
        """Queue the steps of this call for redaction and storage, off the request path."""
        try:
            self._queue.put_nowait((run_id, state))
        except queue.Full:
            self.counters["trace_dropped"] += 1

    def _writer(self) -> None:
        while True:
            run_id, state = self._queue.get()
            try:
                self._store(run_id, state)
            except Exception:
                log.exception("trace lost")
                self.counters["trace_lost"] += 1
            finally:
                self._queue.task_done()

    def flush(self) -> None:
        self._queue.join()

    def _store(self, run_id: str, state: RunState) -> None:
        try:
            trace = self.store.get_trace(run_id)
        except KeyError:
            trace = new_trace()
        before = len(trace["steps"])
        for s in state.trace["steps"]:
            sent = unpack(state.trace, s["sent"])
            original = sent if s["original"] is None else unpack(state.trace, s["original"])
            info = {k: v for k, v in s.items() if k not in ("sent", "original", "response")}
            add_step(trace, sent, original, s["response"], **info)
        # Redacting the whole trace again also catches a name in early text that a later tool result reveals.
        trace = Redactor(self.store.cipher, self.adapter.personal_fields).record(trace)
        messages = conversation(trace)
        calls = [{**c, "kind": self.adapter.kind(c["tool"])} for c in tool_calls(messages)]
        self.store.save_trace(run_id, trace, before, calls)
        grade_live(self.store, self.adapter, run_id)


def _essence(m: dict[str, Any]) -> Any:
    """What frameworks keep intact when they pass a message back: role, text, call ids and arguments."""
    content = m.get("content")
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    calls = [[c["id"], c["function"]["name"], re.sub(r"\s", "", c["function"]["arguments"])]
             for c in m.get("tool_calls") or []]  # fmt: skip
    return [m["role"], (content or "").strip(), calls, m.get("tool_call_id")]
